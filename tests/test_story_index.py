import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from vntts_artifacts.hashing import text_sha256
from vntts_artifacts.story_index import load_story_index

from r1999extractor import STORY_TEXT_POLICY
from r1999extractor.reverse1999_index import index_version
from r1999extractor.source_audio_duration import SourceAudioTiming
from r1999extractor.source_audio_policy import (
    MAIN_STORY_SOURCE_AUDIO_REASON,
    SOURCE_AUDIO_COMPLETENESS_POLICY,
)
from r1999extractor.story_audio import AudioResolution
from r1999extractor.story_index import (
    Reverse1999StoryError,
    add_story_context,
    annotate_activity220_story_lines,
    annotate_anecdote_lines,
    annotate_main_story_episode_lines,
    build_story_audio_resolver,
    build_story_collections,
    classify_speakable_english,
    extract_hero_story_plot_lines,
    extract_story_lines,
    parse_story_document,
    resolve_story_audio,
    write_story_index,
)


def payload(speaker, text, *, voice="", portrait=""):
    values = [None] * 18
    values[1] = [1.0, 1.0, 2.5]
    values[11] = ["", "", speaker]
    values[13] = portrait
    values[14] = voice
    values[15] = ["", "", text]
    return values


def story_audio_cue(
    audio_id,
    *,
    parameter_code_1=0,
    parameter_code_3=1,
    scalar=1.0,
    parameter_code_6=0,
):
    return [
        audio_id,
        parameter_code_1,
        [0.1, 0.2, 0.3],
        parameter_code_3,
        scalar,
        [1.1, 1.2, 1.3],
        parameter_code_6,
    ]


class StoryIndexTest(unittest.TestCase):
    def test_export_preserves_dataclass_fields_without_mutating_source_cues(self):
        line = parse_story_document(
            [
                "title",
                "",
                [[1, "step", payload("A", "Bang!"), None, None, [story_audio_cue(501787)]]],
            ],
            "json_story_step_1001",
        )[0]
        cue = replace(
            line.story_audio_cues[0],
            audio_status="configured_unavailable",
            source_media_ids=(42, 43),
            available_media_ids=(43,),
        )
        line = replace(line, story_audio_cues=(cue,), source_media_ids=(7, 8))
        original = asdict(line)
        expected = asdict(line)
        expected.pop("source_audio_cue_index")
        expected.pop("source_audio_wait_seconds")
        expected.pop("episode_start_chapter")
        expected["source_audio_status"] = "unknown"
        expected["source_audio_id"] = line.source_voice_id
        expected["story_audio_cues"] = [{**asdict(cue), "source_audio_status": "unavailable"}]

        with TemporaryDirectory() as directory:
            output = write_story_index([line], Path(directory) / "story.jsonl")
            row = output.read_text(encoding="utf-8").splitlines()[1]

        self.assertEqual(row, json.dumps(expected, ensure_ascii=False, sort_keys=True))
        self.assertEqual(asdict(line), original)

    def test_asset_progress_starts_at_zero_and_does_not_count_failed_parse(self):
        assets = [
            SimpleNamespace(
                type=SimpleNamespace(name="TextAsset"),
                read=lambda name=name: SimpleNamespace(m_Name=name, m_Script="invalid JSON"),
            )
            for name in ("json_story_step_100101", "json_story_group_100101")
        ]
        events = []
        with patch(
            "r1999extractor.story_index._load_unity_environment",
            return_value=SimpleNamespace(objects=assets),
        ):
            with self.assertRaisesRegex(Reverse1999StoryError, "Invalid JSON"):
                extract_story_lines("story.dat", progress=lambda *event: events.append(event))
        self.assertEqual(events, [(0, 1, "")])

    def test_resolved_main_story_is_full_without_asr_or_timing_and_survives_short_duration(self):
        line = replace(
            parse_story_document(
                [
                    "title",
                    "",
                    [
                        [
                            1,
                            "step",
                            payload("A", "An English translation of foreign speech.", voice="700"),
                        ]
                    ],
                ],
                "json_story_step_100101",
            )[0],
            collection_kind="main_story",
        )

        class Resolver:
            @staticmethod
            def resolve(_audio_id):
                return AudioResolution(
                    "installed",
                    "resolved_local_media",
                    audio_id="700",
                    bank="voice.bnk",
                    media_ids=(70,),
                    available_media_ids=(70,),
                )

        class Probe:
            @staticmethod
            def probe(_resolution):
                return SourceAudioTiming(0.1, 70, "a" * 64, 24000, 2400, "r-test")

        for probe in (None, Probe()):
            with self.subTest(timed=probe is not None), TemporaryDirectory() as directory:
                resolved = resolve_story_audio([line], Resolver(), duration_probe=probe)[0]
                self.assertEqual(resolved.source_audio_completeness, "full")
                self.assertEqual(
                    resolved.source_audio_completeness_reason, MAIN_STORY_SOURCE_AUDIO_REASON
                )
                output = write_story_index([resolved], Path(directory) / "story.jsonl")
                rows = [json.loads(raw) for raw in output.read_text().splitlines()]
                self.assertEqual(
                    rows[0]["source_audio_completeness_policy"], SOURCE_AUDIO_COMPLETENESS_POLICY
                )
                self.assertEqual(rows[1]["source_audio_completeness"], "full")

    def test_rebuilds_bank_index_when_new_bank_is_installed(self):
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            old_bank = root / "old.bnk"
            old_bank.write_bytes(b"old")
            old_stat = old_bank.stat()
            index_path = root / "index.json"
            old_index = {
                "version": index_version,
                "game_audio_directory": str(root),
                "banks": [
                    {
                        "path": old_bank.name,
                        "filename": old_bank.name,
                        "size": old_stat.st_size,
                        "mtime_ns": old_stat.st_mtime_ns,
                    }
                ],
            }
            index_path.write_text(json.dumps(old_index), encoding="utf-8")
            new_bank = root / "new.bnk"
            new_bank.write_bytes(b"new")
            new_index = {
                "version": index_version,
                "game_audio_directory": str(root),
                "banks": [],
            }

            with (
                patch(
                    "r1999extractor.story_index.load_config_directory",
                    return_value=({}, {}),
                ),
                patch(
                    "r1999extractor.story_index.build_bank_index",
                    return_value=(new_index, index_path),
                ) as rebuild,
            ):
                build_story_audio_resolver(
                    config_directory=root,
                    bank_index_path=index_path,
                    game_audio_directory=root,
                )

        rebuild.assert_called_once_with(root, output=index_path.resolve(), progress=None)

    def test_parses_dialogue_and_narration_into_generic_lines(self):
        document = [
            "title",
            "",
            [
                [7, "step", payload("Brimley", "Hello.", voice="play_7", portrait="7.png")],
                [8, "step", payload("", "Rain falls.")],
            ],
        ]

        lines = parse_story_document(document, "json_story_step_24006")

        self.assertEqual(lines[0].line_id, "reverse1999:24006:7")
        self.assertEqual(lines[0].speaker, "Brimley")
        self.assertEqual(lines[0].source_voice_id, "play_7")
        self.assertEqual(lines[0].source_voice_spec, "play_7")
        self.assertEqual(lines[0].voice_character, "Brimley")
        self.assertEqual(lines[1].speaker, "Narrator")
        self.assertEqual(lines[1].kind, "narration")

    def test_hidden_name_on_narration_does_not_change_the_following_speaker(self):
        direction = payload("Narcissus", "The wind snatches her map.")
        direction[0], direction[9], direction[10] = 1, False, True
        reaction = payload("Narcissus", "My map!")
        reaction[0], reaction[9], reaction[10] = 1, True, False
        steps = [
            [19, "step", direction, None, None, [story_audio_cue(500526)]],
            [124, "step", reaction],
        ]
        wind, reply = parse_story_document(
            ["title", "", steps], "json_story_step_315705", group_document=[[[19, 124, ""]], []]
        )

        self.assertEqual(
            (wind.kind, wind.speaker, wind.voice_character), ("narration", "Narrator", "Narrator")
        )
        self.assertEqual(wind.story_audio_cues[0].source_audio_id, "500526")
        self.assertEqual(reply.previous_text, wind.text)
        self.assertEqual(
            (reply.kind, reply.speaker, reply.voice_character),
            ("dialogue", "Narcissus", "Narcissus"),
        )

    def test_timed_direction_drops_retained_name_but_keeps_effects_and_context(self):
        spoken = payload("Actor", "There she is!", voice="321")
        spoken[0], spoken[3], spoken[9], spoken[10] = 1, 0, True, False
        direction = payload("Actor", "The bird lands on his head.")
        direction[0], direction[3], direction[9], direction[10] = 6, 0, False, False
        steps = [
            [1, "step", spoken],
            [2, "step", direction, None, None, [story_audio_cue(501), story_audio_cue(502)]],
        ]
        first, second = parse_story_document(
            ["", "", steps], "json_story_step_24006", group_document=[[[1, 2, ""]], []]
        )
        self.assertEqual((first.speaker, first.voice_character), ("Actor", "Actor"))
        self.assertEqual(
            (second.kind, second.speaker, second.voice_character),
            ("narration", "Narrator", "Narrator"),
        )
        self.assertEqual(second.previous_text, first.text)
        self.assertEqual([cue.source_audio_id for cue in second.story_audio_cues], ["501", "502"])

    def test_hidden_names_in_prose_and_character_speech(self):
        for kind, style, text, portrait, voice, expected in (
            (1, 0, "His eyes move to the door.", "", "", "Narrator"),
            (2, 0, "She stops.", "", "0", "Narrator"),
            (1, 0, '"One last time."', "", "", "Actor"),
            (1, 0, "Wait—", "", "", "Actor"),
            (6, 8, "I sing to the stars.", "", "", "Actor"),
            (6, 1, "Pap.", "", "0", "Actor"),
            (6, 0, "Here I am.", "", "123", "Actor"),
            (6, 0, "Here I am.", "1.png", "", "Actor"),
            (5, 0, "Here I am.", "", "", "Actor"),
        ):
            with self.subTest(kind=kind, style=style, text=text, portrait=portrait, voice=voice):
                row = payload("Actor", text, portrait=portrait, voice=voice)
                row[0], row[3], row[9], row[10] = kind, style, False, False
                (line,) = parse_story_document(
                    ["", "", [[1, "step", row]]], "json_story_step_24006"
                )
                self.assertEqual((line.speaker, line.voice_character), (expected, expected))

    def test_hidden_name_requires_unambiguous_narration_metadata(self):
        for kind, show_name, show_secondary, portrait, voice, expected in (
            (2, False, True, "", "0", "Narrator"),
            (1, True, True, "", "", "Speaker"),
            (1, None, True, "", "", "Speaker"),
            (1, False, False, "", "", "Speaker"),
            (1, False, True, "1.png", "", "Speaker"),
            (1, False, True, "", "123", "Speaker"),
            (6, False, True, "", "", "Speaker"),
        ):
            row = payload("Speaker", "A line.", portrait=portrait, voice=voice)
            row[0], row[9], row[10] = kind, show_name, show_secondary
            with self.subTest(payload=row):
                (line,) = parse_story_document(
                    ["", "", [[1, "step", row]]], "json_story_step_24006"
                )
                self.assertEqual(line.speaker, expected)

    def test_preserves_ordered_story_audio_cues_separately_from_voice(self):
        document = [
            "title",
            "",
            [
                [
                    7,
                    "step",
                    payload("Brimley", "Bang!", voice="play_voice"),
                    None,
                    None,
                    [
                        story_audio_cue(501787, parameter_code_3=1),
                        story_audio_cue(501787, parameter_code_3=2),
                    ],
                ]
            ],
        ]
        document[2][0][2][11][1] = "Brimley"
        document[2][0][2][15][1] = "Bang!"

        line = parse_story_document(document, "json_story_step_24006")[0]

        self.assertEqual(line.source_voice_spec, "play_voice")
        self.assertEqual([cue.cue_index for cue in line.story_audio_cues], [1, 2])
        self.assertEqual(
            [cue.source_audio_id for cue in line.story_audio_cues],
            ["501787", "501787"],
        )
        self.assertEqual(
            [cue.parameter_code_3 for cue in line.story_audio_cues],
            [1, 2],
        )
        self.assertEqual(line.story_audio_cues[0].localized_parameter_2, 0.3)
        self.assertEqual(line.story_audio_cues[0].localized_parameter_5, 1.3)

        other_language = parse_story_document(
            document,
            "json_story_step_24006",
            language_index=1,
        )[0]
        self.assertEqual(
            [cue.source_audio_id for cue in other_language.story_audio_cues],
            ["501787", "501787"],
        )
        self.assertEqual(other_language.story_audio_cues[0].localized_parameter_2, 0.2)

    def test_rejects_malformed_nonempty_story_audio_cue(self):
        document = [
            "title",
            "",
            [[7, "step", payload("Brimley", "Bang!"), None, None, [[501787, 0]]]],
        ]

        with self.assertRaisesRegex(
            Reverse1999StoryError,
            "audio cue 1 has an unsupported structure",
        ):
            parse_story_document(document, "json_story_step_24006")

    def test_resolves_voice_and_story_audio_cues_independently(self):
        document = [
            "title",
            "",
            [
                [
                    7,
                    "step",
                    payload("Brimley", "Bang!", voice="700"),
                    None,
                    None,
                    [story_audio_cue(501787)],
                ]
            ],
        ]
        line = parse_story_document(document, "json_story_step_24006")[0]

        class Resolver:
            @staticmethod
            def resolve(audio_id):
                if audio_id == "700":
                    return AudioResolution(
                        "installed",
                        "resolved_local_media",
                        audio_id="700",
                        event="play_voice",
                        bank="voice.bnk",
                        media_ids=(70,),
                        available_media_ids=(70,),
                    )
                if audio_id == "501787":
                    return AudioResolution(
                        "configured_unavailable",
                        "bank_not_installed",
                        audio_id="501787",
                        event="play_door",
                        bank="story_sfx.bnk",
                    )
                raise AssertionError(audio_id)

        resolved = resolve_story_audio([line], Resolver())[0]

        self.assertEqual(resolved.audio_status, "installed")
        self.assertEqual(resolved.source_event, "play_voice")
        self.assertEqual(resolved.story_audio_cues[0].audio_status, "configured_unavailable")
        self.assertEqual(resolved.story_audio_cues[0].source_event, "play_door")
        self.assertEqual(resolved.story_audio_cues[0].source_bank, "story_sfx.bnk")
        self.assertEqual(resolved.story_audio_cues[0].audio_kind, "other_audio")

    def test_promotes_main_story_plotvoc_and_keeps_other_cue_resources_separate(self):
        cases = (
            (
                "plotvoc_npc512101chapter6_part05.bnk",
                "play_plotvoc_chap6_npc512101_11129",
                "voice_candidate",
            ),
            (
                "activityvoc_hero3072.bnk",
                "play_activityvoc_hero3072_846",
                "voice_candidate",  # A breath is still only a voice candidate.
            ),
            ("plotvoc_npc516701chapter7_sfx.bnk", "play_plotvoc_sound_1", "other_audio"),
            ("plotvoc_npc1.bnk", "play_plotvoc_npc1_sfx_1", "other_audio"),
            ("prologuechapter_3.bnk", "play_chap3_newspaper_turn", "other_audio"),
            (
                "prologuechapter_0_part03.bnk",
                "play_prologuechapter_0_magiccharm01",
                "other_audio",
            ),
            (None, None, "unknown"),
        )
        line = replace(
            parse_story_document(
                [
                    "title",
                    "",
                    [
                        [
                            59,
                            "step",
                            payload("", "What really scared me..."),
                            None,
                            None,
                            [story_audio_cue(610018168)],
                        ]
                    ],
                ],
                "json_story_step_100631",
            )[0],
            collection_kind="main_story",
        )
        for bank, event, expected in cases:
            with self.subTest(bank=bank, event=event):

                class Resolver:
                    @staticmethod
                    def resolve(audio_id):
                        if audio_id is None:
                            return AudioResolution("no_audio", "blank_voice_id")
                        return AudioResolution(
                            "installed" if bank else "unresolved",
                            "resolved_local_media" if bank else "audio_id_not_in_config",
                            audio_id=audio_id,
                            bank=bank,
                            event=event,
                            media_ids=(927465334,) if bank else (),
                            available_media_ids=(927465334,) if bank else (),
                        )

                resolved = resolve_story_audio([line], Resolver())[0]
                self.assertEqual(resolved.story_audio_cues[0].audio_kind, expected)
                promoted = expected == "voice_candidate" and bank.startswith("plotvoc_")
                self.assertEqual(resolved.audio_status, "installed" if promoted else "no_audio")
                self.assertEqual(resolved.source_voice_id, "610018168" if promoted else None)
                self.assertEqual(
                    resolved.source_audio_completeness, "full" if promoted else "unknown"
                )
                self.assertEqual(resolved.speaker, "Narrator")
                with TemporaryDirectory() as temporary_directory:
                    output = write_story_index(
                        [resolved], Path(temporary_directory) / "index.jsonl"
                    )
                    record = json.loads(output.read_text().splitlines()[1])
                self.assertEqual(record["story_audio_cues"][0]["audio_kind"], expected)
                self.assertEqual(
                    record["source_audio_status"], "available" if promoted else "absent"
                )

    def test_times_effective_plotvoc_but_preserves_available_primary(self):
        line = replace(
            parse_story_document(
                [
                    "title",
                    "",
                    [
                        [
                            59,
                            "step",
                            payload("Vertin", "Original speech.", voice="700"),
                            None,
                            None,
                            [story_audio_cue(610018168)],
                        ]
                    ],
                ],
                "json_story_step_100631",
            )[0],
            collection_kind="main_story",
        )
        for kind, primary_installed in (
            ("main_story", True),
            ("main_story", False),
            ("character_story", True),
            ("character_story", False),
        ):
            with self.subTest(kind=kind, primary_installed=primary_installed):
                measured = []

                class Resolver:
                    @staticmethod
                    def resolve(audio_id):
                        return AudioResolution(
                            "installed"
                            if audio_id != "700" or primary_installed
                            else "configured_unavailable",
                            "resolved_local_media",
                            audio_id=audio_id,
                            bank="voice.bnk"
                            if audio_id == "700"
                            else "plotvoc_npc512101chapter6_part05.bnk",
                            event="play_voice"
                            if audio_id == "700"
                            else "play_plotvoc_chap6_npc512101_11129",
                            media_ids=(70,) if audio_id == "700" else (927465334,),
                            available_media_ids=(70,) if audio_id == "700" else (927465334,),
                        )

                class Probe:
                    @staticmethod
                    def probe(resolution):
                        measured.append(resolution.audio_id)
                        return SourceAudioTiming(
                            2, resolution.media_ids[0], "a" * 64, 24000, 48000, "r-test"
                        )

                resolved = resolve_story_audio(
                    [replace(line, collection_kind=kind)], Resolver(), duration_probe=Probe()
                )[0]
                self.assertEqual(measured, ["700" if primary_installed else "610018168"])
                self.assertEqual(resolved.source_voice_spec, "700")
                self.assertEqual(resolved.source_audio_duration_seconds, 2)
                self.assertEqual(resolved.source_audio_duration_sample_count, 48000)
                self.assertEqual(
                    resolved.source_audio_completeness,
                    "full" if kind == "main_story" else "unknown",
                )
                self.assertEqual(resolved.source_audio_cue_index, None if primary_installed else 1)
                self.assertEqual(
                    resolved.source_audio_wait_seconds, None if primary_installed else 2.3
                )
                with TemporaryDirectory() as directory:
                    output = write_story_index([resolved], Path(directory) / "index.jsonl")
                    record = json.loads(output.read_text().splitlines()[1])
                if primary_installed:
                    self.assertNotIn("source_audio_wait_seconds", record)
                    self.assertNotIn("source_audio_cue_index", record)
                else:
                    self.assertEqual(record["source_audio_wait_seconds"], 2.3)
                    self.assertEqual(record["source_audio_duration_seconds"], 2)

    def test_binds_exact_source_audio_timing_to_selected_chapter(self):
        line = parse_story_document(
            ["title", "", [[7, "step", payload("Brimley", "Hello.", voice="700")]]],
            "json_story_step_24006",
        )[0]

        class Resolver:
            @staticmethod
            def resolve(_audio_id):
                return AudioResolution(
                    "installed",
                    "resolved_local_media",
                    audio_id="700",
                    event="play_voice",
                    bank="voice.bnk",
                    media_ids=(70,),
                    available_media_ids=(70,),
                )

        class Probe:
            @staticmethod
            def probe(_resolution):
                return SourceAudioTiming(1.25, 70, "a" * 64, 24000, 30000, "r-test")

        timed = resolve_story_audio(
            [line],
            Resolver(),
            duration_probe=Probe(),
            duration_chapters=("24006",),
        )[0]

        self.assertEqual(timed.source_audio_duration_seconds, 1.25)
        self.assertEqual(timed.source_audio_duration_media_id, 70)
        self.assertEqual(timed.source_audio_duration_media_sha256, "a" * 64)
        self.assertEqual(timed.source_audio_duration_sample_rate, 24000)
        self.assertEqual(timed.source_audio_duration_sample_count, 30000)
        self.assertEqual(timed.source_audio_duration_decoder, "r-test")

        with TemporaryDirectory() as temporary_directory:
            output = write_story_index([timed], Path(temporary_directory) / "story.jsonl")
            metadata = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(
            metadata["source_audio_completion"],
            "verified-media-duration-seconds",
        )

    def test_writes_versioned_jsonl_contract(self):
        lines = parse_story_document(
            ["title", "", [[1, "step", payload("A", "Text")]]],
            "json_story_step_1001",
        )
        lines = [
            replace(
                lines[0],
                audio_status="installed",
                source_voice_id="7",
            )
        ]
        with TemporaryDirectory() as temporary_directory:
            output = write_story_index(lines, Path(temporary_directory) / "story.jsonl")
            records = [json.loads(row) for row in output.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[0]["schema"], "vntts.story-index")
        self.assertEqual(records[0]["schema_version"], 1)
        self.assertEqual(records[0]["story_text_policy"], STORY_TEXT_POLICY)
        self.assertEqual(records[1]["record_type"], "line")
        self.assertEqual(len(records[1]["text_sha256"]), 64)
        self.assertEqual(records[1]["source_audio_status"], "available")
        self.assertEqual(records[1]["source_audio_id"], "7")
        self.assertNotIn("collections", records[0])

    def test_writes_normalized_story_audio_cue_provenance(self):
        line = parse_story_document(
            [
                "title",
                "",
                [
                    [
                        1,
                        "step",
                        payload("A", "Bang!"),
                        None,
                        None,
                        [story_audio_cue(501787)],
                    ]
                ],
            ],
            "json_story_step_1001",
        )[0]
        cue = replace(
            line.story_audio_cues[0],
            audio_status="configured_unavailable",
            audio_reason="bank_not_installed",
            source_event="play_door",
            source_bank="story_sfx.bnk",
        )
        line = replace(line, story_audio_cues=(cue,))

        with TemporaryDirectory() as temporary_directory:
            output = write_story_index([line], Path(temporary_directory) / "story.jsonl")
            rows = output.read_text(encoding="utf-8").splitlines()
            metadata = json.loads(rows[0])
            record = json.loads(rows[1])

        self.assertEqual(record["story_audio_cues"][0]["source_audio_id"], "501787")
        self.assertEqual(record["story_audio_cues"][0]["source_audio_status"], "unavailable")
        self.assertEqual(record["story_audio_cues"][0]["source_event"], "play_door")

        self.assertEqual(metadata["story_audio_cue_count"], 1)
        self.assertEqual(
            metadata["story_audio_cue_status_counts"],
            {"configured_unavailable": 1},
        )

    def test_writes_game_derived_collection_catalog_and_line_membership(self):
        main = annotate_main_story_episode_lines(
            parse_story_document(
                ["title", "", [[1, "step", payload("A", "Main line.")]]],
                "json_story_step_101301",
            ),
            {"episode": "A Long Road"},
            {"json_episode": [[1, 13, 1, "episode", "", "", "", 101301, "", 0]]},
        )[0]
        anecdote = annotate_anecdote_lines(
            parse_story_document(
                ["title", "", [[1, "step", payload("B", "Anecdote line.")]]],
                "json_story_step_301801",
            ),
            {"story": "The Eaglet Takes Wing", "episode": "Departure"},
            {
                "json_hero_story": [[1, 1901, "", "", "", 0, 0, 1, "story", ""]],
                "json_episode": [[1, 1901, 1, "episode", "", "", "", 301801]],
            },
        )[0]

        with TemporaryDirectory() as temporary_directory:
            output = write_story_index([anecdote, main], Path(temporary_directory) / "story.jsonl")
            records = [json.loads(row) for row in output.read_text(encoding="utf-8").splitlines()]

        self.assertEqual(
            records[0]["collections"],
            [
                {
                    "collection_id": "reverse1999:main-story:13",
                    "kind": "main_story",
                    "order": 13,
                    "title": "Chapter 13",
                },
                {
                    "collection_id": "reverse1999:anecdote:1901",
                    "kind": "anecdote",
                    "order": 1,
                    "title": "The Eaglet Takes Wing",
                },
            ],
        )
        self.assertEqual(records[1]["collection_id"], "reverse1999:anecdote:1901")
        self.assertEqual(records[2]["collection_id"], "reverse1999:main-story:13")

    def test_collection_extensions_remain_readable_by_schema_v1_loader(self):
        line = replace(
            parse_story_document(
                ["title", "", [[1, "step", payload("A", "A story line.")]]],
                "json_story_step_1001",
            )[0],
            collection_id="reverse1999:anecdote:1",
            collection_title="A Story",
            collection_kind="anecdote",
            collection_order=1,
        )
        with TemporaryDirectory() as temporary_directory:
            output = write_story_index([line], Path(temporary_directory) / "story.jsonl")
            metadata, loaded_lines = load_story_index(output)

        self.assertEqual(metadata["collections"][0]["collection_id"], line.collection_id)
        self.assertEqual(loaded_lines[0].line_id, line.line_id)

    def test_filters_non_english_and_test_placeholder_lines_by_default(self):
        document = [
            "title",
            "",
            [
                [1, "step", payload("", "只有中文")],
                [2, "step", payload("", "A proper English line.")],
            ],
        ]
        lines = parse_story_document(document, "json_story_step_24006")
        all_lines = parse_story_document(
            document, "json_story_step_24006", include_non_speakable=True
        )
        self.assertEqual([line.text for line in lines], ["A proper English line."])
        self.assertEqual(len(all_lines), 2)
        self.assertFalse(all_lines[0].speakable)
        self.assertEqual(all_lines[0].filter_reason, "no_latin_text")
        self.assertEqual(classify_speakable_english("over", "128"), (False, "test_asset"))

    def test_positioned_subtitles_drop_coordinates_before_hashing_and_context(self):
        first = payload(
            "Chorus", "7,77#<color=#FF0000><size=55>Morgan le Fay.</size></color>", voice="42"
        )
        second = payload("Chorus", ' -427,220#<size=56>"A witch."</size>')
        third = payload("Chorus", "163,-54#Room #1 at 7,77#.")
        for values in (first, second, third):
            values[0], values[3] = 5, 12
        document = [
            "title",
            "",
            [[n, "", values] for n, values in enumerate((first, second, third), 1)],
        ]
        lines = add_story_context(parse_story_document(document, "json_story_step_101426"))
        self.assertEqual(
            [line.text for line in lines], ["Morgan le Fay.", '"A witch."', "Room #1 at 7,77#."]
        )
        self.assertEqual(lines[0].line_id, "reverse1999:101426:1")
        self.assertEqual(lines[0].source_voice_id, "42")
        self.assertEqual(lines[0].text_sha256, text_sha256("Morgan le Fay."))
        self.assertEqual(lines[1].previous_text, lines[0].text)
        self.assertEqual(lines[1].next_text, lines[2].text)

    def test_coordinate_syntax_is_specific_to_positioned_subtitles(self):
        for kind, layout, text in (
            (1, 0, "7,77#Keep this code."),
            (5, 2, "7,77#Keep this code."),
            (5, 12, "7#Keep this number."),
            (5, 12, "7,77 miles to go."),
            (5, 12, "Keep #1 and 2,3# in the text."),
        ):
            with self.subTest(kind=kind, layout=layout, text=text):
                values = payload("Speaker", text)
                values[0], values[3] = kind, layout
                (line,) = parse_story_document(["", "", [[1, "", values]]], "json_story_step_1001")
                self.assertEqual(line.text, text)

    def test_strips_rich_text_and_adds_neighbor_context(self):
        lines = parse_story_document(
            [
                "title",
                "",
                [
                    [1, "step", payload("A", "<b>First</b> line.")],
                    [2, "step", payload("B", "Second line.")],
                ],
            ],
            "json_story_step_24006",
        )
        lines = add_story_context(lines)
        self.assertEqual(lines[0].text, "First line.")
        self.assertEqual(lines[0].next_text, "Second line.")
        self.assertEqual(lines[1].previous_text, "First line.")

    def test_classifies_anecdote_assets_without_duplicating_lines(self):
        lines = parse_story_document(
            ["title", "", [[1, "step", payload("A", "Anecdote line.")]]],
            "json_story_step_301801",
        )
        language = {
            "hero": "Test Character",
            "story": "Synthetic Anecdote",
            "episode": "Synthetic Episode",
        }
        tables = {
            "json_hero_story": [[1, 1901, "", "", "hero", 0, 0, 1, "story", "fallback"]],
            "json_episode": [[190101, 1901, 4, "episode", "fallback", "", "", 301801]],
        }

        annotated = annotate_anecdote_lines(lines, language, tables)

        self.assertEqual(len(annotated), 1)
        self.assertEqual(annotated[0].source_kind, "anecdote")
        self.assertEqual(annotated[0].story_group, "1901")
        self.assertEqual(annotated[0].story_title, "Synthetic Anecdote")
        self.assertEqual(annotated[0].episode_title, "Synthetic Episode")
        self.assertEqual(annotated[0].collection_id, "reverse1999:anecdote:1901")
        self.assertEqual(annotated[0].collection_kind, "anecdote")

    def test_classifies_activity220_character_story_assets(self):
        lines = parse_story_document(
            ["title", "", [[1, "step", payload("Rhiannon", "Character story line.")]]],
            "json_story_step_314601",
        )
        language = {
            "activity": "The You That's Meant To Be",
            "episode": "The Young Traveler",
        }
        tables = {
            "json_activity": [[13710, "activity"]],
            "json_activity220_episode": [[13710, 1371001, 0, 0, "episode", 314601]],
        }

        annotated = annotate_activity220_story_lines(lines, language, tables)

        self.assertEqual(len(annotated), 1)
        self.assertEqual(annotated[0].source_kind, "activity_story")
        self.assertEqual(annotated[0].story_group, "13710")
        self.assertEqual(annotated[0].story_title, "The You That's Meant To Be")
        self.assertEqual(annotated[0].episode_title, "The Young Traveler")
        self.assertEqual(
            annotated[0].collection_id,
            "reverse1999:character-story:activity220:13710",
        )
        self.assertEqual(annotated[0].collection_kind, "character_story")

    def test_activity220_includes_explicit_continuations_in_episode_order(self):
        def asset(number, sequence):
            return parse_story_document(
                ["title", "", [[sequence, "step", payload("Narrator", "A story line.")]]],
                f"json_story_step_{number}",
            )[0]

        opening = asset(610042, 1250)
        continuation = asset(610006, 1)
        continuation_only = asset(610007, 1)
        minigame = asset(610005, 1)
        annotated = annotate_activity220_story_lines(
            [minigame, continuation_only, continuation, opening],
            {"episode": "Episode", "other": "Another episode"},
            {
                "json_activity220_episode": [
                    [1, 919001, 0, 0, "episode", 610042, 610005, 610006],
                    [1, 919002, 0, 0, "other", 0, 610005, 610007],
                ],
            },
        )
        _, other, after, before = annotated
        self.assertEqual(annotated[0], minigame)
        self.assertEqual(after.collection_id, before.collection_id)
        self.assertEqual(after.episode_title, before.episode_title)
        self.assertEqual(after.episode_start_chapter, before.chapter)
        self.assertEqual(after.line_id, continuation.line_id)
        self.assertEqual(other.collection_id, before.collection_id)
        self.assertEqual(other.episode_title, "Another episode")
        self.assertIsNone(other.episode_start_chapter)
        self.assertLess(before.story_order, after.story_order)
        self.assertLess(after.story_order, other.story_order)

    def test_maps_split_main_story_assets_to_player_visible_episodes(self):
        lines = [
            *parse_story_document(
                ["title", "", [[1, "step", payload("A", "First part.")]]],
                "json_story_step_101201",
            ),
            *parse_story_document(
                ["title", "", [[1, "step", payload("A", "Second part.")]]],
                "json_story_step_101202",
            ),
            *parse_story_document(
                ["title", "", [[1, "step", payload("B", "Next episode.")]]],
                "json_story_step_101203",
            ),
        ]
        language = {"named": "The Eternal Autumn"}
        tables = {
            "json_episode": [
                [1201, 12, 1, "", "", "", "", 101201, "", 101202],
                [11202, 112, 4, "named", "named", "", "", 101203, "", 0],
            ]
        }

        annotated = annotate_main_story_episode_lines(lines, language, tables)

        self.assertEqual(annotated[0].episode_title, "Episode 1")
        self.assertEqual(annotated[1].episode_title, "Episode 1")
        self.assertEqual(annotated[2].episode_title, "The Eternal Autumn")
        self.assertEqual({line.story_group for line in annotated}, {"main:12"})
        self.assertEqual({line.collection_id for line in annotated}, {"reverse1999:main-story:12"})

    def test_hero_story_links_use_localized_titles_before_filtering_and_hashing(self):
        language = {
            "station": "Abendmuse Radio",
            "city": "Berlin",
            "description": "A radio station.",
            "dialogue": "[3020901]",
            "aside": "[17]: [3020901] / [3020901], [1920], [18].",
        }
        tables = {
            "json_hero_story_introduce": [
                [3020901, "station", "", "description"],
                [17, "city", "", ""],
                [18, "missing", "", "description"],
            ],
            "json_hero_story_plot": [
                [302001007, 302001, "dialog", "", "", "dialogue"],
                [302001008, 302001, "aside", "", "", "aside"],
            ],
        }
        first, second = extract_hero_story_plot_lines(language, tables)
        self.assertEqual(first.line_id, "reverse1999:hero-story-plot:302001007")
        self.assertEqual(second.line_id, "reverse1999:hero-story-plot:302001008")
        self.assertEqual(first.text, "Abendmuse Radio")
        self.assertEqual(second.text, "Berlin: Abendmuse Radio / Abendmuse Radio, [1920], [18].")
        self.assertEqual(first.next_text, second.text)
        self.assertEqual(second.previous_text, first.text)
        for line in (first, second):
            self.assertEqual(line.text_sha256, text_sha256(line.text))

    def test_extracts_config_only_hero_story_dialogue_and_narration(self):
        language = {
            "hero": "Test Hero",
            "story": "Synthetic Story",
            "episode": "Synthetic Chapter",
            "role": "{roleName}",
            "dialogue": "A synthetic dialogue line.",
            "aside": "A synthetic narration line.",
            "control": "Tap to continue",
        }
        tables = {
            "json_hero_story": [[26, 0, "", "", "hero", 0, 0, 26, "story", "fallback"]],
            "json_hero_story_plot_group": [[303701, 26, "episode", "fallback", 0, "", 1, "hero"]],
            "json_hero_story_plot": [
                [303701004, 303701, "dialog", "", "role", "dialogue"],
                [303701005, 303701, "aside", "", "", "aside"],
                [303701006, 303701, "control", "", "", "control"],
            ],
        }

        lines = extract_hero_story_plot_lines(language, tables)

        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].speaker, "Test Hero")
        self.assertEqual(lines[0].source_kind, "hero_story_plot")
        self.assertEqual(lines[0].audio_status, "no_audio")
        self.assertEqual(lines[0].story_title, "Synthetic Story")
        self.assertEqual(lines[0].episode_title, "Synthetic Chapter")
        self.assertEqual(lines[0].collection_id, "reverse1999:anecdote:hero-story:26")
        self.assertEqual(lines[0].collection_order, 1)
        self.assertEqual(lines[0].next_text, "A synthetic narration line.")
        self.assertEqual(lines[1].kind, "narration")

    def test_routes_exact_unknown_unity_speaker_without_losing_source_voice(self):
        lines = parse_story_document(
            ["title", "", [[7, "step", payload("???", "A hidden speaker line.", voice="play_7")]]],
            "json_story_step_24006",
        )

        self.assertEqual(lines[0].speaker, "???")
        self.assertEqual(lines[0].voice_character, "Narrator")
        self.assertEqual(lines[0].source_voice_id, "play_7")
        self.assertEqual(lines[0].source_voice_spec, "play_7")

    def test_routes_exact_unknown_speaker_to_narrator_despite_contextual_reveal(self):
        language = {
            "hero": "Silverwing Eagle",
            "story": "The Eaglet Takes Wing",
            "episode": "An Eaglet on the Trail",
            "unknown": "???",
            "scope": "A familiar scope glint flashes.",
            "revealed": '"Thank you all for your cooperation."',
            "recognition": "Hearing that voice, Eagle lets out a sigh of relief.",
            "butterfly": "Lorentz Butterfly",
            "confirmed": "This tedious chase ends now.",
        }
        tables = {
            "json_hero_story": [[31, 0, "", "", "hero", 0, 0, 31, "story", "fallback"]],
            "json_hero_story_plot_group": [[315407, 31, "episode", "fallback", 0, "", 1, "hero"]],
            "json_hero_story_plot": [
                [315407062, 315407, "aside", "", "", "scope", 0, "3", "", "37500175#1", ""],
                [315407063, 315407, "dialog", "", "unknown", "revealed", 0, "", "", "", ""],
                [315407064, 315407, "aside", "", "", "recognition", 0, "", "", "", ""],
                [
                    315407065,
                    315407,
                    "dialog",
                    "",
                    "butterfly",
                    "confirmed",
                    0,
                    "",
                    "",
                    "",
                    "",
                ],
            ],
        }

        lines = extract_hero_story_plot_lines(language, tables)

        self.assertEqual(
            [line.line_id for line in lines],
            [
                "reverse1999:hero-story-plot:315407062",
                "reverse1999:hero-story-plot:315407063",
                "reverse1999:hero-story-plot:315407064",
                "reverse1999:hero-story-plot:315407065",
            ],
        )
        self.assertEqual(lines[1].speaker, "???")
        self.assertEqual(lines[1].voice_character, "Narrator")
        self.assertEqual(lines[3].speaker, "Lorentz Butterfly")
        self.assertEqual(lines[3].voice_character, "Marguerite")

    def test_rejects_conflicting_collection_metadata(self):
        lines = parse_story_document(
            [
                "title",
                "",
                [
                    [1, "step", payload("A", "One.")],
                    [2, "step", payload("A", "Two.")],
                ],
            ],
            "json_story_step_1001",
        )
        first = replace(
            lines[0],
            collection_id="reverse1999:test:1",
            collection_title="One",
            collection_kind="anecdote",
            collection_order=1,
        )
        second = replace(
            lines[1],
            collection_id="reverse1999:test:1",
            collection_title="Two",
            collection_kind="anecdote",
            collection_order=1,
        )

        with self.assertRaisesRegex(
            Reverse1999StoryError,
            "Conflicting collection metadata",
        ):
            build_story_collections([first, second])


if __name__ == "__main__":
    unittest.main()
