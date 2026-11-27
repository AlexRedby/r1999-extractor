import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from r1999extractor.reverse1999_index import (
    Reverse1999IndexError,
    bank_external_media_root,
    bank_index_staleness_reasons,
    bank_source_path,
    build_bank_index,
    classify_bank,
    main,
)
from r1999extractor.wwise import (
    WwiseActionReference,
    WwiseBankError,
    WwiseBankSummary,
    WwiseEventRoute,
)


class Reverse1999BankIndexTest(unittest.TestCase):
    def test_macos_base_and_downloaded_banks_share_safe_overlay_and_refresh(self):
        from r1999extractor.story_voice_candidates import snapshot_bank
        from tests.test_playable_voice import synthetic_bank

        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            downloaded = root / "Documents/ResLib/iOS/audios/iOS/en"
            packaged = root / "Game.app/Data/Raw/iOS"
            base = packaged / "audios/iOS/en"
            downloaded.mkdir(parents=True)
            base.mkdir(parents=True)
            payload = synthetic_bank(10, b"original", 40)
            (base / "mianvoc_hero3032.bnk").write_bytes(payload)
            (base / "story.bnk").write_bytes(payload)
            (downloaded / "story.bnk").write_bytes(synthetic_bank(10, b"updated!", 40))
            with patch(
                "r1999extractor.reverse1999_index.packaged_macos_resource_roots",
                return_value=(packaged,),
            ):
                output = root / "index.json"
                index, _ = build_bank_index(downloaded, output=output)
                self.assertEqual(index["bank_count"], 2)
                entries = {entry["filename"]: entry for entry in index["banks"]}
                centurion = entries["mianvoc_hero3032.bnk"]
                self.assertEqual(bank_source_path(index, centurion), base / centurion["filename"])
                self.assertEqual(bank_external_media_root(index, centurion), base.parent / "Media")
                self.assertEqual(snapshot_bank(index, centurion["filename"]).media[10], b"original")
                self.assertEqual(snapshot_bank(index, "story.bnk").media[10], b"updated!")
                self.assertEqual(bank_index_staleness_reasons(index), [])
                reused, _ = build_bank_index(downloaded, output=output)
                self.assertEqual(reused["reused_count"], 2)
                for invalid in ({"source_directory": str(root)}, {"path": "../outside.bnk"}):
                    with self.assertRaises(Reverse1999IndexError):
                        bank_source_path(index, centurion | invalid)
                (downloaded / "story.bnk").unlink()
                self.assertTrue(bank_index_staleness_reasons(index))
                refreshed, _ = build_bank_index(downloaded, output=output)
                self.assertEqual(refreshed["reused_count"], 1)
                self.assertEqual(snapshot_bank(refreshed, "story.bnk").media[10], b"original")

    def test_detects_new_changed_and_removed_bank_inputs(self):
        summary = WwiseBankSummary(154, ("BKHD",), (), 0, None)
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            original = root / "original.bnk"
            original.write_bytes(b"original")
            index, _output = build_bank_index(
                root,
                output=root / "index.json",
                inspector=Mock(return_value=summary),
            )

            self.assertEqual(bank_index_staleness_reasons(index), [])

            added = root / "added.bnk"
            added.write_bytes(b"added")
            self.assertRegex(
                " ".join(bank_index_staleness_reasons(index)),
                r"1 new bank\(s\): added\.bnk",
            )

            added.unlink()
            original.write_bytes(b"changed and larger")
            self.assertRegex(
                " ".join(bank_index_staleness_reasons(index)),
                r"1 changed bank\(s\): original\.bnk",
            )

            original.unlink()
            self.assertRegex(
                " ".join(bank_index_staleness_reasons(index)),
                r"1 removed bank\(s\): original\.bnk",
            )

    def test_classifies_story_and_activity_npc_bank_names(self):
        self.assertEqual(
            classify_bank("plotvoc_npc522301chapter9.bnk"),
            ("story-npc", ["npc", "story", "voice"]),
        )
        self.assertEqual(
            classify_bank("activitystory_event_npc520301_voc.bnk"),
            ("activity-npc", ["npc", "story", "activity", "voice"]),
        )
        self.assertEqual(
            classify_bank("activityvoc_story_npc505701_feichi.bnk"),
            (
                "scene-audio-npc",
                ["npc", "story", "activity", "voice", "scene-audio"],
            ),
        )
        self.assertEqual(
            classify_bank("plotvoc_npcnoname218chapter11.bnk"),
            ("story-npc", ["npc", "story", "voice"]),
        )

    def test_builds_searchable_npc_index_and_records_bank_metadata(self):
        summary = WwiseBankSummary(
            bank_version=154,
            sections=("BKHD", "DIDX", "DATA", "HIRC"),
            media_ids=(10, 20),
            embedded_media_bytes=1200,
            hirc_object_count=4,
            event_routes=(
                WwiseEventRoute(
                    event_id=40,
                    action_ids=(30,),
                    actions=(WwiseActionReference(30, 0x0403, 10),),
                    sound_ids=(10,),
                    media_ids=(20,),
                    streamed_media_ids=(20,),
                ),
            ),
        )
        inspector = Mock(return_value=summary)
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bank = root / "plotvoc_npc522301chapter9.bnk"
            bank.write_bytes(b"bank")
            output = root / "index.json"
            progress = []
            index, result = build_bank_index(
                root,
                output=output,
                inspector=inspector,
                progress=lambda *event: progress.append(event),
            )
            saved = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(result, output.resolve())
        self.assertEqual(index["bank_count"], 1)
        self.assertEqual(progress, [(0, 1, bank.resolve(), False), (1, 1, bank.resolve(), False)])
        self.assertEqual(index["npc_banks"], {"522301": [bank.name]})
        self.assertEqual(index["categories"], {"story-npc": 1})
        self.assertEqual(index["banks"][0]["chapters"], [9])
        self.assertEqual(index["banks"][0]["media_count"], 2)
        self.assertEqual(index["banks"][0]["embedded_media_ids"], [10, 20])
        self.assertEqual(saved["banks"][0]["hirc_object_count"], 4)
        self.assertEqual(saved["banks"][0]["event_count"], 1)
        self.assertEqual(
            saved["banks"][0]["events"],
            [
                {
                    "event_id": 40,
                    "action_ids": [30],
                    "actions": [
                        {
                            "action_id": 30,
                            "action_type": 0x0403,
                            "target_id": 10,
                        }
                    ],
                    "sound_ids": [10],
                    "media_ids": [20],
                    "streamed_media_ids": [20],
                }
            ],
        )
        inspector.assert_called_once_with(bank.resolve())

    def test_reuses_unchanged_entries_and_reinspects_changed_banks(self):
        summary = WwiseBankSummary(154, ("BKHD",), (), 0, None)
        first_inspector = Mock(return_value=summary)
        second_inspector = Mock(return_value=summary)
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bank = root / "npc513702_level01.bnk"
            bank.write_bytes(b"first")
            output = root / "index.json"
            build_bank_index(root, output=output, inspector=first_inspector)

            reused, _output = build_bank_index(
                root,
                output=output,
                inspector=second_inspector,
            )
            bank.write_bytes(b"changed-bank")
            changed, _output = build_bank_index(
                root,
                output=output,
                inspector=second_inspector,
            )

        self.assertEqual(reused["reused_count"], 1)
        self.assertEqual(changed["reused_count"], 0)
        first_inspector.assert_called_once_with(bank.resolve())
        second_inspector.assert_called_once_with(bank.resolve())

    def test_records_a_broken_bank_without_aborting_the_scan(self):
        inspector = Mock(side_effect=WwiseBankError("broken HIRC"))
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "bad.bnk").write_bytes(b"bad")

            index, _output = build_bank_index(
                root,
                output=root / "index.json",
                inspector=inspector,
            )

        self.assertEqual(index["error_count"], 1)
        self.assertEqual(index["banks"][0]["error"], "broken HIRC")

    def test_cli_uses_discovered_game_directory(self):
        with TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            output = root / "index.json"
            result = ({"bank_count": 2, "reused_count": 1, "error_count": 0}, output)
            with (
                patch(
                    "r1999extractor.reverse1999_index.find_game_audio_directory",
                    return_value=root,
                ),
                patch(
                    "r1999extractor.reverse1999_index.build_bank_index",
                    return_value=result,
                ) as build,
            ):
                status = main(["--output", str(output)])

        self.assertEqual(status, 0)
        self.assertEqual(build.call_args.args[0], root)


if __name__ == "__main__":
    unittest.main()
