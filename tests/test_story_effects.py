import json
import struct
import unittest
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from r1999extractor.source_audio_duration import SourceAudioDurationProbe
from r1999extractor.story_audio import wwise_event_id
from r1999extractor.story_effects import StoryEffect, effect_bank_stamp, story_effect
from r1999extractor.wwise import AudioConversionError
from tests.test_playable_voice import hirc_object, synthetic_bank


class StoryEffectTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.english = self.directory / "en"
        self.english.mkdir()
        self.bank = self.directory / "story_chapter_21.bnk"
        self.cue = {
            "source_audio_id": "1020",
            "source_bank": self.bank.stem,
            "source_event": "play_story_chapter_21_alarm_beep",
            "localized_parameter_2": 1.25,
        }
        self.event_id = wwise_event_id(self.cue["source_event"])
        self.media_id = 2040
        self.payload = b"synthetic WEM payload"
        self.bank.write_bytes(synthetic_bank(self.media_id, self.payload, self.event_id))

    def test_measures_current_media_and_adds_cue_offset(self):
        def decode(command, **kwargs):
            self.assertEqual(Path(command[-1]).read_bytes(), self.payload)
            return CompletedProcess(
                command,
                0,
                json.dumps({"numberOfSamples": 48_000, "sampleRate": 24_000, "version": "test"}),
            )

        initial_stamp = effect_bank_stamp(self.english)
        hash(initial_stamp)
        json.dumps(initial_stamp)
        with (
            patch("r1999extractor.source_audio_duration.resolve_decoder", return_value="decoder"),
            patch(
                "r1999extractor.story_effects.SourceAudioDurationProbe",
                side_effect=partial(SourceAudioDurationProbe, runner=decode),
            ) as probe,
        ):
            self.assertEqual(story_effect(self.cue, self.english), StoryEffect("1020", 3.25))
            later_cue = dict(self.cue, localized_parameter_2=2.0)
            self.assertEqual(story_effect(later_cue, self.english), StoryEffect("1020", 4.0))
            probe.assert_called_once()

            self.payload += b" updated"
            self.bank.write_bytes(synthetic_bank(self.media_id, self.payload, self.event_id))
            self.assertNotEqual(effect_bank_stamp(self.english), initial_stamp)
            self.assertEqual(story_effect(self.cue, self.english), StoryEffect("1020", 3.25))
            self.assertEqual(probe.call_count, 2)

            self.bank.unlink()
            self.assertNotEqual(effect_bank_stamp(self.english), initial_stamp)
            self.assertIsNone(story_effect(self.cue, self.english))

    def test_rejects_missing_ambiguous_and_external_routes(self):
        payload = synthetic_bank(self.media_id, self.payload, self.event_id)
        hirc = payload.index(b"HIRC")
        duplicate = hirc_object(0x04, self.event_id, b"\x01" + struct.pack("<I", 303))
        ambiguous = (
            payload[: hirc + 4]
            + struct.pack("<II", (len(payload) - hirc - 8) + len(duplicate), 4)
            + payload[hirc + 12 :]
            + duplicate
        )
        banks = (
            b"invalid bank",
            synthetic_bank(self.media_id, self.payload, self.event_id + 1),
            synthetic_bank(self.media_id, self.payload, self.event_id, stream_type=1),
            ambiguous,
        )
        with patch("r1999extractor.story_effects.SourceAudioDurationProbe") as probe:
            for bank in banks:
                with self.subTest(bank=bank):
                    self.bank.write_bytes(bank)
                    self.assertIsNone(story_effect(self.cue, self.english))
            probe.assert_not_called()

    def test_rejects_escaping_paths_and_bank_symlinks(self):
        escaped = dict(self.cue, source_bank=f"../{self.bank.name}")
        with patch("r1999extractor.story_effects.SourceAudioDurationProbe") as probe:
            self.assertIsNone(story_effect(escaped, self.english))
            other = self.directory / "other.bnk"
            self.bank.rename(other)
            self.bank.symlink_to(other)
            self.assertIsNone(story_effect(self.cue, self.english))
            probe.assert_not_called()

    def test_missing_decoder_returns_none(self):
        with patch(
            "r1999extractor.source_audio_duration.resolve_decoder",
            side_effect=AudioConversionError("decoder missing"),
        ):
            self.assertIsNone(story_effect(self.cue, self.english))
