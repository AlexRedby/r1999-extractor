"""Measure installed game audio for automatically matched sound-only captions."""

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from r1999extractor.reverse1999_index import (
    Reverse1999IndexError,
    audio_bank_layout,
    index_version,
    inspect_bank_entry,
)
from r1999extractor.source_audio_duration import SourceAudioDurationProbe
from r1999extractor.story_audio import (
    AudioConfiguration,
    StoryAudioResolutionError,
    StoryAudioResolver,
    normalize_audio_id,
    wwise_event_id,
)
from r1999extractor.wwise import AudioConversionError

_BANK_NAME = re.compile(r"[a-z0-9_][a-z0-9_-]*(?:\.bnk)?")


@dataclass(frozen=True)
class StoryEffect:
    audio_id: str
    wait_seconds: float


def _common_audio_directories(audio_directory: Path) -> tuple[Path, ...]:
    _, directories = audio_bank_layout(audio_directory)
    return tuple(
        directory.parent if directory.name.casefold() == "en" else directory
        for directory in directories
    )


def effect_bank_stamp(audio_directory: Path) -> tuple[str | int, ...]:
    """Fingerprint the common bank files without opening them."""
    stamp: list[str | int] = ["reverse1999-story-effects-v1"]
    try:
        directories = _common_audio_directories(audio_directory)
    except (OSError, RuntimeError, ValueError):
        return tuple(stamp)
    for directory in directories:
        try:
            with os.scandir(directory) as entries:
                for entry in sorted(entries, key=lambda entry: entry.name):
                    if not entry.name.casefold().endswith(".bnk"):
                        continue
                    status = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(status.st_mode):
                        stamp.extend((entry.path, status.st_size, status.st_mtime_ns))
        except OSError:
            continue
    return tuple(stamp)


def _effect_bank(audio_directory: Path, filename: str) -> tuple[Path, int, int] | None:
    for directory in _common_audio_directories(audio_directory):
        path = directory / filename
        try:
            status = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISREG(status.st_mode):
            return path, status.st_size, status.st_mtime_ns
        return None
    return None


@lru_cache(maxsize=256)
def _effect_duration(
    bank: Path, size: int, mtime_ns: int, audio_id: str, event: str, decoder: str
) -> float | None:
    entry = inspect_bank_entry(bank, bank.parent)
    if entry.get("error") or (entry["size"], entry["mtime_ns"]) != (size, mtime_ns):
        raise StoryAudioResolutionError("Effect bank unavailable or changed")
    event_id = wwise_event_id(event)
    events = [route for route in entry["events"] if route["event_id"] == event_id]
    if len(events) != 1:
        return None
    (route,) = events
    if (
        len(route["action_ids"]) != 1
        or len(route["actions"]) != 1
        or route["actions"][0]["action_type"] & 0xFF00 != 0x0400
        or len(route["sound_ids"]) != 1
        or len(route["media_ids"]) != 1
        or route["streamed_media_ids"]
        or entry["embedded_media_ids"].count(route["media_ids"][0]) != 1
    ):
        return None
    # The bank just validated above is the only source for resolving the event.
    configuration = AudioConfiguration(audio_id, event, bank.name, "story_audio_cues")
    resolver = StoryAudioResolver(
        {configuration.audio_id: configuration},
        {
            "version": index_version,
            "game_audio_directory": str(bank.parent),
            "banks": [entry],
        },
    )
    resolution = resolver.resolve(configuration.audio_id)
    timing = SourceAudioDurationProbe(resolver, decoder=decoder).probe(resolution)
    if timing is None:
        raise StoryAudioResolutionError("Effect duration unavailable")
    return timing.duration_seconds


def story_effect(
    cue: Mapping, audio_directory: Path, *, decoder: str = "vgmstream-cli"
) -> StoryEffect | None:
    """Return the end time of a matched cue proved by a local installed bank."""
    audio_id = normalize_audio_id(cue["source_audio_id"])
    bank_name = cue["source_bank"].casefold()
    if not audio_id or audio_id == "0" or not _BANK_NAME.fullmatch(bank_name):
        return None
    filename = f"{bank_name.removesuffix('.bnk')}.bnk"
    try:
        bank = _effect_bank(audio_directory, filename)
        if bank is None:
            return None
        duration = _effect_duration(*bank, audio_id, cue["source_event"].casefold(), decoder)
    except (
        OSError,
        ValueError,
        Reverse1999IndexError,
        StoryAudioResolutionError,
        AudioConversionError,
    ):
        return None
    if duration is None:
        return None
    return StoryEffect(audio_id, cue["localized_parameter_2"] + duration)
