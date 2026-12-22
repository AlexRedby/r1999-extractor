"""Match sound-only narration to a game's own, explicitly named sound cue."""

import re
from collections.abc import Mapping

from .source_audio_policy import classify_story_audio_cue

# Match complete caption words and underscore-delimited event terms. A sound
# family can recur in other banks and chapters with different Wwise IDs.
_FAMILIES = tuple(
    (re.compile(word), re.compile(rf"(?:^|_)(?:{event})(?:_|$)"))
    for word, event in (
        (
            r"bz{2,}t?|bu+z{2,}",
            r"radio_(?:static|interference|electromagnetic_wave)|static_noise|buzz(?:ing)?",
        ),
        (r"be{2,}p|bleep", r"beep(?:s|ing)?|communicator_(?:connect|disconnect)|line_busy"),
        (r"knock", r"knock(?:door|ing|s)?"),
        (r"ring", r"phone_?ring(?:ing)?|ring(?:ing)?tones?|ringing"),
        (r"ding|dong", r"ding|doorbell|door_bell"),
        (r"click", r"click(?:s|ing)?|press_switch"),
        (r"drip", r"drip(?:s|ping)?"),
        (r"clap", r"clap(?:s|ping)?|applause"),
    )
)
_SEPARATORS = re.compile(r"""[\s.,!?…"'“”‘’*—–-]+""")
_BACKGROUND = re.compile(r"(?:^|_)(?:amb|ambience|music|bgm|loop|lp)(?:_|$)")


def _is_story_effect_candidate(record: Mapping) -> bool:
    """Only unvoiced narrator captions can defer to an effect."""
    return (
        record.get("speaker") == "Narrator"
        and record.get("kind") == "narration"
        and record.get("speakable") is True
        and record.get("source_audio_status") == "absent"
        and not record.get("source_voice_id")
        and not record.get("source_voice_spec")
        and bool(record.get("story_audio_cues"))
    )


def matched_story_cue(record: Mapping) -> Mapping | None:
    if not _is_story_effect_candidate(record):
        return None
    text = record.get("text")
    cues = record["story_audio_cues"]
    if not isinstance(text, str) or not isinstance(cues, (list, tuple)):
        return None
    tokens = [t for t in _SEPARATORS.split(text.casefold()) if t]
    if not tokens:
        return None
    event_pattern = next(
        (event for word, event in _FAMILIES if all(word.fullmatch(t) for t in tokens)), None
    )
    if event_pattern is None:
        return None

    selected = None
    last_start = -1
    for cue in cues:
        if not isinstance(cue, Mapping):
            return None
        if (
            cue.get("audio_kind") == "voice_candidate"
            or classify_story_audio_cue(cue) == "voice_candidate"
        ):
            return None
        name = cue.get("source_event")
        if not isinstance(name, str):
            continue
        name = name.casefold()
        if (
            not name.startswith("play_")
            or _BACKGROUND.search(name)
            or not event_pattern.search(name)
        ):
            continue
        if not isinstance(cue.get("source_bank"), str) or not cue.get("source_audio_id"):
            return None
        start = cue.get("localized_parameter_2")
        if type(start) not in (int, float) or not 0 <= start <= 600:
            return None
        if selected is not None:
            # Repeated plays of the same sound finish after the last start.
            if any(
                cue.get(k) != selected.get(k)
                for k in ("source_event", "source_bank", "source_audio_id")
            ):
                return None
            if start <= last_start:
                continue
        last_start = start
        selected = cue
    return selected
