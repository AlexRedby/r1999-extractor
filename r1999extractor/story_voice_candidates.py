"""Build checksum-bound audition sets from installed same-speaker story audio."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

from vntts_artifacts.atomic_io import atomic_write_json
from vntts_artifacts.file_integrity import sha256_file
from vntts_artifacts.text_utils import slugify
from vntts_artifacts.voice_manifest import normalize_character_name

from r1999extractor.playable_voice import (
    PlayableVoiceError,
    resolve_story_index_path,
    validate_bank_index_document,
)
from r1999extractor.player_voice_cache import (
    CANDIDATE_ADMISSION_POLICY_VERSION,
    REFERENCE_ADMISSION_POLICIES,
)
from r1999extractor.reverse1999_index import Reverse1999IndexError, bank_source_path
from r1999extractor.reverse1999_index import default_output as default_bank_index
from r1999extractor.reverse1999_voice_import import (
    REFERENCE_DECODE_VERSION,
    GameVoiceImportError,
    decode_reference_batch,
    decode_reference_data,
)
from r1999extractor.source_audio_progress import (
    SourceAudioProgressCallback,
    report_source_audio_progress,
)
from r1999extractor.story_audio import (
    AudioConfiguration,
    StoryAudioResolutionError,
    StoryAudioResolver,
    normalize_audio_id,
    wwise_event_id,
)
from r1999extractor.voice_reference_quality import (
    UnusableVoiceReferenceError,
    VoiceReferenceQualityError,
    analyze_voice_reference,
)
from r1999extractor.wwise import (
    AudioConversionError,
    WwiseBankError,
    extract_embedded_media,
    inspect_bank_data,
    resolve_decoder,
)

REPORT_SCHEMA = "r1999.story-voice-reference-candidates"
REPORT_VERSION = 2
SUPPORTED_REPORT_VERSIONS = frozenset({1, REPORT_VERSION})
REFERENCE_INDEX_VERSION = 1

STORY_LINE_ROUTE = "story_line_route"
EXACT_BANK_UNROUTED_MEDIA = "exact_bank_unrouted_media"


class StoryVoiceCandidateError(RuntimeError):
    """Installed story audio cannot be bound into a trustworthy audition set."""


@dataclass(frozen=True)
class StoryVoiceLine:
    line_id: str
    character: str
    speaker: str
    portrait: str | None
    text: str
    text_sha256: str
    source_audio_id: str
    source_event: str
    source_bank: str
    source_media_ids: tuple[int, ...]
    previous_text: str | None = None
    next_text: str | None = None
    collection_title: str | None = None


@dataclass(frozen=True)
class BankSnapshot:
    path: Path
    sha256: str
    media: dict[int, bytes]
    routes: dict[int, tuple[int, ...]]
    streamed_routes: dict[int, tuple[int, ...]] = field(default_factory=dict)


def _required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise StoryVoiceCandidateError(f"{label} must be non-empty text")
    return value.strip()


def collect_story_voice_lines(story_index, roles):
    """Collect exact installed source lines for requested role names."""
    return _collect_story_voice_inventory(story_index, roles)[:2]


def _story_voice_portrait(record):
    portrait = record.get("portrait")
    return (portrait.strip() or None) if isinstance(portrait, str) else None


def _story_voice_row(raw, number, story_index):
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as error:
        raise StoryVoiceCandidateError(f"Story index is not UTF-8: {story_index}") from error
    except json.JSONDecodeError as error:
        raise StoryVoiceCandidateError(
            f"Story index line {number} is invalid JSON: {error}"
        ) from error


def _scan_story_voice_inventory(story_index, requested, *, record_offsets):
    checksum = hashlib.sha256()
    rows = []
    offsets = {}
    unvoiced = {}
    bank_identities = {}
    media_identities = {}
    position = 0
    try:
        with story_index.open("rb") as source:
            for number, raw in enumerate(source, start=1):
                checksum.update(raw)
                offset, position = position, position + len(raw)
                record = _story_voice_row(raw, number, story_index)
                if not isinstance(record, dict) or record.get("record_type") != "line":
                    continue
                character = str(record.get("voice_character") or "").strip()
                key = normalize_character_name(character)
                role = requested.get(key)
                if record.get("source_audio_status") == "available":
                    portrait = _story_voice_portrait(record)
                    bank = str(record.get("source_bank") or "").strip()
                    if bank and character:
                        bank_identities.setdefault(bank, set()).add((key, portrait))
                        media_ids = record.get("source_media_ids")
                        if isinstance(media_ids, list):
                            for media_id in media_ids:
                                if type(media_id) is int and media_id >= 0:
                                    media_identities.setdefault((bank, media_id), set()).add(
                                        (key, portrait)
                                    )
                    if record_offsets or role is not None:
                        offsets.setdefault(key, []).append((number, offset))
                    if role is not None:
                        rows.append((number, role, record))
                elif (record_offsets or role is not None) and record.get("speakable") is not False:
                    identity = (key, _story_voice_portrait(record))
                    unvoiced[identity] = unvoiced.get(identity, 0) + 1
    except OSError as error:
        raise StoryVoiceCandidateError(
            f"Unable to read story index {story_index}: {error}"
        ) from error
    return rows, checksum.hexdigest(), offsets, unvoiced, bank_identities, media_identities


def _load_story_voice_inventory(story_index, requested, cache_path, expected_sha256):
    try:
        saved = json.loads(cache_path.read_bytes())
        if (
            saved.get("version") != REFERENCE_INDEX_VERSION
            or saved.get("story_index_sha256") != expected_sha256
        ):
            return None
        offsets = saved["offsets"]
        needed = sorted(
            (number, offset, role)
            for key, role in requested.items()
            for number, offset in offsets.get(key, ())
        )
        rows = []
        with story_index.open("rb") as source:
            for number, offset, role in needed:
                source.seek(offset)
                rows.append(
                    (number, role, _story_voice_row(source.readline(), number, story_index))
                )
        unvoiced = {(key, portrait): count for key, portrait, count in saved["unvoiced"]}
        bank_identities = {
            bank: {tuple(owner) for owner in owners}
            for bank, owners in saved["bank_identities"].items()
        }
        media_identities = {
            (bank, media_id): {tuple(owner) for owner in owners}
            for bank, media_id, owners in saved["media_identities"]
        }
    except (AttributeError, KeyError, OSError, TypeError, ValueError, StoryVoiceCandidateError):
        return None
    return rows, expected_sha256, offsets, unvoiced, bank_identities, media_identities


def _collect_story_voice_inventory(story_index, roles, *, reference_index_cache=None):
    story_index = Path(story_index).expanduser().resolve()
    requested = {}
    for role in roles:
        role = _required_text(role, "Role")
        key = normalize_character_name(role)
        if key in requested and requested[key] != role:
            raise StoryVoiceCandidateError(
                f"Requested roles normalize to the same identity: {requested[key]!r}, {role!r}"
            )
        requested[key] = role
    if not requested:
        raise StoryVoiceCandidateError("At least one --role is required")
    inventory = None
    if reference_index_cache is not None:
        cache_path, expected_sha256 = reference_index_cache
        inventory = _load_story_voice_inventory(story_index, requested, cache_path, expected_sha256)
    if inventory is None:
        inventory = _scan_story_voice_inventory(
            story_index, requested, record_offsets=reference_index_cache is not None
        )
        if reference_index_cache is not None and inventory[1] == expected_sha256:
            _, digest, offsets, unvoiced, banks, media = inventory
            with suppress(OSError):
                atomic_write_json(
                    cache_path,
                    {
                        "version": REFERENCE_INDEX_VERSION,
                        "story_index_sha256": digest,
                        "offsets": offsets,
                        "unvoiced": [
                            (key, portrait, count) for (key, portrait), count in unvoiced.items()
                        ],
                        "bank_identities": {bank: list(owners) for bank, owners in banks.items()},
                        "media_identities": [
                            (bank, media_id, list(owners))
                            for (bank, media_id), owners in media.items()
                        ],
                    },
                    indent=None,
                )
    rows, digest, offsets, unvoiced, bank_identities, media_identities = inventory
    lines = []
    seen = set()
    for number, role, record in rows:
        text = _required_text(record.get("text"), f"Story line {number} text")
        text_sha256 = _required_text(record.get("text_sha256"), f"Story line {number} text_sha256")
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != text_sha256:
            raise StoryVoiceCandidateError(f"Story line {number} text checksum does not match")
        media_ids = record.get("source_media_ids")
        if (
            not isinstance(media_ids, list)
            or not media_ids
            or any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in media_ids
            )
        ):
            raise StoryVoiceCandidateError(f"Story line {number} has no valid installed media IDs")
        line = StoryVoiceLine(
            line_id=_required_text(record.get("line_id"), f"Story line {number} ID"),
            character=role,
            speaker=_required_text(record.get("speaker"), f"Story line {number} speaker"),
            portrait=_story_voice_portrait(record),
            text=text,
            text_sha256=text_sha256,
            source_audio_id=_required_text(
                record.get("source_audio_id") or record.get("source_voice_id"),
                f"Story line {number} source audio ID",
            ),
            source_event=_required_text(
                record.get("source_event"), f"Story line {number} source event"
            ),
            source_bank=_required_text(
                record.get("source_bank"), f"Story line {number} source bank"
            ),
            source_media_ids=tuple(media_ids),
            previous_text=(
                str(record["previous_text"]).strip()
                if isinstance(record.get("previous_text"), str)
                and str(record["previous_text"]).strip()
                else None
            ),
            next_text=(
                str(record["next_text"]).strip()
                if isinstance(record.get("next_text"), str) and str(record["next_text"]).strip()
                else None
            ),
            collection_title=(
                str(record["collection_title"]).strip()
                if isinstance(record.get("collection_title"), str)
                and str(record["collection_title"]).strip()
                else None
            ),
        )
        identity = (line.line_id, line.text_sha256)
        if identity in seen:
            raise StoryVoiceCandidateError(
                f"Story index contains duplicate line identity: {line.line_id}"
            )
        seen.add(identity)
        lines.append(line)
    missing = [role for key, role in requested.items() if key not in offsets]
    if missing:
        raise StoryVoiceCandidateError(
            "No installed same-speaker story audio found for: " + ", ".join(missing)
        )
    character_counts = dict.fromkeys(requested.values(), 0)
    portrait_counts = {}
    for (key, portrait), count in unvoiced.items():
        if (role := requested.get(key)) is not None:
            character_counts[role] += count
            portrait_counts[role, portrait] = count
    return (
        tuple(lines),
        digest,
        character_counts,
        portrait_counts,
        bank_identities,
        media_identities,
    )


def is_playable_main_voice_reference(line_id, source_bank):
    """Return whether a playable catalog line is from its spoken main-voice bank."""
    if not isinstance(line_id, str) or not line_id.startswith("playable-voice:"):
        return False
    bank = Path(str(source_bank or "")).stem
    return bank.startswith("mianvoc_hero") or bank.endswith("_mainvoc")


def reference_identity_is_admissible(candidate, reference_admission_policy="transcript-bound"):
    """Separate text provenance from the speaker identity required by audio-only cloning."""
    if reference_admission_policy == "audio-only":
        return candidate.get("speaker_identity_conflict") is False
    return candidate.get("transcript_conflict") is False


def is_manual_playable_too_long_candidate(candidate, reference_admission_policy="transcript-bound"):
    """Return whether a playable main-voice clip is safe for manual audition only."""
    source_lines = candidate.get("source_lines")
    metrics = candidate.get("metrics")
    return (
        reference_identity_is_admissible(candidate, reference_admission_policy)
        and isinstance(source_lines, list)
        and bool(source_lines)
        and isinstance(metrics, dict)
        and "too-long" in metrics.get("technical_flags", ())
        and set(metrics["technical_flags"]) <= {"too-long", "excessive-silence"}
        and all(
            isinstance(line, dict)
            and is_playable_main_voice_reference(line.get("line_id"), candidate.get("source_bank"))
            for line in source_lines
        )
    )


def affected_story_line_counts(story_index, roles):
    """Count missing-source speakable lines by exact role and portrait."""
    requested = {
        normalize_character_name(_required_text(role, "Role")): _required_text(role, "Role")
        for role in roles
    }
    try:
        payload = Path(story_index).expanduser().resolve().read_bytes()
        decoded = payload.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise StoryVoiceCandidateError(
            f"Unable to read story coverage from {story_index}: {error}"
        ) from error
    character_counts = {role: 0 for role in requested.values()}
    portrait_counts = {}
    for number, raw in enumerate(decoded.splitlines(), start=1):
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as error:
            raise StoryVoiceCandidateError(
                f"Story index line {number} is invalid JSON: {error}"
            ) from error
        if not isinstance(record, dict) or record.get("record_type") != "line":
            continue
        key = normalize_character_name(str(record.get("voice_character") or ""))
        role = requested.get(key)
        if (
            role is None
            or record.get("speakable") is False
            or record.get("source_audio_status") == "available"
        ):
            continue
        portrait = (
            str(record["portrait"]).strip()
            if isinstance(record.get("portrait"), str) and str(record["portrait"]).strip()
            else None
        )
        character_counts[role] += 1
        portrait_counts[(role, portrait)] = portrait_counts.get((role, portrait), 0) + 1
    return character_counts, portrait_counts


def _bank_entries(bank_index):
    return {entry["filename"].casefold(): entry for entry in bank_index["banks"]}


def snapshot_bank(bank_index, filename):
    """Read and validate one exact bank byte snapshot and all routed media."""
    entries = _bank_entries(bank_index)
    entry = entries.get(filename.casefold())
    if entry is None:
        raise StoryVoiceCandidateError(f"Story bank is absent from the index: {filename}")
    try:
        path = bank_source_path(bank_index, entry)
    except Reverse1999IndexError as error:
        raise StoryVoiceCandidateError(str(error)) from error
    if path.name != entry["filename"]:
        raise StoryVoiceCandidateError(
            f"Story bank filename/path mismatch: {entry['filename']} != {entry['path']}"
        )
    try:
        before = path.stat()
        payload = path.read_bytes()
        after = path.stat()
    except OSError as error:
        raise StoryVoiceCandidateError(f"Unable to read story bank {path}: {error}") from error
    fingerprint = (before.st_size, before.st_mtime_ns)
    if fingerprint != (after.st_size, after.st_mtime_ns):
        raise StoryVoiceCandidateError(f"Story bank changed while it was read: {path.name}")
    if fingerprint != (entry["size"], entry["mtime_ns"]):
        raise StoryVoiceCandidateError(
            f"Bank index is stale for {path.name}; rebuild r1999-bank-index"
        )
    try:
        summary = inspect_bank_data(payload)
        media = {item.media_id: item.data for item in extract_embedded_media(payload)}
    except WwiseBankError as error:
        raise StoryVoiceCandidateError(f"Unable to parse {path.name}: {error}") from error
    return BankSnapshot(
        path=path,
        sha256=hashlib.sha256(payload).hexdigest(),
        media=media,
        routes={route.event_id: route.media_ids for route in summary.event_routes},
        streamed_routes={
            route.event_id: tuple(getattr(route, "streamed_media_ids", ()))
            for route in summary.event_routes
        },
    )


def _published_reference_results(root, identities, story_sha256, bank_index_sha256):
    pending = set(identities)
    found = {}
    if not pending or not root.is_dir():
        return found
    reports = []
    for directory in root.iterdir():
        if re.fullmatch(r"[0-9a-f]{24}", directory.name) is None:
            continue
        report = directory / "report.json"
        try:
            if report.resolve(strict=True) != report or not report.is_file():
                continue
            if (directory / "manifest.json").is_file():
                reports.append((report.stat().st_mtime_ns, report))
        except (OSError, RuntimeError):
            continue
    for _mtime, report in sorted(reports, reverse=True):
        try:
            document = json.loads(report.read_bytes())
        except (OSError, ValueError):
            continue
        if (
            not isinstance(document, dict)
            or document.get("schema") != REPORT_SCHEMA
            or document.get("schema_version") != REPORT_VERSION
            or document.get("story_index_sha256") != story_sha256
            or document.get("bank_index_sha256") != bank_index_sha256
            or not isinstance(document.get("candidates"), list)
        ):
            continue
        for row in document["candidates"]:
            if not isinstance(row, dict):
                continue
            identity = (
                row.get("character"),
                row.get("portrait"),
                row.get("source_bank"),
                row.get("media_id"),
            )
            if row.get("reference_decode_version") != REFERENCE_DECODE_VERSION:
                continue
            try:
                pending.remove(identity)
            except (KeyError, TypeError):
                continue
            found[identity] = report.parent, row
        if not pending:
            break
    return found


def build_story_voice_candidates(
    story_index,
    bank_index_path,
    roles,
    output,
    *,
    decoder="vgmstream-cli",
    bank_loader=snapshot_bank,
    media_decoder=decode_reference_data,
    analyzer=analyze_voice_reference,
    include_all_bank_media=False,
    include_unlinked_bank_media=False,
    playable_speech_only=False,
    reuse_published_references=False,
    reference_index_cache=None,
    reference_admission_policy="transcript-bound",
    progress: SourceAudioProgressCallback | None = None,
):
    """Publish a non-authoritative audition set without changing a voice manifest."""
    if reference_admission_policy not in REFERENCE_ADMISSION_POLICIES:
        raise StoryVoiceCandidateError("Unknown reference admission policy")
    story_index = resolve_story_index_path(story_index)
    bank_index_path = Path(bank_index_path).expanduser().resolve()
    (
        lines,
        story_sha256,
        character_affected,
        portrait_affected,
        bank_identities,
        media_identities,
    ) = _collect_story_voice_inventory(
        story_index, roles, reference_index_cache=reference_index_cache
    )
    if playable_speech_only:
        lines = tuple(
            line
            for line in lines
            if not line.line_id.startswith("playable-voice:")
            or is_playable_main_voice_reference(line.line_id, line.source_bank)
        )
        if not lines:
            raise StoryVoiceCandidateError("No playable speech references are available")
    try:
        bank_index_payload = bank_index_path.read_bytes()
        bank_index = validate_bank_index_document(json.loads(bank_index_payload.decode("utf-8")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise StoryVoiceCandidateError(
            f"Unable to read bank index {bank_index_path}: {error}"
        ) from error
    bank_index_sha256 = hashlib.sha256(bank_index_payload).hexdigest()
    decoder = resolve_decoder(decoder)
    output = Path(output).expanduser().resolve()
    if output.exists():
        raise StoryVoiceCandidateError(f"Candidate output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{output.name}.staging-", dir=output.parent)).resolve()
    try:
        snapshots = {
            bank: bank_loader(bank_index, bank)
            for bank in sorted({line.source_bank for line in lines}, key=str.casefold)
        }
        registry = {}
        for line in lines:
            audio_id = normalize_audio_id(line.source_audio_id)
            if audio_id is None:
                raise StoryVoiceCandidateError(f"Story line {line.line_id} has an invalid audio ID")
            configuration = AudioConfiguration(
                audio_id,
                line.source_event,
                line.source_bank,
                "story_voice_candidates",
            )
            previous = registry.setdefault(audio_id, configuration)
            if previous != configuration:
                raise StoryVoiceCandidateError(f"Conflicting exact audio routes for {audio_id}")
        resolver = StoryAudioResolver(registry, bank_index)
        resolutions = {}
        grouped = {}
        for line in lines:
            snapshot = snapshots[line.source_bank]
            event_id = wwise_event_id(line.source_event)
            routed = snapshot.routes.get(event_id)
            resolution = resolver.resolve(line.source_audio_id)
            if (
                routed != line.source_media_ids
                or resolution.status != "installed"
                or resolution.event != line.source_event
                or resolution.bank != line.source_bank
                or resolution.media_ids != line.source_media_ids
                or snapshot.streamed_routes.get(event_id, ()) != resolution.streamed_media_ids
            ):
                raise StoryVoiceCandidateError(
                    f"Exact bank route changed for {line.line_id}: {line.source_event}"
                )
            resolutions[line.line_id] = resolution
            for media_id in line.source_media_ids:
                if media_id not in resolution.available_media_ids:
                    raise StoryVoiceCandidateError(
                        f"Full routed media {media_id} is unavailable for {line.line_id}"
                    )
                key = (line.character, line.portrait, line.source_bank, media_id)
                grouped.setdefault(key, []).append(line)

        if include_all_bank_media or include_unlinked_bank_media:
            complete_identities = (
                bank_identities
                if include_unlinked_bank_media and not include_all_bank_media
                else None
            )
            identities_by_bank = {}
            for line in lines:
                identity = (line.character, line.portrait, line.source_bank)
                identities_by_bank.setdefault(line.source_bank, set()).add(identity)
            for bank, identities in identities_by_bank.items():
                if complete_identities is not None:
                    selected_characters = {
                        normalize_character_name(character)
                        for character, _portrait, _bank in identities
                    }
                    complete_characters = {
                        character for character, _portrait in complete_identities.get(bank, ())
                    }
                    if len(selected_characters) != 1 or complete_characters != selected_characters:
                        continue
                if len(identities) != 1:
                    if include_unlinked_bank_media and not include_all_bank_media:
                        identities = {
                            min(
                                identities,
                                key=lambda value: tuple(
                                    str(part or "").casefold() for part in value
                                ),
                            )
                        }
                    else:
                        rendered = ", ".join(
                            f"{character!r}/{portrait!r}"
                            for character, portrait, _bank in sorted(
                                identities,
                                key=lambda value: tuple(
                                    str(part or "").casefold() for part in value
                                ),
                            )
                        )
                        raise StoryVoiceCandidateError(
                            "--include-all-bank-media requires one exact role/portrait "
                            f"identity per bank; {bank} maps to {rendered}"
                        )
                character, portrait, _bank = next(iter(identities))
                for media_id in snapshots[bank].media:
                    key = (character, portrait, bank, media_id)
                    if any(
                        existing_bank == bank and existing_media_id == media_id
                        for (
                            _existing_character,
                            _existing_portrait,
                            existing_bank,
                            existing_media_id,
                        ) in grouped
                    ):
                        continue
                    if any(
                        media_id in streamed_media_ids
                        for streamed_media_ids in snapshots[bank].streamed_routes.values()
                    ):
                        if include_unlinked_bank_media and not include_all_bank_media:
                            continue
                        raise StoryVoiceCandidateError(
                            "--include-all-bank-media cannot prepare unlinked streamed media"
                        )
                    if not any(
                        media_id in media_ids for media_ids in snapshots[bank].routes.values()
                    ):
                        if include_unlinked_bank_media and not include_all_bank_media:
                            continue
                    grouped[key] = []

        candidates = []
        rejected_candidates = []
        report_source_audio_progress(progress, "references", 0, len(grouped))

        def reference_path(identity):
            character, portrait, bank, media_id = identity
            group_slug = "-".join(
                (
                    slugify(character, fallback="character"),
                    slugify(Path(portrait).stem if portrait else "no-portrait"),
                    slugify(Path(bank).stem),
                    str(media_id),
                    f"decoded-v{REFERENCE_DECODE_VERSION}",
                )
            )
            return Path("references") / group_slug / f"{group_slug}.wav"

        def reference_source(item):
            (character, portrait, bank, media_id), source_lines, relative = item
            source_modes = {
                media_id in resolutions[line.line_id].streamed_media_ids
                or media_id not in snapshots[bank].media
                for line in source_lines
            }
            if len(source_modes) > 1:
                raise StoryVoiceCandidateError(
                    f"Conflicting embedded/streamed routes for {bank} media {media_id}"
                )
            snapshot = snapshots[bank]
            event_ids = sorted(
                event_id for event_id, media_ids in snapshot.routes.items() if media_id in media_ids
            )
            if not event_ids:
                raise StoryVoiceCandidateError(
                    f"Embedded media {media_id} has no exact event route in {bank}"
                )
            if source_lines:
                try:
                    payload = resolver.read_media(
                        resolutions[source_lines[0].line_id],
                        media_id,
                        embedded_media=snapshot.media,
                    )
                except StoryAudioResolutionError as error:
                    raise StoryVoiceCandidateError(
                        f"Full routed media {media_id} is unavailable for {source_lines[0].line_id}"
                    ) from error
            else:
                payload = snapshot.media[media_id]
            return payload, event_ids

        def source_evidence(item, source_sha256, event_ids):
            (character, portrait, bank, media_id), source_lines, _relative = item
            return {
                "character": character,
                "portrait": portrait,
                "source_bank": bank,
                "source_bank_sha256": snapshots[bank].sha256,
                "media_id": media_id,
                "source_sha256": source_sha256,
                "reference_decode_version": REFERENCE_DECODE_VERSION,
                "candidate_origin": STORY_LINE_ROUTE if source_lines else EXACT_BANK_UNROUTED_MEDIA,
                "source_event_ids": event_ids,
                "source_lines": [asdict(line) for line in source_lines],
            }

        def rejected_record(item, source_sha256, event_ids, error):
            (staging / item[2]).unlink(missing_ok=True)
            return {
                **source_evidence(item, source_sha256, event_ids),
                "rejection_reason": "unusable_audio",
                "error_type": type(error).__name__,
                "error": str(error),
            }

        def candidate_record(item, source_sha256, reference_sha256, event_ids, metrics):
            (character, portrait, _bank, _media_id), _source_lines, relative = item
            flags = tuple(metrics["technical_flags"])
            return {
                **source_evidence(item, source_sha256, event_ids),
                "reference": relative.as_posix(),
                "reference_sha256": reference_sha256,
                "metrics": {**metrics, "path": relative.as_posix(), "technical_flags": flags},
                "technical_pass": not flags
                or (
                    reference_admission_policy == "audio-only"
                    and flags == ("excessive-silence",)
                    and metrics["silence_ratio"] <= 0.5
                    and metrics["active_duration_seconds"] >= 1.5
                ),
                "manual_content_review_required": True,
                "affected_character_line_count": character_affected[character],
                "affected_portrait_line_count": portrait_affected.get((character, portrait), 0),
            }

        def analyze_imported(item, imported, event_ids):
            try:
                metrics = analyzer(imported.path)
            except UnusableVoiceReferenceError as error:
                return rejected_record(item, imported.source_sha256, event_ids, error)
            return candidate_record(
                item, imported.source_sha256, imported.reference_sha256, event_ids, asdict(metrics)
            )

        def reuse_reference(item, payload, event_ids):
            previous = reusable.get(item[0])
            if previous is None:
                return None
            directory, record = previous
            relative = item[2]
            if record.get("reference") != relative.as_posix():
                return None
            source_sha256 = hashlib.sha256(payload).hexdigest()
            if source_sha256 != record.get("source_sha256"):
                return None
            # Speaker and transcript conflicts depend on the complete current set.
            try:
                candidate = candidate_record(
                    item, source_sha256, record["reference_sha256"], event_ids, record["metrics"]
                )
            except (KeyError, TypeError):
                return None
            source = directory / relative
            target = staging / relative
            try:
                if source.resolve(strict=True) != source or not source.is_file():
                    return None
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(source, target)
                except OSError:
                    shutil.copyfile(source, target)
            except (OSError, RuntimeError):
                target.unlink(missing_ok=True)
                return None
            return candidate

        def decode_reference(item, payload, event_ids):
            (_character, _portrait, bank, media_id), _source_lines, relative = item
            try:
                imported = media_decoder(payload, staging / relative, media_id, decoder, bank=bank)
            except UnusableVoiceReferenceError as error:
                return rejected_record(item, hashlib.sha256(payload).hexdigest(), event_ids, error)
            return analyze_imported(item, imported, event_ids)

        def prepare_reference(item):
            payload, event_ids = reference_source(item)
            reused = reuse_reference(item, payload, event_ids)
            return reused if reused is not None else decode_reference(item, payload, event_ids)

        def prepare_batch(batch):
            reused = []
            missing = []
            for item in batch:
                payload, event_ids = reference_source(item)
                previous = reuse_reference(item, payload, event_ids)
                if previous is None:
                    missing.append((item, payload, event_ids))
                else:
                    reused.append(previous)
            if not missing:
                return reused
            try:
                imported = decode_reference_batch(
                    [
                        (payload, staging / item[2], item[0][3], item[0][2])
                        for item, payload, _event_ids in missing
                    ],
                    decoder,
                )
            except UnusableVoiceReferenceError:
                # A batch cannot identify the unusable item; retry its members individually.
                for item, _payload, _event_ids in missing:
                    (staging / item[2]).unlink(missing_ok=True)
                return reused + [
                    decode_reference(item, payload, event_ids)
                    for item, payload, event_ids in missing
                ]
            return reused + [
                analyze_imported(item, reference, event_ids)
                for (item, _payload, event_ids), reference in zip(missing, imported)
            ]

        items = [
            (identity, source_lines, reference_path(identity))
            for identity, source_lines in sorted(
                grouped.items(),
                key=lambda value: tuple(str(part or "").casefold() for part in value[0]),
            )
        ]
        candidate_order = {item[0]: index for index, item in enumerate(items)}
        independent_paths = len({item[2].as_posix().casefold() for item in items}) == len(items)
        reusable = (
            _published_reference_results(output.parent, grouped, story_sha256, bank_index_sha256)
            if reuse_published_references and independent_paths
            else {}
        )
        if (
            media_decoder is decode_reference_data
            and analyzer is analyze_voice_reference
            and independent_paths
        ):
            batches = (items[offset : offset + 8] for offset in range(0, len(items), 8))
            prepared = _prepare_references_concurrently(prepare_batch, batches)
        else:
            prepared = ((prepare_reference(item),) for item in items)
        try:
            for batch in prepared:
                for candidate in batch:
                    target = rejected_candidates if "rejection_reason" in candidate else candidates
                    target.append(candidate)
                    report_source_audio_progress(
                        progress,
                        "references",
                        len(candidates) + len(rejected_candidates),
                        len(grouped),
                    )
        finally:
            if hasattr(prepared, "close"):
                prepared.close()
        for records in (candidates, rejected_candidates):
            records.sort(
                key=lambda value: candidate_order[
                    (value["character"], value["portrait"], value["source_bank"], value["media_id"])
                ]
            )

        by_reference = {}
        for candidate in candidates:
            by_reference.setdefault(candidate["reference_sha256"], []).append(candidate)
        for same_audio in by_reference.values():
            speaker_identities = {
                (normalize_character_name(candidate["character"]), candidate["portrait"])
                for candidate in same_audio
            }
            for candidate in same_audio:
                speaker_identities.update(
                    media_identities.get((candidate["source_bank"], candidate["media_id"]), ())
                )
            speaker_identity_conflict = len(speaker_identities) > 1
            source_lines = {
                (line["line_id"], line["text_sha256"]): line
                for candidate in same_audio
                for line in candidate["source_lines"]
            }
            associations = [source_lines[key] for key in sorted(source_lines)]
            transcript_conflict = len({line["text_sha256"] for line in associations}) > 1
            for candidate in same_audio:
                candidate["reference_source_lines"] = associations
                candidate["transcript_conflict"] = transcript_conflict
                candidate["speaker_identity_conflict"] = speaker_identity_conflict

        groups = []
        group_keys = sorted(
            {(value["character"], value["portrait"], value["source_bank"]) for value in candidates},
            key=lambda value: tuple(str(part or "").casefold() for part in value),
        )
        for character, portrait, bank in group_keys:
            members = [
                value
                for value in candidates
                if (value["character"], value["portrait"], value["source_bank"])
                == (character, portrait, bank)
            ]
            ranked = sorted(
                members,
                key=lambda value: (
                    not value["technical_pass"],
                    not reference_identity_is_admissible(value, reference_admission_policy),
                    -value["metrics"]["quality_score"],
                    abs(value["metrics"]["duration_seconds"] - 4.0),
                    value["media_id"],
                ),
            )
            groups.append(
                {
                    "character": character,
                    "portrait": portrait,
                    "source_bank": bank,
                    "candidate_count": len(members),
                    "recommended_media_ids_for_audition": [
                        value["media_id"]
                        for value in ranked
                        if value["technical_pass"]
                        and reference_identity_is_admissible(value, reference_admission_policy)
                    ][:3],
                    "manual_review_media_ids_for_audition": [
                        value["media_id"]
                        for value in ranked
                        if is_manual_playable_too_long_candidate(value, reference_admission_policy)
                    ],
                    "manual_content_review_required": True,
                    "affected_character_line_count": character_affected[character],
                    "affected_portrait_line_count": portrait_affected.get((character, portrait), 0),
                }
            )
        report = {
            "schema": REPORT_SCHEMA,
            "schema_version": REPORT_VERSION,
            "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
            "reference_admission_policy": reference_admission_policy,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "story_index": str(story_index),
            "story_index_sha256": story_sha256,
            "bank_index": str(bank_index_path),
            "bank_index_sha256": bank_index_sha256,
            "roles": sorted({line.character for line in lines}, key=str.casefold),
            "source_line_count": len(lines),
            "transcript_evidence_scope": "requested_roles",
            "speaker_identity_evidence_scope": "all_index_routes_and_requested_role_audio",
            "group_count": len(groups),
            "candidate_count": len(candidates),
            "rejected_candidate_count": len(rejected_candidates),
            "outcome": "candidates_prepared" if candidates else "no_usable_candidates",
            "bank_inventory_scope": (
                "complete_exact_bank"
                if include_all_bank_media
                else (
                    "unambiguous_exact_bank" if include_unlinked_bank_media else "story_routed_only"
                )
            ),
            "groups": groups,
            "candidates": candidates,
            "rejected_candidates": rejected_candidates,
            "publication_policy": (
                "Audition evidence only. Do not update a voice manifest until manual "
                "speaker, contamination and multi-speaker review is complete."
            ),
        }
        report_source_audio_progress(
            progress,
            "references",
            len(candidates) + len(rejected_candidates),
            len(grouped),
            "publishing",
        )
        atomic_write_json(staging / "report.json", report)
        if sha256_file(story_index) != story_sha256:
            raise StoryVoiceCandidateError("Story index changed during candidate extraction")
        if sha256_file(bank_index_path) != bank_index_sha256:
            raise StoryVoiceCandidateError("Bank index changed during candidate extraction")
        for bank, snapshot in snapshots.items():
            if sha256_file(snapshot.path) != snapshot.sha256:
                raise StoryVoiceCandidateError(
                    f"Story bank changed during candidate extraction: {bank}"
                )
        try:
            output.mkdir()
        except FileExistsError as error:
            raise StoryVoiceCandidateError(f"Candidate output already exists: {output}") from error
        try:
            for child in sorted(staging.iterdir(), key=lambda value: value.name == "report.json"):
                child.rename(output / child.name)
        except Exception:
            shutil.rmtree(output)
            raise
        staging.rmdir()
        return output / "report.json", report
    except Exception:
        if staging.exists():
            shutil.rmtree(staging)
        raise


def _prepare_references_concurrently(prepare, items):
    items = iter(items)
    with ThreadPoolExecutor(max_workers=4) as workers:
        pending = {workers.submit(prepare, item) for item in islice(items, 4)}
        try:
            while pending:
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    pending.remove(future)
                    yield future.result()
                    if (item := next(items, None)) is not None:
                        pending.add(workers.submit(prepare, item))
        finally:
            for future in pending:
                future.cancel()


def create_parser():
    parser = argparse.ArgumentParser(
        description=("Build a checksum-bound audition set from installed same-speaker story audio")
    )
    parser.add_argument(
        "--role",
        action="append",
        dest="roles",
        required=True,
        help="Exact story voice character; repeat for multiple roles",
    )
    parser.add_argument("--story-index", type=Path)
    parser.add_argument("--bank-index", type=Path, default=default_bank_index)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--decoder", default="vgmstream-cli")
    parser.add_argument(
        "--reference-admission-policy",
        choices=REFERENCE_ADMISSION_POLICIES,
        default="transcript-bound",
    )
    parser.add_argument(
        "--include-all-bank-media",
        action="store_true",
        help=(
            "Include every event-routed medium from a bank only when that bank "
            "maps to one requested role/portrait identity"
        ),
    )
    return parser


def main(arguments=None):
    options = create_parser().parse_args(arguments)
    try:
        report_path, report = build_story_voice_candidates(
            options.story_index,
            options.bank_index,
            options.roles,
            options.output,
            decoder=options.decoder,
            include_all_bank_media=options.include_all_bank_media,
            reference_admission_policy=options.reference_admission_policy,
        )
    except (
        AudioConversionError,
        GameVoiceImportError,
        OSError,
        PlayableVoiceError,
        StoryVoiceCandidateError,
        VoiceReferenceQualityError,
        WwiseBankError,
    ) as error:
        print(error, file=sys.stderr)
        return 1
    if not report["candidate_count"]:
        print(
            f"No usable voice candidates; {report['rejected_candidate_count']} "
            f"unusable audio rejection(s) recorded in {report_path}",
            file=sys.stderr,
        )
        return 1
    print(
        f"Prepared {report['candidate_count']} checksum-bound candidates across "
        f"{report['group_count']} portrait/bank groups in {report_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
