import argparse
import hashlib
import json
import logging
from contextlib import contextmanager
from pathlib import Path

from vntts_artifacts.atomic_io import atomic_write_json
from vntts_artifacts.file_integrity import sha256_file
from vntts_artifacts.voice_manifest import (
    load_voice_manifest,
    normalize_character_name,
    write_voice_manifest,
)

import r1999extractor
from r1999extractor.cli import cli_error
from r1999extractor.index_checksums import index_sha256
from r1999extractor.narrator_references import prepare_narrator_references
from r1999extractor.playable_voice import extract_playable_voice_lines
from r1999extractor.reverse1999_catalog import (
    _load_overlay,
    build_catalog_document,
    default_overlay_path,
    write_catalog,
)
from r1999extractor.reverse1999_config import (
    extract_character_identities,
    find_game_config_directory,
    load_config_directory,
)
from r1999extractor.reverse1999_index import build_bank_index, index_version
from r1999extractor.reverse1999_voice_import import (
    REFERENCE_DECODE_VERSION,
    find_game_audio_directory,
)
from r1999extractor.settings import get_local_data_directory
from r1999extractor.source_audio_progress import (
    SourceAudioProgressCallback,
    SourceAudioProgressStream,
    report_source_audio_progress,
)
from r1999extractor.story_audio import StoryAudioResolver, build_audio_registry
from r1999extractor.story_index import (
    StoryLine,
    enrich_story_sources,
    extract_story_lines,
    find_story_bundle,
    resolve_story_audio,
    write_story_index,
)
from r1999extractor.story_portraits import StoryPortraitError, extract_story_portraits
from r1999extractor.story_voice_candidates import (
    CANDIDATE_ADMISSION_POLICY_VERSION,
    REFERENCE_ADMISSION_POLICIES,
    REPORT_SCHEMA,
    SUPPORTED_REPORT_VERSIONS,
    build_story_voice_candidates,
    reference_identity_is_admissible,
)
from r1999extractor.structured_story import audit_story_like_tables

PLAYER_VOICE_CANDIDATES_FIELD = "vntts.player.voice_candidates"
PLAYER_VOICE_CANDIDATES_SCHEMA = "vntts.player-voice-candidates"
PLAYER_VOICE_CANDIDATES_VERSION = 7
PLAYER_VOICE_CANDIDATE_CATALOG_VERSION = 7
DISCOVERY_LOGGER_NAME = "r1999extractor.discovery"


class BootstrapError(RuntimeError):
    pass


@contextmanager
def _bootstrap_discovery_logging():
    logger = logging.getLogger(DISCOVERY_LOGGER_NAME)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    previous_level = logger.level
    previous_propagate = logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate


def prepare_player_voice_candidates(
    *,
    roles,
    data_directory=None,
    target_story_index=None,
    narrator=False,
    narrator_line_id=None,
    reference_admission_policy="transcript-bound",
    progress: SourceAudioProgressCallback | None = None,
    cached_only: bool = False,
    load_cached_manifest=load_voice_manifest,
):
    """Build or reuse candidates, or return None on a cache-only miss."""
    if cached_only and narrator:
        raise BootstrapError("Cache-only lookup requires player voice candidates")
    if reference_admission_policy not in REFERENCE_ADMISSION_POLICIES:
        raise BootstrapError("Unknown reference admission policy")
    roles = tuple(
        sorted(
            {str(role).strip() for role in roles if str(role).strip()},
            key=lambda value: normalize_character_name(value),
        )
    )
    if not roles:
        raise BootstrapError("At least one voice candidate role is required")
    output = (
        Path(data_directory or get_local_data_directory()).expanduser().resolve() / "reverse1999"
    )
    target_story_index = (
        Path(target_story_index).expanduser().resolve()
        if target_story_index
        else output / "story-index.jsonl"
    )
    reference_story_index = output / "narrator-index.jsonl"
    bank_index = output / "english-bank-index.json"
    if narrator:
        required_indexes = (reference_story_index,)
        use_playable_speech_only = False
    else:
        use_playable_speech_only = reference_story_index.is_file()
        if not use_playable_speech_only:
            reference_story_index = target_story_index
        required_indexes = (target_story_index, reference_story_index)
    if not all(path.is_file() for path in required_indexes) or not bank_index.is_file():
        raise BootstrapError("Import the installed game before preparing character voices")
    if narrator:
        if len(roles) != 1:
            raise BootstrapError("Choose one narrator character at a time")
        try:
            return prepare_narrator_references(
                reference_story_index,
                bank_index,
                roles[0],
                output / "voice-candidates",
                line_id=narrator_line_id,
            )
        except (OSError, RuntimeError, ValueError) as error:
            raise BootstrapError(f"Unable to prepare narrator speech: {error}") from error
    target_story_sha256 = index_sha256(target_story_index)
    reference_story_sha256 = (
        target_story_sha256
        if reference_story_index == target_story_index
        else index_sha256(reference_story_index)
    )
    identity = hashlib.sha256(
        json.dumps(
            {
                "target_story_index_sha256": target_story_sha256,
                "reference_story_index_sha256": reference_story_sha256,
                "playable_speech_only": use_playable_speech_only,
                "reference_decode_version": REFERENCE_DECODE_VERSION,
                "unlinked_bank_media_policy_version": 2,
                "candidate_catalog_version": PLAYER_VOICE_CANDIDATE_CATALOG_VERSION,
                "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                "reference_admission_policy": reference_admission_policy,
                "bank_index_sha256": index_sha256(bank_index),
                "roles": [normalize_character_name(role) for role in roles],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:24]
    directory = output / "voice-candidates" / identity
    report_path = directory / "report.json"
    manifest_path = directory / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest, _entries = load_cached_manifest(manifest_path, allow_legacy=False)
            evidence = manifest.get(PLAYER_VOICE_CANDIDATES_FIELD)
            if (
                isinstance(evidence, dict)
                and evidence.get("story_index_sha256") == target_story_sha256
                and type(evidence.get("schema_version")) is int
                and evidence.get("schema_version") == PLAYER_VOICE_CANDIDATES_VERSION
                and evidence.get("reference_admission_policy") == reference_admission_policy
            ):
                return manifest_path
        except (OSError, RuntimeError, ValueError):
            pass
    if cached_only:
        return None
    try:
        if report_path.is_file():
            report = json.loads(report_path.read_text(encoding="utf-8"))
        else:
            report_path, report = build_story_voice_candidates(
                reference_story_index,
                bank_index,
                roles,
                directory,
                playable_speech_only=use_playable_speech_only,
                include_unlinked_bank_media=True,
                reference_admission_policy=reference_admission_policy,
                **({"progress": progress} if progress is not None else {}),
            )
        return _publish_player_voice_manifest(
            report_path,
            report,
            manifest_path,
            reference_story_index,
            target_story_index,
            reference_story_sha256,
            target_story_sha256,
            reference_admission_policy=reference_admission_policy,
            progress=progress,
        )
    except (OSError, RuntimeError, ValueError) as error:
        raise BootstrapError(f"Unable to prepare character voice candidates: {error}") from error


def _publish_player_voice_manifest(
    report_path,
    report,
    manifest_path,
    reference_story_index,
    target_story_index,
    reference_story_sha256,
    target_story_sha256,
    *,
    reference_admission_policy="transcript-bound",
    progress: SourceAudioProgressCallback | None = None,
):
    reference_story_index = Path(reference_story_index).resolve()
    target_story_index = Path(target_story_index).resolve()
    if (
        not isinstance(report, dict)
        or report.get("schema") != REPORT_SCHEMA
        or type(report.get("schema_version")) is not int
        or report.get("schema_version") not in SUPPORTED_REPORT_VERSIONS
        or Path(report.get("story_index", "")).expanduser().resolve() != reference_story_index
        or report.get("story_index_sha256") != reference_story_sha256
        or sha256_file(reference_story_index) != reference_story_sha256
        or (
            reference_story_sha256
            if target_story_index == reference_story_index
            else sha256_file(target_story_index)
        )
        != target_story_sha256
    ):
        raise BootstrapError("Voice candidate report story index changed")
    if (
        reference_admission_policy not in REFERENCE_ADMISSION_POLICIES
        or report.get("reference_admission_policy") != reference_admission_policy
    ):
        raise BootstrapError("Voice candidate report reference admission policy differs")
    if (
        type(report.get("admission_policy_version")) is not int
        or report.get("admission_policy_version") != CANDIDATE_ADMISSION_POLICY_VERSION
    ):
        raise BootstrapError("Voice candidate report admission policy is stale; rebuild candidates")
    recommended = {
        (
            group.get("character"),
            group.get("portrait"),
            group.get("source_bank"),
            media_id,
        )
        for group in report.get("groups", ())
        if isinstance(group, dict)
        for media_id in group.get("recommended_media_ids_for_audition", ())
    }
    manual_review = {
        (
            group.get("character"),
            group.get("portrait"),
            group.get("source_bank"),
            media_id,
        )
        for group in report.get("groups", ())
        if isinstance(group, dict)
        for media_id in group.get("manual_review_media_ids_for_audition", ())
    }
    clean = {
        (
            candidate.get("character"),
            candidate.get("portrait"),
            candidate.get("source_bank"),
            candidate.get("media_id"),
        )
        for candidate in report.get("candidates", ())
        if isinstance(candidate, dict)
        and candidate.get("technical_pass") is True
        and reference_identity_is_admissible(candidate, reference_admission_policy)
        and candidate.get("candidate_origin") == "story_line_route"
    }
    published = recommended | clean | manual_review
    if reference_admission_policy == "audio-only":
        published &= {
            (
                candidate.get("character"),
                candidate.get("portrait"),
                candidate.get("source_bank"),
                candidate.get("media_id"),
            )
            for candidate in report.get("candidates", ())
            if isinstance(candidate, dict)
            and reference_identity_is_admissible(candidate, reference_admission_policy)
        }
    portrait_hashes = _prepare_player_portraits(
        reference_story_index,
        {
            candidate.get("portrait")
            for candidate in report.get("candidates", ())
            if (
                candidate.get("character"),
                candidate.get("portrait"),
                candidate.get("source_bank"),
                candidate.get("media_id"),
            )
            in published
        },
        progress=progress,
    )
    voices = []
    variants = []
    root = Path(report_path).resolve().parent
    for candidate in report.get("candidates", ()):
        identity = (
            candidate.get("character"),
            candidate.get("portrait"),
            candidate.get("source_bank"),
            candidate.get("media_id"),
        )
        if identity not in published:
            continue
        reference = str(candidate.get("reference") or "").strip()
        reference_path = (root / reference).resolve()
        try:
            reference_path.relative_to(root)
        except ValueError as error:
            raise BootstrapError("Voice candidate reference escapes its report") from error
        reference_sha256 = str(candidate.get("reference_sha256") or "").strip()
        if reference_path.is_symlink() or sha256_file(reference_path) != reference_sha256:
            raise BootstrapError("Voice candidate reference changed before publication")
        variant_id = hashlib.sha256(
            json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        voice_character = f"Player candidate {candidate['character']} {variant_id[:12]}"
        voices.append(
            {
                "character": voice_character,
                "speaker": f"player-candidate:{variant_id}",
                "references": [reference],
            }
        )
        source_lines = candidate.get("source_lines", ())
        metrics = candidate.get("metrics", {})
        source_excerpts = sorted(
            (
                {
                    "line_id": str(line.get("line_id") or "").strip(),
                    "title": str(line.get("collection_title") or "").strip() or None,
                    "text": str(line.get("text") or "").strip(),
                }
                for line in source_lines
                if isinstance(line, dict) and str(line.get("text") or "").strip()
            ),
            key=lambda value: (
                value["line_id"].casefold(),
                value["title"] or "",
                value["text"],
            ),
        )
        seen_texts = set()
        distinct_excerpts = []
        for excerpt in source_excerpts:
            if excerpt["text"] not in seen_texts:
                distinct_excerpts.append(excerpt)
                seen_texts.add(excerpt["text"])
        variants.append(
            {
                "variant_id": variant_id,
                "character": candidate["character"],
                "portrait": candidate.get("portrait"),
                "portrait_image_sha256": _portrait_hash(
                    portrait_hashes,
                    candidate.get("portrait"),
                ),
                "source_bank": candidate["source_bank"],
                "source_voice_ids": sorted(
                    {
                        str(line.get("source_audio_id") or "").strip()
                        for line in source_lines
                        if isinstance(line, dict) and str(line.get("source_audio_id") or "").strip()
                    },
                    key=str.casefold,
                ),
                "voice_character": voice_character,
                "reference_sha256": reference_sha256,
                "source_line_ids": sorted(
                    {
                        str(line.get("line_id") or "").strip()
                        for line in source_lines
                        if isinstance(line, dict) and str(line.get("line_id") or "").strip()
                    },
                    key=str.casefold,
                ),
                "source_excerpts": distinct_excerpts,
                "source_event_ids": candidate.get("source_event_ids", []),
                "candidate_origin": candidate.get("candidate_origin"),
                "duration_seconds": metrics.get("duration_seconds"),
                "quality_score": metrics.get("quality_score"),
            }
        )
    if not voices:
        raise BootstrapError(
            "No technically usable character voice candidates were found; "
            f"{len(report.get('rejected_candidates', ()))} unusable audio rejection(s) "
            f"recorded in {report_path}"
        )
    report_sha256 = sha256_file(report_path)
    manifest = {
        "version": 2,
        "game": "reverse1999",
        "language": "en",
        "voices": voices,
        PLAYER_VOICE_CANDIDATES_FIELD: {
            "schema": PLAYER_VOICE_CANDIDATES_SCHEMA,
            "schema_version": PLAYER_VOICE_CANDIDATES_VERSION,
            "reference_admission_policy": reference_admission_policy,
            "story_index_sha256": target_story_sha256,
            "candidate_report": report_path.name,
            "candidate_report_sha256": report_sha256,
            "variants": variants,
        },
    }
    write_voice_manifest(manifest_path, manifest)
    return manifest_path


def _prepare_player_portraits(story_index, portraits, *, progress=None):
    try:
        with Path(story_index).open(encoding="utf-8") as source:
            metadata = json.loads(next(source))
        if not isinstance(metadata, dict):
            return {}
        source_bundle = metadata.get("source_bundle")
        if not isinstance(source_bundle, str) or not source_bundle.strip():
            return {}
        return extract_story_portraits(
            Path(source_bundle).expanduser().resolve().parent,
            portraits,
            Path(story_index).resolve().parent / "portraits",
            cache_key=sha256_file(story_index),
            **({"progress": progress} if progress is not None else {}),
        )
    except (OSError, StopIteration, json.JSONDecodeError, StoryPortraitError):
        return {}


def _portrait_hash(hashes, portrait):
    if portrait is None:
        return None
    text = str(portrait).strip()
    if not text or "\\" in text or Path(text).name != text:
        return None
    return hashes.get(Path(text).with_suffix(".png").name)


def bootstrap_local_artifacts(
    *,
    resource_root=None,
    config_directory=None,
    game_audio_directory=None,
    data_directory=None,
    overlay_path=None,
    game_version="installed",
    progress=None,
    source_progress: SourceAudioProgressCallback | None = None,
    discovery_logger=None,
):
    progress = progress or (lambda _message: None)
    data_directory = Path(data_directory or get_local_data_directory()).expanduser().resolve()
    output = data_directory / "reverse1999"
    output.mkdir(parents=True, exist_ok=True)
    if config_directory is None:
        if discovery_logger is not None:
            discovery_logger.info("Bootstrap config directory: automatic discovery")
        config_directory = find_game_config_directory(logger=discovery_logger)
    elif discovery_logger is not None:
        discovery_logger.info("Bootstrap config directory: supplied %s", config_directory)
    if config_directory is None:
        raise BootstrapError("Unable to find installed game configs")
    if game_audio_directory is None:
        if discovery_logger is not None:
            discovery_logger.info("Bootstrap English audio directory: automatic discovery")
        game_audio_directory = find_game_audio_directory(logger=discovery_logger)
    elif discovery_logger is not None:
        discovery_logger.info(
            "Bootstrap English audio directory: supplied %s", game_audio_directory
        )
    if game_audio_directory is None:
        raise BootstrapError("Unable to find installed English game audio")
    if discovery_logger is not None:
        discovery_logger.info(
            "Bootstrap story resource root: %s",
            "automatic discovery" if resource_root is None else resource_root,
        )
    bundle = find_story_bundle(resource_root, logger=discovery_logger)
    if bundle is None:
        raise BootstrapError("Unable to find installed story bundle")

    progress("Loading encrypted configuration")
    report_source_audio_progress(source_progress, "configuration", 0, 0)
    language, tables = load_config_directory(config_directory)
    progress("Indexing installed Wwise banks")
    report_source_audio_progress(source_progress, "banks", 0, 0)
    bank_index_path = output / "english-bank-index.json"
    bank_index, _path = build_bank_index(
        game_audio_directory,
        output=bank_index_path,
        progress=lambda current, total, _bank, _reused: report_source_audio_progress(
            source_progress, "banks", current, total
        ),
    )
    progress("Building local NPC catalog")
    overlay_path = overlay_path or output / default_overlay_path.name
    catalog = build_catalog_document(
        language,
        tables,
        bank_index,
        overlay=_load_overlay(overlay_path),
        game_version=game_version,
    )
    catalog_path = write_catalog(catalog, output / "npc-catalog.json")

    progress("Extracting story and config-only dialogue")
    report_source_audio_progress(source_progress, "story-assets", 0, 0)
    lines = extract_story_lines(
        bundle,
        progress=lambda current, total, _source: report_source_audio_progress(
            source_progress, "story-assets", current, total
        ),
    )
    report_source_audio_progress(source_progress, "artifacts", 0, 0)
    lines = enrich_story_sources(lines, language, tables)
    resolver = StoryAudioResolver(build_audio_registry(tables), bank_index)
    lines = resolve_story_audio(lines, resolver)
    story_path = write_story_index(lines, output / "story-index.jsonl", bundle=bundle)

    progress("Indexing playable narrator voices")
    narrator_lines = list(lines)
    installed_banks = {
        entry["filename"] for entry in bank_index["banks"] if entry.get("embedded_media_ids")
    }
    narrator_banks = {}
    voiced_ids = {
        str(row[0])
        for row in tables.get("json_character_voice", ())
        if isinstance(row, list) and len(row) > 16 and str(row[1]).strip()
    }
    for identity in extract_character_identities(language, tables).values():
        bank = f"hero{identity.character_id}_mainstory.bnk"
        if bank in installed_banks:
            narrator_banks[identity.display_name] = bank
        if identity.character_id not in voiced_ids:
            continue
        for sequence, voice in enumerate(
            extract_playable_voice_lines(language, tables, identity.character_id, resolver)
        ):
            if voice.source_audio_status != "installed" or not voice.text.strip():
                continue
            narrator_lines.append(
                StoryLine(
                    record_type="line",
                    line_id=f"playable-voice:{identity.character_id}:{voice.voice_id}:{sequence}",
                    chapter=f"playable-voice:{identity.character_id}",
                    sequence=sequence,
                    speaker=voice.character,
                    voice_character=voice.character,
                    text=voice.text,
                    text_sha256=voice.text_sha256,
                    source=voice.source_table,
                    portrait=None,
                    source_voice_id=voice.voice_id,
                    source_voice_spec=None,
                    display_seconds=None,
                    kind="dialogue",
                    audio_status=voice.source_audio_status,
                    audio_reason=voice.source_audio_reason,
                    source_event=voice.source_event,
                    source_bank=voice.source_bank,
                    source_media_ids=voice.source_media_ids,
                    available_media_ids=voice.available_media_ids,
                    source_kind=voice.source_kind,
                    collection_title=voice.title,
                )
            )
    narrator_path = write_story_index(
        narrator_lines, output / "narrator-index.jsonl", bundle=bundle
    )
    atomic_write_json(output / "narrator-banks.json", narrator_banks, sort_keys=True)

    progress("Auditing story source coverage")
    report_source_audio_progress(source_progress, "artifacts", 0, 0, "publishing")
    audit = audit_story_like_tables(language, tables)
    audit.update({"schema": "r1999.story-source-audit", "schema_version": 1})
    audit_path = atomic_write_json(output / "story-source-audit.json", audit, sort_keys=True)
    return {
        "bank_index": bank_index_path,
        "catalog": catalog_path,
        "story_index": story_path,
        "narrator_index": narrator_path,
        "source_audit": audit_path,
        "story_line_count": len(lines),
    }


def create_parser():
    parser = argparse.ArgumentParser(
        description="Rebuild every local extractor artifact from an installed game."
    )
    parser.add_argument("--resource-root", type=Path)
    parser.add_argument("--config-directory", type=Path)
    parser.add_argument("--game-audio-directory", type=Path)
    parser.add_argument("--data-directory", type=Path)
    parser.add_argument("--overlay", type=Path)
    parser.add_argument("--game-version", default="installed")
    parser.add_argument("--prepare-voice-candidates-only", action="store_true")
    parser.add_argument("--target-story-index", type=Path)
    parser.add_argument("--narrator", action="store_true")
    parser.add_argument("--narrator-line-id")
    parser.add_argument("--voice-candidate-role", action="append", default=[])
    parser.add_argument(
        "--reference-admission-policy",
        choices=REFERENCE_ADMISSION_POLICIES,
        default="transcript-bound",
    )
    parser.add_argument("--progress-stdout", action="store_true")
    return parser


def main(arguments=None):
    with _bootstrap_discovery_logging() as discovery_logger:
        options = create_parser().parse_args(arguments)
        discovery_logger.info(
            "Bootstrap CLI start: package=%s bank_index_version=%s",
            r1999extractor.__file__,
            index_version,
        )
        try:
            if options.prepare_voice_candidates_only:
                manifest = prepare_player_voice_candidates(
                    roles=options.voice_candidate_role,
                    data_directory=options.data_directory,
                    target_story_index=options.target_story_index,
                    narrator=options.narrator,
                    narrator_line_id=options.narrator_line_id,
                    reference_admission_policy=options.reference_admission_policy,
                    **(
                        {"progress": SourceAudioProgressStream()} if options.progress_stdout else {}
                    ),
                )
                print(json.dumps({"voice_manifest": str(manifest)}, sort_keys=True))
                return 0
            result = bootstrap_local_artifacts(
                resource_root=options.resource_root,
                config_directory=options.config_directory,
                game_audio_directory=options.game_audio_directory,
                data_directory=options.data_directory,
                overlay_path=options.overlay,
                game_version=options.game_version,
                progress=lambda message: print(message, flush=True),
                source_progress=(SourceAudioProgressStream() if options.progress_stdout else None),
                discovery_logger=discovery_logger,
            )
        except (BootstrapError, OSError, ValueError) as error:
            return cli_error(error)
        print(f"Built {result['story_line_count']} story lines and source artifacts")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
