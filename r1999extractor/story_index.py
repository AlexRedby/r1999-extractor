import argparse
import hashlib
import json
import logging
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path

from vntts_artifacts.hashing import text_sha256
from vntts_artifacts.story_index import write_story_index as write_story_index_document

from r1999extractor import STORY_TEXT_POLICY
from r1999extractor.reverse1999_aliases import voice_character_for_speaker
from r1999extractor.reverse1999_config import (
    Reverse1999ConfigError,
    find_game_config_directory,
    game_resource_roots,
    load_config_directory,
)
from r1999extractor.reverse1999_index import (
    Reverse1999IndexError,
    bank_index_staleness_reasons,
    build_bank_index,
)
from r1999extractor.reverse1999_index import (
    default_output as default_bank_index,
)
from r1999extractor.reverse1999_voice_import import find_game_audio_directory
from r1999extractor.settings import get_local_data_directory
from r1999extractor.source_audio_duration import (
    SourceAudioDurationProbe,
    classify_source_audio_completeness,
    probe_source_audio_timing,
)
from r1999extractor.source_audio_policy import (
    MAIN_STORY_SOURCE_AUDIO_REASON,
    apply_main_story_source_audio_policy,
    classify_story_audio_cue,
    effective_source_audio,
    has_full_main_story_source_audio,
)
from r1999extractor.story_audio import (
    StoryAudioResolutionError,
    StoryAudioResolver,
    build_audio_registry,
)
from r1999extractor.story_graph import StoryGraphError, ordered_step_ids, parse_story_graph

story_asset_name = "configs/story"
story_bundle_filename = f"{hashlib.md5(story_asset_name.encode()).hexdigest()}.dat"
default_output = get_local_data_directory() / "reverse1999" / "story-index.jsonl"
_MAX_STORY_DISCOVERY_LOG_PATHS = 20
rich_text_pattern = re.compile(r"<[^>]*>")
_position_prefix = re.compile(r"^[+-]?[0-9]+,[+-]?[0-9]+#")
hero_story_link_pattern = re.compile(r"\[([0-9]+)\]")
latin_pattern = re.compile(r"[A-Za-z]")
cjk_pattern = re.compile(r"[\u3400-\u9fff]")
ascii_word_pattern = re.compile(r"[A-Za-z]{2,}")

source_audio_status_by_extractor_status = {
    "configured_unavailable": "unavailable",
    "installed": "available",
    "no_audio": "absent",
    "unchecked": "unknown",
    "unresolved": "unknown",
}

collection_kind_order = {
    "main_story": 0,
    "anecdote": 1,
    "character_story": 2,
}


class Reverse1999StoryError(RuntimeError):
    pass


@dataclass(frozen=True)
class StoryAudioCue:
    cue_index: int
    source_audio_id: str
    parameter_code_1: int
    localized_parameter_2: float
    parameter_code_3: int
    scalar_parameter_4: float
    localized_parameter_5: float
    parameter_code_6: int
    audio_status: str = "unchecked"
    audio_reason: str = "not_resolved"
    source_event: str | None = None
    source_bank: str | None = None
    source_media_ids: tuple[int, ...] = ()
    available_media_ids: tuple[int, ...] = ()
    audio_kind: str = "unknown"


@dataclass(frozen=True)
class StoryLine:
    record_type: str
    line_id: str
    chapter: str
    sequence: int
    speaker: str
    text: str
    source: str
    portrait: str | None
    source_voice_id: str | None
    source_voice_spec: str | None
    display_seconds: float | None
    kind: str
    voice_character: str
    text_sha256: str
    previous_text: str | None = None
    next_text: str | None = None
    speakable: bool = True
    filter_reason: str | None = None
    audio_status: str = "unchecked"
    audio_reason: str = "not_resolved"
    source_event: str | None = None
    source_bank: str | None = None
    source_media_ids: tuple[int, ...] = ()
    available_media_ids: tuple[int, ...] = ()
    source_audio_duration_seconds: float | None = None
    source_audio_duration_media_id: int | None = None
    source_audio_duration_media_sha256: str | None = None
    source_audio_duration_sample_rate: int | None = None
    source_audio_duration_sample_count: int | None = None
    source_audio_duration_decoder: str | None = None
    source_audio_cue_index: int | None = None
    source_audio_wait_seconds: float | None = None
    source_audio_completeness: str = "unknown"
    source_audio_completeness_reason: str | None = None
    story_audio_cues: tuple[StoryAudioCue, ...] = ()
    source_kind: str = "story"
    story_group: str | None = None
    story_title: str | None = None
    episode_title: str | None = None
    story_order: int | None = None
    collection_id: str | None = None
    collection_title: str | None = None
    collection_kind: str | None = None
    collection_order: int | None = None
    episode_start_chapter: str | None = None


def _localized(value, language_index):
    if not isinstance(value, list) or len(value) <= language_index:
        return ""
    localized = value[language_index]
    return localized.strip() if isinstance(localized, str) else ""


def clean_story_text(value):
    value = rich_text_pattern.sub("", str(value))
    return " ".join(value.split())


def story_step_text(payload, language_index):
    """Return the visible text of a localized Unity dialogue step."""
    if len(payload) <= 15:
        return ""
    text = _localized(payload[15], language_index)
    if payload[0] == 5 and payload[3] == 12:
        # Positioned subtitles optionally store x,y# before the rich text.
        text = _position_prefix.sub("", text)
    return clean_story_text(text)


def _hidden_direction(payload, text):
    # The game can keep a character's name in an unsigned stage direction.
    kind, style = payload[0], payload[3]
    if payload[9] is not False:
        return False
    if payload[10] is True:
        return kind in (1, 2)
    if payload[10] is not False or style != 0:
        # Styled lines include sung lyrics and character reactions.
        return False
    # In ordinary dialogue an unsigned line can also be a quotation or
    # an interrupted utterance. Only reassign declarative prose there.
    return kind == 6 or (kind in (1, 2) and text.endswith((".", "。")))


def classify_speakable_english(text, chapter):
    if not latin_pattern.search(text):
        return False, "no_latin_text"
    try:
        if int(chapter) < 1000:
            return False, "test_asset"
    except ValueError:
        pass
    if cjk_pattern.search(text) and len(ascii_word_pattern.findall(text)) < 3:
        return False, "mixed_language_placeholder"
    return True, None


def _numeric_story_cue_value(value, *, source, sequence, cue_index, field):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise Reverse1999StoryError(
            f"Story asset {source} step {sequence} audio cue {cue_index} has an invalid {field}"
        )
    return float(value)


def _localized_story_cue_value(
    value,
    language_index,
    *,
    source,
    sequence,
    cue_index,
    field,
):
    if not isinstance(value, list) or len(value) <= language_index:
        raise Reverse1999StoryError(
            f"Story asset {source} step {sequence} audio cue {cue_index} has an invalid {field}"
        )
    return _numeric_story_cue_value(
        value[language_index],
        source=source,
        sequence=sequence,
        cue_index=cue_index,
        field=field,
    )


def _parse_story_audio_cues(step, *, source, sequence, language_index):
    if len(step) <= 5 or step[5] in (None, []):
        return ()
    raw_cues = step[5]
    if not isinstance(raw_cues, list):
        raise Reverse1999StoryError(f"Story asset {source} step {sequence} has invalid audio cues")
    cues = []
    for cue_index, raw_cue in enumerate(raw_cues, start=1):
        if not isinstance(raw_cue, list) or len(raw_cue) != 7:
            raise Reverse1999StoryError(
                f"Story asset {source} step {sequence} audio cue {cue_index} "
                "has an unsupported structure"
            )
        audio_id, code_1, localized_2, code_3, scalar_4, localized_5, code_6 = raw_cue
        integer_fields = {
            "audio ID": audio_id,
            "parameter code 1": code_1,
            "parameter code 3": code_3,
            "parameter code 6": code_6,
        }
        if any(
            not isinstance(value, int) or isinstance(value, bool)
            for value in integer_fields.values()
        ):
            invalid = next(
                name
                for name, value in integer_fields.items()
                if not isinstance(value, int) or isinstance(value, bool)
            )
            raise Reverse1999StoryError(
                f"Story asset {source} step {sequence} audio cue {cue_index} "
                f"has an invalid {invalid}"
            )
        cues.append(
            StoryAudioCue(
                cue_index=cue_index,
                source_audio_id=str(audio_id),
                parameter_code_1=code_1,
                localized_parameter_2=_localized_story_cue_value(
                    localized_2,
                    language_index,
                    source=source,
                    sequence=sequence,
                    cue_index=cue_index,
                    field="localized parameter 2",
                ),
                parameter_code_3=code_3,
                scalar_parameter_4=_numeric_story_cue_value(
                    scalar_4,
                    source=source,
                    sequence=sequence,
                    cue_index=cue_index,
                    field="scalar parameter 4",
                ),
                localized_parameter_5=_localized_story_cue_value(
                    localized_5,
                    language_index,
                    source=source,
                    sequence=sequence,
                    cue_index=cue_index,
                    field="localized parameter 5",
                ),
                parameter_code_6=code_6,
            )
        )
    return tuple(cues)


def parse_story_document(
    document, source, *, language_index=2, include_non_speakable=False, group_document=None
):
    if not isinstance(document, list) or len(document) < 3 or not isinstance(document[2], list):
        raise Reverse1999StoryError(f"Story asset {source} has an unsupported structure")
    chapter = source.removeprefix("json_story_step_")
    steps = document[2]
    successors = None
    if group_document is not None:
        by_id = {}
        for step in steps:
            if not isinstance(step, list) or len(step) < 3 or not isinstance(step[2], list):
                raise Reverse1999StoryError(f"Story asset {source} has a malformed raw step")
            step_id = step[0]
            if (
                not isinstance(step_id, int)
                or isinstance(step_id, bool)
                or step_id < 0
                or step_id in by_id
            ):
                raise Reverse1999StoryError(
                    f"Story asset {source} has an invalid step ID {step_id!r}"
                )
            by_id[step_id] = step
        try:
            graph = parse_story_graph(group_document, by_id, source=f"json_story_group_{chapter}")
        except StoryGraphError as error:
            raise Reverse1999StoryError(str(error)) from error
        steps = [by_id[step_id] for step_id in ordered_step_ids(graph) if step_id in by_id]
        # Missing raw nodes stay boundaries; their outgoing edges cannot supply context.
        successors = {step_id: targets for step_id, targets in graph.items() if step_id in by_id}
    lines = []
    for position, step in enumerate(steps):
        if not isinstance(step, list) or len(step) < 3 or not isinstance(step[2], list):
            continue
        payload = step[2]
        if not payload or payload[0] in (0, 10):
            # None hides editor text; BgEffStack is skipped by the game controller.
            continue
        text = story_step_text(payload, language_index)
        if not text:
            continue
        speakable, filter_reason = classify_speakable_english(text, chapter)
        if not speakable and not include_non_speakable:
            continue
        try:
            sequence = int(step[0])
        except (TypeError, ValueError):
            sequence = position
        portrait = payload[13].strip() if isinstance(payload[13], str) else ""
        source_voice_id = payload[14].strip() if isinstance(payload[14], str) else ""
        speaker = _localized(payload[11], language_index) or "Narrator"
        if not portrait and source_voice_id in ("", "0") and _hidden_direction(payload, text):
            speaker = "Narrator"
        display_seconds = None
        if isinstance(payload[1], list) and len(payload[1]) > language_index:
            value = payload[1][language_index]
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                display_seconds = float(value)
        line_id = f"reverse1999:{chapter}:{sequence}"
        line_text_sha256 = text_sha256(text)
        story_audio_cues = _parse_story_audio_cues(
            step,
            source=source,
            sequence=sequence,
            language_index=language_index,
        )
        lines.append(
            StoryLine(
                record_type="line",
                line_id=line_id,
                chapter=chapter,
                sequence=sequence,
                speaker=speaker,
                text=text,
                source=source,
                portrait=portrait or None,
                source_voice_id=source_voice_id or None,
                source_voice_spec=source_voice_id or None,
                display_seconds=display_seconds,
                kind="narration" if speaker == "Narrator" else "dialogue",
                voice_character=voice_character_for_speaker(speaker),
                text_sha256=line_text_sha256,
                story_audio_cues=story_audio_cues,
                speakable=speakable,
                filter_reason=filter_reason,
                story_order=position + 1 if successors is not None else None,
            )
        )
    return add_story_context(lines, successors=successors) if successors is not None else lines


def _language_text(language, key, fallback=""):
    value = language.get(key) if isinstance(key, str) else None
    if not isinstance(value, str) or not value.strip():
        value = fallback
    return clean_story_text(value) if isinstance(value, str) and value.strip() else ""


def annotate_anecdote_lines(lines, language, tables):
    """Classify story-step assets owned by the first-generation anecdote system."""
    anecdotes = {}
    for story_position, row in enumerate(tables.get("json_hero_story", []), start=1):
        if not isinstance(row, list) or len(row) <= 9:
            continue
        try:
            anecdote_chapter = int(row[1])
        except (TypeError, ValueError):
            continue
        if anecdote_chapter <= 0:
            continue
        anecdotes[anecdote_chapter] = {
            "story_title": _language_text(language, row[8], row[9]),
            "story_order": story_position,
        }

    by_source = {}
    episode_positions = defaultdict(int)
    for row in tables.get("json_episode", []):
        if not isinstance(row, list) or len(row) <= 7:
            continue
        try:
            anecdote_chapter = int(row[1])
            story_step = int(row[7])
        except (TypeError, ValueError):
            continue
        anecdote = anecdotes.get(anecdote_chapter)
        if anecdote is None or story_step <= 0:
            continue
        episode_positions[anecdote_chapter] += 1
        by_source[f"json_story_step_{story_step}"] = {
            **anecdote,
            "story_group": str(anecdote_chapter),
            "episode_title": _language_text(
                language,
                row[3] if len(row) > 3 else "",
                row[4] if len(row) > 4 else "",
            ),
            "episode_order": episode_positions[anecdote_chapter],
        }

    annotated = []
    for line in lines:
        metadata = by_source.get(line.source)
        if metadata is None:
            annotated.append(line)
            continue
        annotated.append(
            replace(
                line,
                source_kind="anecdote",
                story_group=metadata["story_group"],
                story_title=metadata["story_title"] or None,
                episode_title=metadata["episode_title"] or None,
                story_order=(metadata["story_order"] * 1_000 + metadata["episode_order"]) * 10_000
                + (line.story_order if line.story_order is not None else line.sequence),
                collection_id=f"reverse1999:anecdote:{metadata['story_group']}",
                collection_title=metadata["story_title"] or f"Anecdote {metadata['story_group']}",
                collection_kind="anecdote",
                collection_order=metadata["story_order"],
            )
        )
    return annotated


def annotate_main_story_episode_lines(lines, language, tables):
    """Map internal Unity story assets onto player-visible main-story episodes."""
    by_source = {}
    chapter_positions = defaultdict(int)
    for row in tables.get("json_episode", []):
        if not isinstance(row, list) or len(row) <= 9:
            continue
        try:
            episode_id = int(row[0])
            story_asset = int(row[7])
        except (TypeError, ValueError):
            continue
        if not 100000 <= story_asset < 200000:
            continue
        story_group = story_asset // 100
        if not 1000 <= story_group <= 1019:
            continue
        chapter_number = story_group - 1000
        chapter_positions[chapter_number] += 1
        position = chapter_positions[chapter_number]
        title = (
            _language_text(
                language,
                row[3] if len(row) > 3 else "",
                row[4] if len(row) > 4 else "",
            )
            or f"Episode {position}"
        )
        metadata = {
            "story_group": f"main:{chapter_number}",
            "story_title": "Prologue" if chapter_number == 0 else f"Chapter {chapter_number}",
            "episode_title": title,
            "episode_id": episode_id,
            "story_order": position,
        }
        by_source[f"json_story_step_{story_asset}"] = metadata
        try:
            continuation_asset = int(row[9])
        except (TypeError, ValueError):
            continuation_asset = 0
        if 100000 <= continuation_asset < 200000:
            by_source[f"json_story_step_{continuation_asset}"] = metadata

    annotated = []
    for line in lines:
        metadata = by_source.get(line.source)
        if metadata is None:
            annotated.append(line)
            continue
        annotated.append(
            replace(
                line,
                story_group=metadata["story_group"],
                story_title=metadata["story_title"],
                episode_title=metadata["episode_title"],
                story_order=metadata["story_order"] * 10_000
                + (line.story_order if line.story_order is not None else line.sequence),
                collection_id=f"reverse1999:main-story:{metadata['story_group'].removeprefix('main:')}",
                collection_title=metadata["story_title"],
                collection_kind="main_story",
                collection_order=int(metadata["story_group"].removeprefix("main:")),
            )
        )
    return annotated


def annotate_activity220_story_lines(lines, language, tables):
    """Attach character-event titles to activity 220 Unity story assets."""
    activity_titles = {}
    for row in tables.get("json_activity", []):
        if not isinstance(row, list) or len(row) <= 1:
            continue
        try:
            activity_id = int(row[0])
        except (TypeError, ValueError):
            continue
        title = _language_text(language, row[1])
        if title:
            activity_titles[activity_id] = title

    by_source = {}
    collection_positions = {}
    for row in tables.get("json_activity220_episode", []):
        if not isinstance(row, list) or len(row) <= 5:
            continue
        try:
            activity_id = int(row[0])
            episode_id = int(row[1])
            opening = int(row[5])
        except (TypeError, ValueError):
            continue
        try:
            continuation = int(row[7]) if len(row) > 7 else 0
        except (TypeError, ValueError):
            continuation = 0
        if activity_id <= 0 or episode_id <= 0 or max(opening, continuation) <= 0:
            continue
        collection_positions.setdefault(activity_id, len(collection_positions) + 1)
        episode_metadata = {
            "story_group": str(activity_id),
            "story_title": activity_titles.get(activity_id, ""),
            "episode_title": _language_text(language, row[4]),
            "collection_order": collection_positions[activity_id],
        }
        if opening > 0:
            by_source[f"json_story_step_{opening}"] = episode_metadata.copy()
        if continuation > 0 and continuation != opening:
            by_source[f"json_story_step_{continuation}"] = {
                **episode_metadata,
                "episode_start_chapter": str(opening) if opening > 0 else None,
            }

    last_positions = defaultdict(int)
    for line in lines:
        if line.source in by_source:
            position = line.story_order if line.story_order is not None else line.sequence
            last_positions[line.source] = max(last_positions[line.source], position)

    group_offsets = defaultdict(lambda: 1_000)
    for source, metadata in by_source.items():
        group = metadata["story_group"]
        metadata["story_offset"] = group_offsets[group]
        group_offsets[group] += max(1_000, last_positions[source] + 1)

    annotated = []
    for line in lines:
        metadata = by_source.get(line.source)
        if metadata is None:
            annotated.append(line)
            continue
        annotated.append(
            replace(
                line,
                source_kind="activity_story",
                story_group=metadata["story_group"],
                story_title=metadata["story_title"] or None,
                episode_title=metadata["episode_title"] or None,
                episode_start_chapter=metadata.get("episode_start_chapter"),
                story_order=metadata["story_offset"]
                + (line.story_order if line.story_order is not None else line.sequence),
                collection_id=f"reverse1999:character-story:activity220:{metadata['story_group']}",
                collection_title=(
                    metadata["story_title"] or f"Character story {metadata['story_group']}"
                ),
                collection_kind="character_story",
                collection_order=metadata["collection_order"],
            )
        )
    return annotated


def extract_hero_story_plot_lines(language, tables, *, include_non_speakable=False):
    """Extract spoken and narratable text from config-only interactive hero stories."""
    link_titles = {}
    for row in tables.get("json_hero_story_introduce", []):
        if isinstance(row, list) and len(row) >= 2:
            title = _language_text(language, row[1])
            if title:
                link_titles[str(row[0])] = title

    hero_stories = {}
    for position, row in enumerate(tables.get("json_hero_story", []), start=1):
        if not isinstance(row, list) or len(row) <= 9:
            continue
        try:
            story_id = int(row[0])
        except (TypeError, ValueError):
            continue
        hero_stories[story_id] = {
            "title": _language_text(language, row[8], row[9]),
            "character": _language_text(language, row[4]),
            "order": position,
        }

    plot_groups = {}
    for row in tables.get("json_hero_story_plot_group", []):
        if not isinstance(row, list) or len(row) <= 7:
            continue
        try:
            group_id = int(row[0])
            story_id = int(row[1])
        except (TypeError, ValueError):
            continue
        story = hero_stories.get(story_id, {})
        plot_groups[group_id] = {
            "story_id": story_id,
            "story_title": story.get("title") or _language_text(language, row[2], row[3]),
            "episode_title": _language_text(language, row[2], row[3]),
            "character": story.get("character") or _language_text(language, row[7]),
            "story_order": story.get("order", story_id),
        }

    allowed_types = {"dialog", "aside", "location"}
    lines = []
    group_positions = defaultdict(int)
    for row in tables.get("json_hero_story_plot", []):
        if not isinstance(row, list) or len(row) <= 5:
            continue
        plot_type = str(row[2]).strip()
        if plot_type not in allowed_types:
            continue
        try:
            plot_id = int(row[0])
            group_id = int(row[1])
        except (TypeError, ValueError):
            continue
        text = _language_text(language, row[5])
        if not text:
            continue
        text = hero_story_link_pattern.sub(lambda match: link_titles.get(match[1], match[0]), text)
        speakable, filter_reason = classify_speakable_english(text, str(group_id))
        if not speakable and not include_non_speakable:
            continue
        group = plot_groups.get(group_id, {})
        raw_speaker = _language_text(language, row[4]) if plot_type == "dialog" else ""
        if "{roleName}" in raw_speaker:
            raw_speaker = raw_speaker.replace("{roleName}", group.get("character", ""))
        speaker = raw_speaker or "Narrator"
        group_positions[group_id] += 1
        line_id = f"reverse1999:hero-story-plot:{plot_id}"
        line_text_sha256 = text_sha256(text)
        lines.append(
            StoryLine(
                record_type="line",
                line_id=line_id,
                chapter=str(group_id),
                sequence=plot_id,
                speaker=speaker,
                text=text,
                source="json_hero_story_plot",
                portrait=None,
                source_voice_id=None,
                source_voice_spec=None,
                display_seconds=None,
                kind="dialogue" if plot_type == "dialog" else "narration",
                voice_character=voice_character_for_speaker(speaker),
                text_sha256=line_text_sha256,
                speakable=speakable,
                filter_reason=filter_reason,
                audio_status="no_audio",
                audio_reason="config_story_has_no_voice_cue",
                source_kind="hero_story_plot",
                story_group=str(group_id),
                story_title=group.get("story_title") or None,
                episode_title=group.get("episode_title") or None,
                story_order=(group.get("story_order", group_id) * 10_000)
                + group_positions[group_id],
                collection_id=(
                    f"reverse1999:anecdote:hero-story:{group['story_id']}"
                    if "story_id" in group
                    else None
                ),
                collection_title=(
                    group.get("story_title") or f"Anecdote {group['story_id']}"
                    if "story_id" in group
                    else None
                ),
                collection_kind="anecdote" if "story_id" in group else None,
                collection_order=group.get("story_order") if "story_id" in group else None,
            )
        )
    return add_story_context(lines)


def enrich_story_sources(lines, language, tables, *, include_non_speakable=False):
    from r1999extractor.structured_story import extract_structured_story_lines

    annotated = annotate_main_story_episode_lines(lines, language, tables)
    annotated = annotate_anecdote_lines(annotated, language, tables)
    annotated = annotate_activity220_story_lines(annotated, language, tables)
    hero_lines = extract_hero_story_plot_lines(
        language,
        tables,
        include_non_speakable=include_non_speakable,
    )
    structured_lines = extract_structured_story_lines(
        language,
        tables,
        include_non_speakable=include_non_speakable,
    )
    existing_ids = {line.line_id for line in annotated}
    structured_lines = [line for line in structured_lines if line.line_id not in existing_ids]
    return annotated + hero_lines + structured_lines


def find_game_resource_root(home=None, environment=None, *, logger=None):
    roots = game_resource_roots(home, environment, logger=logger, include_missing=True)
    for index, candidate in enumerate(roots):
        bundle = candidate / "bundles" / story_bundle_filename
        if (
            logger is not None
            and logger.isEnabledFor(logging.INFO)
            and index < _MAX_STORY_DISCOVERY_LOG_PATHS
        ):
            logger.info("Story bundle probe: %s (exists=%s)", bundle, bundle.is_file())
        if bundle.is_file():
            if logger is not None and logger.isEnabledFor(logging.INFO):
                logger.info("Selected story resource root: %s (story bundle found)", candidate)
            return candidate.resolve()
    if logger is not None and logger.isEnabledFor(logging.INFO):
        if len(roots) > _MAX_STORY_DISCOVERY_LOG_PATHS:
            logger.info(
                "Story bundle probes: %d additional candidate roots omitted",
                len(roots) - _MAX_STORY_DISCOVERY_LOG_PATHS,
            )
        logger.info("No installed story resource root: checked %d roots", len(roots))
    return None


def find_story_bundle(resource_root=None, *, logger=None):
    root = (
        find_game_resource_root(logger=logger)
        if resource_root is None
        else Path(resource_root).expanduser().resolve()
    )
    if root is None:
        return None
    candidate = root / "bundles" / story_bundle_filename
    exists = candidate.is_file()
    if logger is not None and logger.isEnabledFor(logging.INFO):
        logger.info("Story bundle selection probe: %s (exists=%s)", candidate, exists)
    if exists:
        if logger is not None and logger.isEnabledFor(logging.INFO):
            logger.info("Selected story bundle: %s", candidate)
        return candidate
    if logger is not None and logger.isEnabledFor(logging.INFO):
        logger.info("No usable story bundle at selected root: %s", root)
    return None


def _load_unity_environment(path):
    try:
        import UnityPy
    except ImportError as error:
        raise Reverse1999StoryError(
            "UnityPy is required for story extraction; install the project dependencies"
        ) from error
    data = Path(path).read_bytes()
    header = data.find(b"UnityFS")
    if header < 0:
        raise Reverse1999StoryError(f"UnityFS header not found in {path}")
    try:
        return UnityPy.load(data[header:])
    except Exception as error:
        raise Reverse1999StoryError(f"Unable to load story bundle {path}: {error}") from error


def extract_story_lines(bundle, *, language_index=2, include_non_speakable=False, progress=None):
    progress = progress or (lambda _current, _total, _source: None)
    environment = _load_unity_environment(bundle)
    assets = [obj for obj in environment.objects if obj.type.name == "TextAsset"]
    lines = []
    story_assets = []
    group_assets = {}
    for obj in assets:
        asset = obj.read()
        if asset.m_Name.startswith("json_story_step_"):
            story_assets.append(asset)
        elif asset.m_Name.startswith("json_story_group_"):
            if asset.m_Name in group_assets:
                raise Reverse1999StoryError(f"Story bundle repeats asset {asset.m_Name!r}")
            group_assets[asset.m_Name] = asset
    story_assets.sort(key=lambda asset: asset.m_Name)
    progress(0, len(story_assets), "")
    for current, asset in enumerate(story_assets, start=1):
        try:
            document = json.loads(asset.m_Script.lstrip("\ufeff"))
            group_name = asset.m_Name.replace("json_story_step_", "json_story_group_", 1)
            if group_name not in group_assets:
                raise Reverse1999StoryError(f"Story bundle is missing graph asset {group_name!r}")
            group_document = json.loads(group_assets[group_name].m_Script.lstrip("\ufeff"))
        except (TypeError, json.JSONDecodeError) as error:
            raise Reverse1999StoryError(f"Invalid JSON in {asset.m_Name}: {error}") from error
        lines.extend(
            parse_story_document(
                document,
                asset.m_Name,
                language_index=language_index,
                include_non_speakable=include_non_speakable,
                group_document=group_document,
            )
        )
        progress(current, len(story_assets), asset.m_Name)
    return lines


def add_story_context(lines, *, successors=None):
    if successors is not None:
        predecessors = defaultdict(list)
        for step_id, targets in successors.items():
            for target in targets:
                predecessors[target].append(step_id)
        by_id = {line.sequence: line for line in lines if line.speakable}

        def neighbor(step_id, edges, reverse_edges):
            visited = {step_id}
            while len(edges.get(step_id, ())) == 1:
                target = edges[step_id][0]
                if (
                    target in visited
                    or target not in successors
                    or len(reverse_edges.get(target, ())) != 1
                ):
                    return None
                if target in by_id:
                    return by_id[target].text
                visited.add(target)
                step_id = target
            return None

        return [
            replace(
                line,
                previous_text=neighbor(line.sequence, predecessors, successors),
                next_text=neighbor(line.sequence, successors, predecessors),
            )
            if line.speakable
            else line
            for line in lines
        ]
    by_chapter = defaultdict(list)
    for line in lines:
        if line.speakable:
            by_chapter[line.chapter].append(line)
    context = {}
    for chapter_lines in by_chapter.values():
        chapter_lines.sort(key=lambda line: (line.sequence, line.line_id))
        for index, line in enumerate(chapter_lines):
            context[line.line_id] = (
                chapter_lines[index - 1].text if index else None,
                chapter_lines[index + 1].text if index + 1 < len(chapter_lines) else None,
            )
    return [
        replace(
            line,
            previous_text=context.get(line.line_id, (None, None))[0],
            next_text=context.get(line.line_id, (None, None))[1],
        )
        for line in lines
    ]


def resolve_story_audio(lines, resolver, *, duration_probe=None, duration_chapters=()):
    duration_chapters = {str(chapter).strip() for chapter in duration_chapters}
    resolved = []
    for line in lines:
        resolution = resolver.resolve(line.source_voice_spec)
        story_audio_cues = []
        cue_resolutions = []
        for cue in line.story_audio_cues:
            cue_resolution = resolver.resolve(cue.source_audio_id)
            cue_resolutions.append(cue_resolution)
            story_audio_cues.append(
                replace(
                    cue,
                    source_audio_id=cue_resolution.audio_id or cue.source_audio_id,
                    audio_status=cue_resolution.status,
                    audio_reason=cue_resolution.reason,
                    source_event=cue_resolution.event,
                    source_bank=cue_resolution.bank,
                    source_media_ids=cue_resolution.media_ids,
                    available_media_ids=cue_resolution.available_media_ids,
                    audio_kind=classify_story_audio_cue(
                        {
                            "source_bank": cue_resolution.bank,
                            "source_event": cue_resolution.event,
                        }
                    ),
                )
            )
        primary = {
            "collection_kind": line.collection_kind,
            "source_audio_status": source_audio_status_by_extractor_status.get(resolution.status),
            "story_audio_cues": [
                {
                    **{field.name: getattr(cue, field.name) for field in fields(cue)},
                    "source_audio_status": source_audio_status_by_extractor_status.get(
                        cue.audio_status
                    ),
                }
                for cue in story_audio_cues
            ],
        }
        effective = effective_source_audio(primary)
        source_audio_cue_index = None
        if effective is not None and effective is not primary:
            resolution = cue_resolutions[primary["story_audio_cues"].index(effective)]
            source_audio_cue_index = effective["cue_index"]
        primary.update(
            source_audio_status=source_audio_status_by_extractor_status.get(resolution.status),
            source_audio_id=resolution.audio_id,
            source_bank=resolution.bank,
            source_event=resolution.event,
            source_media_ids=resolution.media_ids,
            available_media_ids=resolution.available_media_ids,
            source_audio_cue_index=source_audio_cue_index,
        )
        timing, wait = (
            probe_source_audio_timing(primary, duration_probe)
            if duration_probe is not None
            and (not duration_chapters or line.chapter in duration_chapters)
            else (None, None)
        )
        completeness, completeness_reason = (
            classify_source_audio_completeness(line.text, timing)
            if timing is not None
            else ("unknown", None)
        )
        if has_full_main_story_source_audio(
            {
                "collection_kind": line.collection_kind,
                "source_audio_status": source_audio_status_by_extractor_status.get(
                    resolution.status
                ),
            }
        ):
            completeness, completeness_reason = "full", MAIN_STORY_SOURCE_AUDIO_REASON
        resolved.append(
            replace(
                line,
                audio_status=resolution.status,
                audio_reason=resolution.reason,
                source_voice_id=resolution.audio_id,
                source_event=resolution.event,
                source_bank=resolution.bank,
                source_media_ids=resolution.media_ids,
                available_media_ids=resolution.available_media_ids,
                source_audio_duration_seconds=(
                    timing.duration_seconds if timing is not None else None
                ),
                source_audio_duration_media_id=(timing.media_id if timing is not None else None),
                source_audio_duration_media_sha256=(
                    timing.media_sha256 if timing is not None else None
                ),
                source_audio_duration_sample_rate=(
                    timing.sample_rate if timing is not None else None
                ),
                source_audio_duration_sample_count=(
                    timing.sample_count if timing is not None else None
                ),
                source_audio_duration_decoder=(
                    timing.decoder_version if timing is not None else None
                ),
                source_audio_cue_index=source_audio_cue_index,
                source_audio_wait_seconds=wait,
                source_audio_completeness=completeness,
                source_audio_completeness_reason=completeness_reason,
                story_audio_cues=tuple(story_audio_cues),
            )
        )
    return resolved


def build_story_audio_resolver(
    *,
    config_directory=None,
    bank_index_path=default_bank_index,
    game_audio_directory=None,
    progress=None,
):
    config_directory = config_directory or find_game_config_directory()
    if config_directory is None:
        raise Reverse1999StoryError(
            "Unable to find installed game configs; pass --config-directory"
        )
    _language, tables = load_config_directory(config_directory)
    try:
        registry = build_audio_registry(tables)
    except StoryAudioResolutionError as error:
        raise Reverse1999StoryError(str(error)) from error
    bank_index_path = Path(bank_index_path).expanduser().resolve()
    bank_index = None
    try:
        bank_index = json.loads(bank_index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    audio_root = game_audio_directory or find_game_audio_directory()
    if bank_index is not None:
        reasons = bank_index_staleness_reasons(bank_index, audio_root)
        if not reasons:
            try:
                return StoryAudioResolver(registry, bank_index)
            except StoryAudioResolutionError:
                pass
        if (
            audio_root is None
            and isinstance(bank_index, dict)
            and isinstance(bank_index.get("game_audio_directory"), str)
        ):
            audio_root = Path(bank_index["game_audio_directory"])
    if audio_root is None:
        raise Reverse1999StoryError(
            "Unable to find installed English audio; pass --game-audio-directory"
        )
    try:
        bank_index, _output = build_bank_index(
            audio_root,
            output=bank_index_path,
            progress=progress,
        )
        return StoryAudioResolver(registry, bank_index)
    except (Reverse1999IndexError, StoryAudioResolutionError) as error:
        raise Reverse1999StoryError(str(error)) from error


def write_story_index(lines, output=default_output, *, bundle=None):
    output = Path(output).expanduser().resolve()
    collections = build_story_collections(lines)
    metadata = {
        "game": "Reverse: 1999",
        "language": "en",
        "story_text_policy": STORY_TEXT_POLICY,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_bundle": str(Path(bundle).resolve()) if bundle else None,
        "line_count": len(lines),
        "speakable_count": sum(line.speakable for line in lines),
        "audio_status_counts": dict(sorted(Counter(line.audio_status for line in lines).items())),
        "story_audio_cue_count": sum(len(line.story_audio_cues) for line in lines),
        "story_audio_cue_status_counts": dict(
            sorted(
                Counter(cue.audio_status for line in lines for cue in line.story_audio_cues).items()
            )
        ),
        "source_kind_counts": dict(sorted(Counter(line.source_kind for line in lines).items())),
        "story_group_counts": dict(
            sorted(Counter(line.story_group for line in lines if line.story_group).items())
        ),
    }
    if any(line.source_audio_duration_seconds is not None for line in lines):
        metadata["source_audio_completion"] = "verified-media-duration-seconds"
    if collections:
        metadata["collections"] = collections
    records = []
    for line in lines:
        # Story fields are immutable; cues are converted separately below.
        record = {field.name: getattr(line, field.name) for field in fields(line)}
        for key in ("source_audio_cue_index", "source_audio_wait_seconds", "episode_start_chapter"):
            if record[key] is None:
                record.pop(key)
        record["source_audio_status"] = source_audio_status_by_extractor_status.get(
            line.audio_status,
            "unknown",
        )
        record["source_audio_id"] = line.source_voice_id
        record["story_audio_cues"] = []
        for cue in line.story_audio_cues:
            cue_record = {field.name: getattr(cue, field.name) for field in fields(cue)}
            cue_record["source_audio_status"] = source_audio_status_by_extractor_status.get(
                cue.audio_status,
                "unknown",
            )
            record["story_audio_cues"].append(cue_record)
        records.append(record)
    apply_main_story_source_audio_policy(metadata, records)
    return write_story_index_document(output, metadata, records)


def build_story_collections(lines):
    """Return the game-derived collection catalog referenced by story lines."""
    by_id = {}
    for line in lines:
        if not line.collection_id:
            continue
        collection = {
            "collection_id": line.collection_id,
            "title": line.collection_title,
            "kind": line.collection_kind,
            "order": line.collection_order,
        }
        if (
            not isinstance(collection["title"], str)
            or not collection["title"].strip()
            or collection["kind"] not in collection_kind_order
            or not isinstance(collection["order"], int)
        ):
            raise Reverse1999StoryError(
                f"Incomplete collection metadata for {line.collection_id!r}"
            )
        previous = by_id.setdefault(line.collection_id, collection)
        if previous != collection:
            raise Reverse1999StoryError(
                f"Conflicting collection metadata for {line.collection_id!r}"
            )
    return sorted(
        by_id.values(),
        key=lambda item: (
            collection_kind_order[item["kind"]],
            item["order"],
            item["title"].casefold(),
            item["collection_id"],
        ),
    )


def create_parser():
    parser = argparse.ArgumentParser(
        description="Extract local Reverse: 1999 story text into a generic VNTTS JSONL index."
    )
    parser.add_argument(
        "--resource-root", type=Path, help="Installed ResLib platform directory containing bundles/"
    )
    parser.add_argument(
        "--bundle", type=Path, help="Story Unity bundle; overrides automatic discovery"
    )
    parser.add_argument("--output", type=Path, default=default_output)
    parser.add_argument("--config-directory", type=Path)
    parser.add_argument("--game-audio-directory", type=Path)
    parser.add_argument("--bank-index", type=Path, default=default_bank_index)
    parser.add_argument(
        "--include-non-speakable",
        action="store_true",
        help="Include localized test, placeholder, and non-English records.",
    )
    parser.add_argument(
        "--skip-audio-resolution",
        action="store_true",
        help="Write unchecked lines without scanning config and local Wwise media.",
    )
    parser.add_argument(
        "--skip-config-sources",
        action="store_true",
        help="Exclude config-only hero stories and anecdote classification.",
    )
    parser.add_argument(
        "--measure-source-audio-durations",
        action="store_true",
        help=(
            "Measure exact single-media source voices with vgmstream and bind "
            "their checksums to the story index."
        ),
    )
    parser.add_argument(
        "--source-audio-duration-chapter",
        action="append",
        default=[],
        help="Only measure source voices in this chapter; repeat to select several chapters.",
    )
    parser.add_argument("--decoder", default="vgmstream-cli")
    return parser


def main(arguments=None):
    options = create_parser().parse_args(arguments)
    bundle = options.bundle or find_story_bundle(options.resource_root)
    if bundle is None:
        print(
            "Unable to find the installed Reverse: 1999 story bundle; pass --resource-root or --bundle",
            file=sys.stderr,
        )
        return 1
    try:
        lines = extract_story_lines(
            bundle,
            include_non_speakable=options.include_non_speakable,
            progress=lambda current, total, source: (
                print(f"Parsed {current}/{total}: {source}")
                if current == total or current % 250 == 0
                else None
            ),
        )
        if not options.skip_config_sources:
            config_directory = options.config_directory or find_game_config_directory()
            if config_directory is None:
                raise Reverse1999StoryError(
                    "Unable to find installed game configs; pass --config-directory "
                    "or --skip-config-sources"
                )
            language, tables = load_config_directory(config_directory)
            lines = enrich_story_sources(
                lines,
                language,
                tables,
                include_non_speakable=options.include_non_speakable,
            )
        if not options.skip_audio_resolution:
            resolver = build_story_audio_resolver(
                config_directory=options.config_directory,
                bank_index_path=options.bank_index,
                game_audio_directory=options.game_audio_directory,
                progress=lambda current, total, bank, reused: (
                    print(f"{'Reused' if reused else 'Indexed'} {current}/{total}: {bank.name}")
                    if current == total or current % 250 == 0
                    else None
                ),
            )
            duration_probe = (
                SourceAudioDurationProbe(resolver, decoder=options.decoder)
                if options.measure_source_audio_durations
                else None
            )
            lines = resolve_story_audio(
                lines,
                resolver,
                duration_probe=duration_probe,
                duration_chapters=options.source_audio_duration_chapter,
            )
        output = write_story_index(lines, options.output, bundle=bundle)
    except (
        OSError,
        Reverse1999ConfigError,
        Reverse1999IndexError,
        Reverse1999StoryError,
        StoryAudioResolutionError,
    ) as error:
        print(error, file=sys.stderr)
        return 1
    dialogue = sum(line.kind == "dialogue" for line in lines)
    statuses = Counter(line.audio_status for line in lines)
    print(
        f"Wrote {len(lines)} lines ({dialogue} dialogue, "
        f"{len(lines) - dialogue} narration; "
        f"{', '.join(f'{key}={value}' for key, value in sorted(statuses.items()))}) "
        f"to {output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
