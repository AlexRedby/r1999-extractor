"""Identify prepared player voice catalogs without loading the extraction tools."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from vntts_artifacts.voice_manifest import load_voice_manifest, normalize_character_name

from r1999extractor.index_checksums import index_sha256
from r1999extractor.settings import get_local_data_directory

PLAYER_VOICE_CANDIDATES_FIELD = "vntts.player.voice_candidates"
PLAYER_VOICE_CANDIDATES_SCHEMA = "vntts.player-voice-candidates"
PLAYER_VOICE_CANDIDATES_VERSION = 7
PLAYER_VOICE_CANDIDATE_CATALOG_VERSION = 7
REFERENCE_DECODE_VERSION = 2
CANDIDATE_ADMISSION_POLICY_VERSION = 3
REFERENCE_ADMISSION_POLICIES = ("transcript-bound", "audio-only")


class PlayerVoiceCacheError(RuntimeError):
    """A player candidate lookup lacks valid inputs."""


def voice_candidate_roles(roles):
    names = tuple(
        sorted(
            {str(role).strip() for role in roles if str(role).strip()},
            key=normalize_character_name,
        )
    )
    if not names:
        raise PlayerVoiceCacheError("At least one voice candidate role is required")
    return names


@dataclass(frozen=True)
class PlayerVoiceCache:
    roles: tuple[str, ...]
    target_story_index: Path
    reference_story_index: Path
    bank_index: Path
    playable_speech_only: bool
    target_story_sha256: str
    reference_story_sha256: str
    reference_admission_policy: str
    manifest_path: Path

    def existing_manifest(self, *, load_cached_manifest=load_voice_manifest):
        if self.manifest_path.is_file():
            try:
                manifest, _entries = load_cached_manifest(self.manifest_path, allow_legacy=False)
                evidence = manifest.get(PLAYER_VOICE_CANDIDATES_FIELD)
                if (
                    isinstance(evidence, dict)
                    and evidence.get("story_index_sha256") == self.target_story_sha256
                    and type(evidence.get("schema_version")) is int
                    and evidence["schema_version"] == PLAYER_VOICE_CANDIDATES_VERSION
                    and evidence.get("reference_admission_policy")
                    == self.reference_admission_policy
                ):
                    return self.manifest_path
            except (OSError, RuntimeError, ValueError):
                pass
        return None


def player_voice_cache(
    *,
    roles,
    data_directory=None,
    target_story_index=None,
    reference_admission_policy="transcript-bound",
):
    if reference_admission_policy not in REFERENCE_ADMISSION_POLICIES:
        raise PlayerVoiceCacheError("Unknown reference admission policy")
    roles = voice_candidate_roles(roles)
    output = (
        Path(data_directory or get_local_data_directory()).expanduser().resolve() / "reverse1999"
    )
    target = (
        Path(target_story_index).expanduser().resolve()
        if target_story_index
        else output / "story-index.jsonl"
    )
    references = output / "narrator-index.jsonl"
    banks = output / "english-bank-index.json"
    playable_speech_only = references.is_file()
    if not playable_speech_only:
        references = target
    if not target.is_file() or not banks.is_file():
        raise PlayerVoiceCacheError("Import the installed game before preparing character voices")
    target_digest = index_sha256(target)
    reference_digest = target_digest if references == target else index_sha256(references)
    identity = hashlib.sha256(
        json.dumps(
            {
                "target_story_index_sha256": target_digest,
                "reference_story_index_sha256": reference_digest,
                "playable_speech_only": playable_speech_only,
                "reference_decode_version": REFERENCE_DECODE_VERSION,
                "unlinked_bank_media_policy_version": 2,
                "candidate_catalog_version": PLAYER_VOICE_CANDIDATE_CATALOG_VERSION,
                "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                "reference_admission_policy": reference_admission_policy,
                "bank_index_sha256": index_sha256(banks),
                "roles": [normalize_character_name(role) for role in roles],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:24]
    return PlayerVoiceCache(
        roles,
        target,
        references,
        banks,
        playable_speech_only,
        target_digest,
        reference_digest,
        reference_admission_policy,
        output / "voice-candidates" / identity / "manifest.json",
    )
