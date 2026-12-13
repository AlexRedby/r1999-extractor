import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from r1999extractor.bootstrap import (
    PLAYER_VOICE_CANDIDATES_FIELD,
    BootstrapError,
    _prepare_player_portraits,
    _publish_player_voice_manifest,
    bootstrap_local_artifacts,
    main,
    prepare_player_voice_candidates,
)
from r1999extractor.player_voice_cache import player_voice_cache
from r1999extractor.reverse1999_index import index_version
from r1999extractor.source_audio_progress import (
    SourceAudioProgressStream,
    report_source_audio_progress,
)
from r1999extractor.story_audio import wwise_event_id
from r1999extractor.story_voice_candidates import (
    CANDIDATE_ADMISSION_POLICY_VERSION,
    REPORT_SCHEMA,
    REPORT_VERSION,
    build_story_voice_candidates,
    collect_story_voice_lines,
)
from tests.test_playable_voice import character_row, voice_row
from tests.test_story_voice_candidates import candidate_fixture, decode_candidate, story_line
from tests.test_voice_reference_quality import write_wav


class BootstrapTest(unittest.TestCase):
    def test_structured_import_never_starts_legacy_per_voice_portrait_scan(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "portraits").mkdir()
            (root / "portraits" / "characters.json").write_text("{}")
            with patch(
                "r1999extractor.bootstrap.extract_story_portraits",
                side_effect=AssertionError("legacy scan"),
            ):
                for name in ("story-index.jsonl", "narrator-index.jsonl"):
                    with self.subTest(index=name):
                        self.assertEqual(
                            _prepare_player_portraits(root / name, ("308001.png",)), {}
                        )

    def test_publishes_audio_only_paused_reference_with_retained_silence_warning(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            wav = root / "source.wav"
            tone = 0.25 * np.sin(2 * np.pi * 220 * np.arange(12800) / 16000)
            write_wav(wav, np.concatenate((tone, np.zeros(19200), tone)))
            story, index, snapshots = candidate_fixture(
                root,
                [story_line(1, "First phrase, then another.", portrait=None)],
                {"hero_story.bnk": {10: wav.read_bytes()}},
            )
            report_path, report = build_story_voice_candidates(
                story,
                index,
                ["Hero"],
                root / "candidates",
                decoder="true",
                bank_loader=lambda _index, bank: snapshots[bank],
                media_decoder=decode_candidate,
                reference_admission_policy="audio-only",
            )
            candidate = report["candidates"][0]
            self.assertTrue(candidate["technical_pass"])
            self.assertEqual(candidate["metrics"]["technical_flags"], ("excessive-silence",))
            manifest_path = report_path.parent / "manifest.json"
            digest = hashlib.sha256(story.read_bytes()).hexdigest()
            _publish_player_voice_manifest(
                report_path,
                report,
                manifest_path,
                story,
                story,
                digest,
                digest,
                reference_admission_policy="audio-only",
            )
            manifest = json.loads(manifest_path.read_text())
            self.assertEqual(len(manifest["voices"]), 1)
            evidence = manifest[PLAYER_VOICE_CANDIDATES_FIELD]
            self.assertEqual(evidence["schema_version"], 7)
            self.assertEqual(
                evidence["variants"][0]["reference_sha256"], candidate["reference_sha256"]
            )

    def test_audio_only_publishes_text_ambiguity_but_blocks_all_identity_admission_paths(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            story = root / "story.jsonl"
            story.write_text("{}\n")
            digest = hashlib.sha256(story.read_bytes()).hexdigest()
            candidates = []
            for media_id in (1, 2, 3):
                reference = root / f"{media_id}.wav"
                reference.write_bytes(f"voice {media_id}".encode())
                candidates.append(
                    {
                        "character": "Hero",
                        "portrait": None,
                        "source_bank": "hero.bnk",
                        "media_id": media_id,
                        "reference": reference.name,
                        "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
                        "source_lines": [
                            {"line_id": "first", "text": "First source text."},
                            {"line_id": "second", "text": "Conflicting source text."},
                        ],
                        "candidate_origin": "story_line_route",
                        "technical_pass": True,
                        "transcript_conflict": True,
                        "speaker_identity_conflict": media_id != 1,
                        "metrics": {"duration_seconds": 3.0, "quality_score": 90},
                    }
                )
            report = {
                "schema": REPORT_SCHEMA,
                "schema_version": REPORT_VERSION,
                "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                "reference_admission_policy": "audio-only",
                "story_index": str(story),
                "story_index_sha256": digest,
                "groups": [
                    {
                        "character": "Hero",
                        "portrait": None,
                        "source_bank": "hero.bnk",
                        "recommended_media_ids_for_audition": [2],
                        "manual_review_media_ids_for_audition": [3],
                    }
                ],
                "candidates": candidates,
            }
            report_path = root / "report.json"
            report_path.write_text(json.dumps(report))
            manifest = root / "manifest.json"
            with self.assertRaisesRegex(BootstrapError, "reference admission policy differs"):
                _publish_player_voice_manifest(
                    report_path, report, manifest, story, story, digest, digest
                )
            _publish_player_voice_manifest(
                report_path,
                report,
                manifest,
                story,
                story,
                digest,
                digest,
                reference_admission_policy="audio-only",
            )
            document = json.loads(manifest.read_text())
            evidence = document[PLAYER_VOICE_CANDIDATES_FIELD]
            self.assertEqual(len(document["voices"]), 1)
            self.assertEqual(evidence["reference_admission_policy"], "audio-only")
            self.assertEqual(
                {excerpt["text"] for excerpt in evidence["variants"][0]["source_excerpts"]},
                {"First source text.", "Conflicting source text."},
            )
            self.assertEqual(json.loads(report_path.read_text()), report)

    def setUp(self):
        registry = patch(
            "r1999extractor.reverse1999_config._windows_registry_install_locations",
            return_value=((), ()),
        )
        registry.start()
        self.addCleanup(registry.stop)

    def test_requires_exact_integer_report_and_admission_policy_versions(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            story = root / "story.jsonl"
            story.write_text("{}\n")
            digest = hashlib.sha256(story.read_bytes()).hexdigest()
            report = {
                "schema": REPORT_SCHEMA,
                "schema_version": REPORT_VERSION,
                "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                "reference_admission_policy": "transcript-bound",
                "story_index": str(story),
                "story_index_sha256": digest,
                "groups": [],
                "candidates": [],
            }
            manifest = root / "manifest.json"
            for field, values, message in (
                (
                    "reference_admission_policy",
                    (None, True, "audio-only", "unknown", []),
                    "reference admission policy differs",
                ),
                (
                    "admission_policy_version",
                    (None, True, False, 2.0, "2", 1, []),
                    "admission policy is stale",
                ),
                (
                    "schema_version",
                    (None, True, False, 1.0, 2.0, "2", 3, []),
                    "report story index changed",
                ),
            ):
                for value in values:
                    with self.subTest(field=field, value=value):
                        invalid = {**report, field: value}
                        if value is None:
                            invalid.pop(field)
                        with self.assertRaisesRegex(BootstrapError, message):
                            _publish_player_voice_manifest(
                                root / "report.json",
                                invalid,
                                manifest,
                                story,
                                story,
                                digest,
                                digest,
                            )
            for version in (1, REPORT_VERSION):
                with self.subTest(supported_version=version):
                    with self.assertRaisesRegex(BootstrapError, "No technically usable"):
                        _publish_player_voice_manifest(
                            root / "report.json",
                            {**report, "schema_version": version},
                            manifest,
                            story,
                            story,
                            digest,
                            digest,
                        )
            self.assertFalse(manifest.exists())

    def test_all_rejected_report_survives_retry_without_a_successful_manifest(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "reverse1999"
            output.mkdir()
            story = output / "story-index.jsonl"
            story.write_text("{}\n")
            (output / "english-bank-index.json").write_text("{}")
            report_paths = []

            def build(_story, _banks, _roles, destination, **_options):
                destination.mkdir(parents=True)
                report = {
                    "schema": REPORT_SCHEMA,
                    "schema_version": REPORT_VERSION,
                    "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                    "reference_admission_policy": "transcript-bound",
                    "story_index": str(story),
                    "story_index_sha256": hashlib.sha256(story.read_bytes()).hexdigest(),
                    "outcome": "no_usable_candidates",
                    "groups": [],
                    "candidates": [],
                    "rejected_candidates": [{"media_id": 791255529, "error": "no speech"}],
                }
                report_path = destination / "report.json"
                report_path.write_text(json.dumps(report))
                report_paths.append(report_path)
                return report_path, report

            with patch(
                "r1999extractor.bootstrap.build_story_voice_candidates", side_effect=build
            ) as builder:
                for _attempt in range(2):
                    with self.assertRaisesRegex(
                        BootstrapError, "1 unusable audio rejection"
                    ) as raised:
                        prepare_player_voice_candidates(roles=("Hero",), data_directory=root)
                    self.assertIn(str(report_paths[0]), str(raised.exception))
                    self.assertTrue(report_paths[0].is_file())
                    self.assertFalse((report_paths[0].parent / "manifest.json").exists())
                self.assertEqual(builder.call_count, 1)

    def test_publishes_manual_too_long_playable_candidate_with_checksum_bound_excerpt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            reference_index = root / "narrator-index.jsonl"
            target_index = root / "story-index.jsonl"
            reference_index.write_text("reference\n", encoding="utf-8")
            target_index.write_text("target\n", encoding="utf-8")
            reference_sha256 = hashlib.sha256(reference_index.read_bytes()).hexdigest()
            target_sha256 = hashlib.sha256(target_index.read_bytes()).hexdigest()
            reference = root / "references/rhiannon.wav"
            reference.parent.mkdir()
            reference.write_bytes(b"voice")
            source_line = {
                "line_id": "playable-voice:3146:1314605:4",
                "source_audio_id": "1314605",
                "collection_title": "Greetings",
                "text": "Good to see you, Vertin!",
            }
            candidate = {
                "character": "Rhiannon",
                "portrait": None,
                "source_bank": "hero3146_mainvoc.bnk",
                "media_id": 1052088700,
                "source_event_ids": [1314605],
                "candidate_origin": "story_line_route",
                "reference": "references/rhiannon.wav",
                "reference_sha256": hashlib.sha256(b"voice").hexdigest(),
                "source_lines": [
                    source_line,
                    {
                        "line_id": "playable-voice:3146:1314635:4",
                        "source_audio_id": "1314635",
                        "collection_title": "Night",
                        "text": "Good to see you, Vertin!",
                    },
                ],
                "metrics": {"duration_seconds": 15.3, "quality_score": 80},
            }
            report = {
                "schema": REPORT_SCHEMA,
                "schema_version": REPORT_VERSION,
                "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                "reference_admission_policy": "transcript-bound",
                "story_index": str(reference_index.resolve()),
                "story_index_sha256": reference_sha256,
                "groups": [
                    {
                        "character": "Rhiannon",
                        "portrait": None,
                        "source_bank": "hero3146_mainvoc.bnk",
                        "recommended_media_ids_for_audition": [],
                        "manual_review_media_ids_for_audition": [1052088700],
                    }
                ],
                "candidates": [candidate],
            }
            report_path = root / "report.json"
            report_path.write_text(json.dumps(report), encoding="utf-8")
            manifest_path = root / "manifest.json"

            _publish_player_voice_manifest(
                report_path,
                report,
                manifest_path,
                reference_index,
                target_index,
                reference_sha256,
                target_sha256,
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        evidence = manifest[PLAYER_VOICE_CANDIDATES_FIELD]
        variant = evidence["variants"][0]
        self.assertEqual(evidence["schema_version"], 7)
        self.assertEqual(len(manifest["voices"]), 1)
        self.assertEqual(
            variant["source_line_ids"],
            ["playable-voice:3146:1314605:4", "playable-voice:3146:1314635:4"],
        )
        self.assertEqual(variant["source_voice_ids"], ["1314605", "1314635"])
        self.assertEqual(
            variant["source_excerpts"],
            [
                {
                    "line_id": "playable-voice:3146:1314605:4",
                    "title": "Greetings",
                    "text": "Good to see you, Vertin!",
                }
            ],
        )
        self.assertEqual(
            variant["variant_id"],
            hashlib.sha256(
                json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
        )

    def test_publishes_all_clean_references_beyond_three_recommendations(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            reference_index = root / "narrator-index.jsonl"
            target_index = root / "story-index.jsonl"
            reference_index.write_text("reference\n", encoding="utf-8")
            target_index.write_text("target\n", encoding="utf-8")
            report_path = root / "report.json"
            candidates = []
            for media_id in range(1, 7):
                reference = root / "references" / f"{media_id}.wav"
                reference.parent.mkdir(exist_ok=True)
                reference.write_bytes(f"voice {media_id}".encode())
                candidates.append(
                    {
                        "character": "Centurion",
                        "portrait": None,
                        "source_bank": "mianvoc_hero3032.bnk",
                        "media_id": media_id,
                        "reference": f"references/{media_id}.wav",
                        "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
                        "source_lines": []
                        if media_id == 6
                        else [
                            {
                                "line_id": f"playable-voice:3032:{media_id}",
                                "text": f"Original line {media_id}.",
                            }
                        ],
                        "source_event_ids": [media_id],
                        "candidate_origin": (
                            "exact_bank_unrouted_media" if media_id == 6 else "story_line_route"
                        ),
                        "metrics": {"duration_seconds": 3.0, "quality_score": 90},
                        "technical_pass": media_id != 5,
                        "transcript_conflict": False,
                    }
                )
            report = {
                "schema": REPORT_SCHEMA,
                "schema_version": REPORT_VERSION,
                "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                "reference_admission_policy": "transcript-bound",
                "story_index": str(reference_index.resolve()),
                "story_index_sha256": hashlib.sha256(reference_index.read_bytes()).hexdigest(),
                "groups": [
                    {
                        "character": "Centurion",
                        "portrait": None,
                        "source_bank": "mianvoc_hero3032.bnk",
                        "recommended_media_ids_for_audition": [1, 2, 3],
                        "manual_review_media_ids_for_audition": [],
                    }
                ],
                "candidates": candidates,
            }
            report_path.write_text(json.dumps(report), encoding="utf-8")

            _publish_player_voice_manifest(
                report_path,
                report,
                root / "manifest.json",
                reference_index,
                target_index,
                report["story_index_sha256"],
                hashlib.sha256(target_index.read_bytes()).hexdigest(),
            )
            manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))

        self.assertEqual(len(manifest["voices"]), 4)
        self.assertEqual(
            [
                variant["source_event_ids"][0]
                for variant in manifest[PLAYER_VOICE_CANDIDATES_FIELD]["variants"]
            ],
            [1, 2, 3, 4],
        )

    def test_playable_voice_is_available_only_in_narrator_index(self):
        tables = {
            "json_character": [character_row(3141, "centurion", "Centurion")],
            "json_character_voice": [
                voice_row(3141, 1314101, "first", "Hello there.#0|Welcome.#2.5"),
                voice_row(3141, 1314102, "missing", "Not installed."),
            ],
            "json_story_audio_role": [[1314101, "play_hero3141_mainvoc_1", "hero3141_mainvoc"]],
        }
        bank_index = {
            "version": index_version,
            "game_audio_directory": "/game/en",
            "banks": [
                {
                    "filename": "hero3141_mainvoc.bnk",
                    "events": [
                        {"event_id": wwise_event_id("play_hero3141_mainvoc_1"), "media_ids": [42]}
                    ],
                    "embedded_media_ids": [42],
                }
            ],
        }
        bank_index["banks"].append(
            {"filename": "hero3141_mainstory.bnk", "embedded_media_ids": [7]}
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch(
                    "r1999extractor.bootstrap.load_config_directory",
                    return_value=({"centurion": "Centurion", "first": "First Encounter"}, tables),
                ),
                patch(
                    "r1999extractor.bootstrap.build_bank_index",
                    return_value=(bank_index, root / "bank.json"),
                ),
                patch(
                    "r1999extractor.bootstrap.find_story_bundle", return_value=root / "story.dat"
                ),
                patch("r1999extractor.bootstrap.extract_story_lines", return_value=[]),
                patch("r1999extractor.bootstrap.enrich_story_sources", return_value=[]),
            ):
                result = bootstrap_local_artifacts(
                    config_directory=root, game_audio_directory=root, data_directory=root
                )
            lines, digest = collect_story_voice_lines(result["narrator_index"], ("Centurion",))
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0].text, "Hello there. Welcome.")
            self.assertEqual(lines[0].source_media_ids, (42,))
            self.assertEqual(result["story_line_count"], 0)
            (root / "reverse1999" / "english-bank-index.json").write_text("{}")
            with patch(
                "r1999extractor.bootstrap.prepare_narrator_references",
                return_value=root / "manifest.json",
            ) as prepare:
                prepare_player_voice_candidates(
                    roles=("Centurion",),
                    data_directory=root,
                    narrator=True,
                    narrator_line_id=lines[0].line_id,
                )
            self.assertEqual(prepare.call_args.args[0], result["narrator_index"])
            self.assertEqual(prepare.call_args.args[2], "Centurion")
            self.assertEqual(prepare.call_args.kwargs["line_id"], lines[0].line_id)
            self.assertEqual(lines[0].collection_title, "First Encounter")

    def test_requires_discoverable_installed_inputs(self):
        with (
            patch("r1999extractor.bootstrap.find_game_config_directory", return_value=None),
            self.assertRaisesRegex(BootstrapError, "configs"),
        ):
            bootstrap_local_artifacts()

    def test_cli_reports_missing_config_probes_on_stderr_only(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            program_files = root / "Program Files (x86)"
            platform = (
                program_files
                / "reverse1999_global"
                / "Reverse1999en"
                / "reverse1999_Data"
                / "StreamingAssets"
                / "PersistentRoot"
            )
            stderr = io.StringIO()
            stdout = io.StringIO()

            def discover_config(*, logger=None):
                from r1999extractor.reverse1999_config import find_game_config_directory

                return find_game_config_directory(
                    root / "Users" / "player",
                    {"ProgramFiles(x86)": str(program_files)},
                    logger=logger,
                )

            with (
                patch("r1999extractor.bootstrap.find_game_config_directory", discover_config),
                patch(
                    "r1999extractor.reverse1999_config.packaged_macos_resource_roots",
                    return_value=(),
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(main(["--data-directory", str(root / "output")]), 1)

        diagnostics = stderr.getvalue()
        config_path = platform / "configs"
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn(str(config_path), diagnostics)
        self.assertIn("datacfg_1.dat=False", diagnostics)
        self.assertIn("json_language_en.json.dat=False", diagnostics)
        self.assertTrue(diagnostics.rstrip().endswith("Unable to find installed game configs"))

    def test_uses_local_output_directory_for_every_artifact(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "configs"
            audio = root / "audio"
            bundle = root / "story.dat"
            config.mkdir()
            audio.mkdir()
            bundle.write_bytes(b"synthetic")
            bank_index = {"version": index_version, "game_audio_directory": str(audio), "banks": []}
            progress = []
            source_progress = []

            def build_banks(_audio, *, output, progress):
                progress(0, 1, audio / "voice.bnk", False)
                progress(1, 1, audio / "voice.bnk", True)
                return bank_index, output

            def extract_stories(_bundle, *, progress):
                progress(0, 1, "")
                progress(1, 1, "json_story_step_100101")
                return []

            with (
                patch("r1999extractor.bootstrap.load_config_directory", return_value=({}, {})),
                patch(
                    "r1999extractor.bootstrap.build_bank_index",
                    side_effect=build_banks,
                ),
                patch("r1999extractor.bootstrap.find_story_bundle", return_value=bundle),
                patch("r1999extractor.bootstrap.extract_story_lines", side_effect=extract_stories),
                patch("r1999extractor.bootstrap.enrich_story_sources", return_value=[]),
                patch("r1999extractor.bootstrap.StoryAudioResolver"),
                patch("r1999extractor.bootstrap.write_story_index") as write_story,
            ):
                write_story.side_effect = lambda _lines, path, **_kwargs: path
                result = bootstrap_local_artifacts(
                    config_directory=config,
                    game_audio_directory=audio,
                    data_directory=root / "local",
                    progress=progress.append,
                    source_progress=source_progress.append,
                )

        self.assertIn("reverse1999", str(result["catalog"]))
        self.assertIn("reverse1999", str(result["story_index"]))
        self.assertIn("reverse1999", str(result["source_audit"]))
        self.assertNotIn("generation_queue", result)
        self.assertNotIn("generation_item_count", result)
        self.assertFalse((root / "local/reverse1999/generation-queue.jsonl").exists())
        self.assertEqual(progress[-1], "Preparing character portraits")
        self.assertFalse(any("generation" in message.casefold() for message in progress))
        self.assertEqual(
            [
                (event["stage"], event["processed"], event["total"], event["state"])
                for event in source_progress
            ],
            [
                ("configuration", 0, 0, "analyzing"),
                ("banks", 0, 0, "analyzing"),
                ("banks", 0, 1, "analyzing"),
                ("banks", 1, 1, "analyzing"),
                ("story-assets", 0, 0, "analyzing"),
                ("story-assets", 0, 1, "analyzing"),
                ("story-assets", 1, 1, "analyzing"),
                ("artifacts", 0, 0, "analyzing"),
                ("artifacts", 0, 0, "publishing"),
                ("portraits", 0, 0, "analyzing"),
                ("portraits", 0, 0, "publishing"),
            ],
        )

    def test_cli_reports_source_only_summary(self):
        result = {
            "bank_index": Path("bank.json"),
            "catalog": Path("catalog.json"),
            "story_index": Path("story.jsonl"),
            "source_audit": Path("audit.json"),
            "story_line_count": 7,
        }
        stderr = io.StringIO()
        stdout = io.StringIO()
        with (
            patch(
                "r1999extractor.bootstrap.bootstrap_local_artifacts", return_value=result
            ) as build,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = main([])

        self.assertEqual(exit_code, 0)
        self.assertEqual(stdout.getvalue(), "Built 7 story lines and source artifacts\n")
        self.assertNotIn("Unable to find", stderr.getvalue())
        with patch(
            "r1999extractor.bootstrap.bootstrap_local_artifacts", return_value=result
        ) as build:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["--progress-stdout"]), 0)
            self.assertTrue(callable(build.call_args.kwargs["progress"]))
            self.assertNotIsInstance(build.call_args.kwargs["progress"], SourceAudioProgressStream)
            self.assertIsInstance(
                build.call_args.kwargs["source_progress"], SourceAudioProgressStream
            )

    def test_cli_flushes_phase_and_streams_progress_before_bootstrap_returns(self):
        stdout = io.StringIO()

        def build(**options):
            options["progress"]("Indexing installed Wwise banks")
            flush.assert_called_once()
            self.assertEqual(stdout.getvalue(), "Indexing installed Wwise banks\n")
            report_source_audio_progress(options["source_progress"], "banks", 0, 1)
            self.assertIn("R1999_PROGRESS ", stdout.getvalue())
            report_source_audio_progress(options["source_progress"], "banks", 1, 1)
            return {"story_line_count": 1}

        with (
            patch("r1999extractor.bootstrap.bootstrap_local_artifacts", side_effect=build),
            patch.object(stdout, "flush", wraps=stdout.flush) as flush,
            redirect_stdout(stdout),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(["--progress-stdout"]), 0)
        events = [
            json.loads(line.removeprefix("R1999_PROGRESS "))
            for line in stdout.getvalue().splitlines()
            if line.startswith("R1999_PROGRESS ")
        ]
        self.assertEqual([event["processed"] for event in events], [0, 1])

    def test_cli_forwards_selected_target_story_index(self):
        target = Path("selected-story-index.jsonl")
        with patch(
            "r1999extractor.bootstrap.prepare_player_voice_candidates",
            return_value=Path("manifest.json"),
        ) as prepare:
            self.assertEqual(
                main(
                    [
                        "--prepare-voice-candidates-only",
                        "--voice-candidate-role",
                        "Hero",
                        "--target-story-index",
                        str(target),
                        "--reference-admission-policy",
                        "audio-only",
                    ]
                ),
                0,
            )

        self.assertEqual(prepare.call_args.kwargs["target_story_index"], target)
        self.assertEqual(prepare.call_args.kwargs["reference_admission_policy"], "audio-only")
        self.assertNotIn("progress", prepare.call_args.kwargs)

    def test_candidate_cli_streams_progress_before_final_stdout_summary(self):
        def prepare_with_progress(**kwargs):
            report_source_audio_progress(kwargs["progress"], "references", 0, 2)
            report_source_audio_progress(kwargs["progress"], "references", 2, 2)
            return Path("manifest.json")

        with patch(
            "r1999extractor.bootstrap.prepare_player_voice_candidates",
            side_effect=prepare_with_progress,
        ) as prepare:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                self.assertEqual(
                    main(
                        [
                            "--prepare-voice-candidates-only",
                            "--voice-candidate-role",
                            "Hero",
                            "--progress-stdout",
                        ]
                    ),
                    0,
                )
            self.assertIsInstance(prepare.call_args.kwargs["progress"], SourceAudioProgressStream)
            lines = [line for line in stdout.getvalue().splitlines() if line]
            events = [json.loads(line.removeprefix("R1999_PROGRESS ")) for line in lines[:-1]]
            self.assertEqual([event["processed"] for event in events], [0, 2])
            self.assertEqual(json.loads(lines[-1]), {"voice_manifest": "manifest.json"})

    def test_prepares_and_reuses_player_voice_candidate_manifest(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "reverse1999"
            output.mkdir()
            story = output / "story-index.jsonl"
            bundles = root / "installed" / "bundles"
            bundles.mkdir(parents=True)
            source_bundle = bundles / "story.dat"
            source_bundle.write_bytes(b"story bundle")
            story.write_text(
                json.dumps(
                    {
                        "record_type": "metadata",
                        "source_bundle": str(source_bundle),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            story_digest = hashlib.sha256(story.read_bytes()).hexdigest()
            (output / "english-bank-index.json").write_text("{}", encoding="utf-8")
            builds = []

            def build(
                _story,
                _banks,
                roles,
                destination,
                *,
                playable_speech_only=False,
                include_unlinked_bank_media=False,
                reuse_published_references=False,
                reference_index_cache=None,
                reference_admission_policy="transcript-bound",
                progress=None,
            ):
                self.assertTrue(include_unlinked_bank_media)
                self.assertTrue(reuse_published_references)
                self.assertFalse(playable_speech_only)
                self.assertIsNone(reference_index_cache)
                builds.append(tuple(roles))
                destination.mkdir(parents=True)
                reference = destination / "references" / "hero.wav"
                reference.parent.mkdir()
                reference.write_bytes(b"voice")
                source_line = {
                    "line_id": "line:source",
                    "source_audio_id": "play_hero_7",
                }
                report = {
                    "schema": REPORT_SCHEMA,
                    "schema_version": REPORT_VERSION,
                    "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                    "reference_admission_policy": reference_admission_policy,
                    "story_index": str(story.resolve()),
                    "story_index_sha256": story_digest,
                    "groups": [
                        {
                            "character": "Hero",
                            "portrait": "hero.png",
                            "source_bank": "hero.bnk",
                            "recommended_media_ids_for_audition": [7],
                        }
                    ],
                    "candidates": [
                        {
                            "character": "Hero",
                            "portrait": "hero.png",
                            "source_bank": "hero.bnk",
                            "media_id": 7,
                            "source_event_ids": [70],
                            "candidate_origin": "exact_bank_unrouted_media",
                            "reference": "references/hero.wav",
                            "reference_sha256": hashlib.sha256(b"voice").hexdigest(),
                            "speaker_identity_conflict": False,
                            "source_lines": [
                                source_line,
                                {"line_id": "line:Z", "source_audio_id": "play_Z"},
                                {"line_id": "line:a", "source_audio_id": "play_a"},
                            ],
                            "metrics": {"duration_seconds": 3.0, "quality_score": 100},
                        }
                    ],
                }
                report_path = destination / "report.json"
                report_path.write_text(json.dumps(report), encoding="utf-8")
                report_source_audio_progress(progress, "references", 0, 1)
                report_source_audio_progress(progress, "references", 1, 1)
                report_source_audio_progress(progress, "references", 1, 1, "publishing")
                return report_path, report

            with (
                patch(
                    "r1999extractor.bootstrap.build_story_voice_candidates",
                    side_effect=build,
                ),
                patch(
                    "r1999extractor.bootstrap.extract_story_portraits",
                    return_value={"hero.png": "a" * 64},
                ) as portraits,
            ):
                events = []
                self.assertIsNone(
                    player_voice_cache(roles=("Hero",), data_directory=root).existing_manifest()
                )
                self.assertFalse((output / "voice-candidates").exists())
                first = prepare_player_voice_candidates(
                    roles=("Hero",), data_directory=root, progress=events.append
                )
                portraits.assert_called_once_with(
                    bundles.resolve(),
                    {"hero.png"},
                    (output / "portraits").resolve(),
                    cache_key=story_digest,
                    progress=events.append,
                )
                self.assertEqual([event["processed"] for event in events], [0, 1, 1])
                second = prepare_player_voice_candidates(roles=("Hero",), data_directory=root)
                self.assertEqual(builds, [("Hero",)])
                self.assertEqual(
                    player_voice_cache(roles=("Hero",), data_directory=root).existing_manifest(),
                    first,
                )
                audio_only = prepare_player_voice_candidates(
                    roles=("Hero",),
                    data_directory=root,
                    reference_admission_policy="audio-only",
                )
                self.assertNotEqual(first, audio_only)
                audio_only_evidence = json.loads(audio_only.read_text())[
                    PLAYER_VOICE_CANDIDATES_FIELD
                ]
                self.assertEqual(audio_only_evidence["reference_admission_policy"], "audio-only")
                self.assertEqual(
                    prepare_player_voice_candidates(roles=("Hero",), data_directory=root), first
                )
                self.assertEqual(
                    prepare_player_voice_candidates(
                        roles=("Hero",),
                        data_directory=root,
                        reference_admission_policy="audio-only",
                    ),
                    audio_only,
                )
                stale_audio_only = json.loads(audio_only.read_text())
                stale_audio_only[PLAYER_VOICE_CANDIDATES_FIELD]["reference_admission_policy"] = (
                    "transcript-bound"
                )
                audio_only.write_text(json.dumps(stale_audio_only))
                self.assertIsNone(
                    player_voice_cache(
                        roles=("Hero",),
                        data_directory=root,
                        reference_admission_policy="audio-only",
                    ).existing_manifest()
                )
                self.assertEqual(json.loads(audio_only.read_text()), stale_audio_only)
                self.assertEqual(
                    prepare_player_voice_candidates(
                        roles=("Hero",),
                        data_directory=root,
                        reference_admission_policy="audio-only",
                    ),
                    audio_only,
                )
                self.assertEqual(
                    json.loads(audio_only.read_text())[PLAYER_VOICE_CANDIDATES_FIELD][
                        "reference_admission_policy"
                    ],
                    "audio-only",
                )
                for version in (None, True, False, 7.0, "7", 6, []):
                    with self.subTest(cached_manifest_version=version):
                        cached_manifest = json.loads(first.read_text(encoding="utf-8"))
                        cached_evidence = cached_manifest[PLAYER_VOICE_CANDIDATES_FIELD]
                        if version is None:
                            cached_evidence.pop("schema_version")
                        else:
                            cached_evidence["schema_version"] = version
                        first.write_text(json.dumps(cached_manifest), encoding="utf-8")
                        self.assertEqual(
                            prepare_player_voice_candidates(roles=("Hero",), data_directory=root),
                            first,
                        )
                        refreshed = json.loads(first.read_text(encoding="utf-8"))
                        refreshed_version = refreshed[PLAYER_VOICE_CANDIDATES_FIELD][
                            "schema_version"
                        ]
                        self.assertIs(type(refreshed_version), int)
                        self.assertEqual(refreshed_version, 7)
                with patch("r1999extractor.player_voice_cache.REFERENCE_DECODE_VERSION", 3):
                    new_policy = prepare_player_voice_candidates(
                        roles=("Hero",), data_directory=root
                    )
                with patch(
                    "r1999extractor.player_voice_cache.PLAYER_VOICE_CANDIDATE_CATALOG_VERSION", 8
                ):
                    new_catalog = prepare_player_voice_candidates(
                        roles=("Hero",), data_directory=root
                    )
                with (
                    patch(
                        "r1999extractor.player_voice_cache.CANDIDATE_ADMISSION_POLICY_VERSION", 4
                    ),
                    patch(f"{__name__}.CANDIDATE_ADMISSION_POLICY_VERSION", 4),
                ):
                    new_admission = prepare_player_voice_candidates(
                        roles=("Hero",), data_directory=root
                    )
                (output / "english-bank-index.json").write_text(
                    '{"rebuilt":true}', encoding="utf-8"
                )
                self.assertIsNone(
                    player_voice_cache(roles=("Hero",), data_directory=root).existing_manifest()
                )
                new_index = prepare_player_voice_candidates(roles=("Hero",), data_directory=root)
                self.assertNotEqual(first, new_policy)
                self.assertNotEqual(first, new_catalog)
                self.assertNotEqual(first, new_admission)
                self.assertNotEqual(first, new_index)

            manifest = json.loads(first.read_text(encoding="utf-8"))
            evidence = manifest[PLAYER_VOICE_CANDIDATES_FIELD]

        self.assertEqual(first, second)
        self.assertEqual(builds, [("Hero",)] * 6)
        portraits.assert_any_call(
            bundles.resolve(),
            {"hero.png"},
            (output / "portraits").resolve(),
            cache_key=story_digest,
        )
        self.assertEqual(len(manifest["voices"]), 1)
        self.assertEqual(evidence["story_index_sha256"], story_digest)
        self.assertEqual(evidence["reference_admission_policy"], "transcript-bound")
        self.assertEqual(
            evidence["variants"][0]["source_voice_ids"],
            ["play_a", "play_hero_7", "play_Z"],
        )
        self.assertEqual(
            evidence["variants"][0]["source_line_ids"],
            ["line:a", "line:source", "line:Z"],
        )
        self.assertEqual(evidence["variants"][0]["portrait_image_sha256"], "a" * 64)
        self.assertEqual(evidence["variants"][0]["candidate_origin"], "exact_bank_unrouted_media")

    def test_player_candidates_use_external_target_and_invalidate_both_indexes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "reverse1999"
            output.mkdir()
            target = root / "selected-story-index.jsonl"
            references = output / "narrator-index.jsonl"
            target.write_text(
                json.dumps({"record_type": "metadata", "revision": 1}) + "\n",
                encoding="utf-8",
            )
            target_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
            source_line = {
                "record_type": "line",
                "line_id": "playable-voice:3141:1314101:0",
                "speaker": "Centurion",
                "voice_character": "Centurion",
                "text": "Hello there welcome friend.",
                "text_sha256": hashlib.sha256(b"Hello there welcome friend.").hexdigest(),
                "source_audio_status": "available",
                "source_audio_id": "play_hero3141_mainvoc_1",
                "source_event": "play_hero3141_mainvoc_1",
                "source_bank": "hero3141_mainvoc.bnk",
                "source_media_ids": [42],
            }
            references.write_text(
                json.dumps({"record_type": "metadata", "revision": 1})
                + "\n"
                + json.dumps(source_line)
                + "\n",
                encoding="utf-8",
            )
            (output / "english-bank-index.json").write_text("{}", encoding="utf-8")
            builds = []

            def build(
                source,
                _banks,
                roles,
                destination,
                *,
                playable_speech_only=False,
                include_unlinked_bank_media=False,
                reuse_published_references=False,
                reference_index_cache=None,
                reference_admission_policy="transcript-bound",
            ):
                self.assertTrue(include_unlinked_bank_media)
                self.assertTrue(reuse_published_references)
                self.assertTrue(playable_speech_only)
                self.assertEqual(
                    reference_index_cache,
                    (
                        Path(source).with_suffix(".voices.json"),
                        hashlib.sha256(Path(source).read_bytes()).hexdigest(),
                    ),
                )
                lines, _digest = collect_story_voice_lines(source, roles)
                builds.append((Path(source), tuple(line.line_id for line in lines)))
                destination.mkdir(parents=True)
                reference = destination / "references" / "centurion.wav"
                reference.parent.mkdir()
                reference.write_bytes(b"voice")
                report = {
                    "schema": REPORT_SCHEMA,
                    "schema_version": REPORT_VERSION,
                    "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                    "reference_admission_policy": "transcript-bound",
                    "story_index": str(Path(source).resolve()),
                    "story_index_sha256": hashlib.sha256(Path(source).read_bytes()).hexdigest(),
                    "groups": [
                        {
                            "character": "Centurion",
                            "portrait": None,
                            "source_bank": "hero3141_mainvoc.bnk",
                            "recommended_media_ids_for_audition": [42],
                        }
                    ],
                    "candidates": [
                        {
                            "character": "Centurion",
                            "portrait": None,
                            "source_bank": "hero3141_mainvoc.bnk",
                            "media_id": 42,
                            "source_event_ids": [42],
                            "reference": "references/centurion.wav",
                            "reference_sha256": hashlib.sha256(b"voice").hexdigest(),
                            "source_lines": [source_line],
                            "metrics": {"duration_seconds": 3.0, "quality_score": 100},
                        }
                    ],
                }
                report_path = destination / "report.json"
                report_path.write_text(json.dumps(report), encoding="utf-8")
                return report_path, report

            with (
                patch(
                    "r1999extractor.bootstrap.build_story_voice_candidates",
                    side_effect=build,
                ),
                patch("r1999extractor.bootstrap.extract_story_portraits", return_value={}),
            ):
                first = prepare_player_voice_candidates(
                    roles=("Centurion",), data_directory=root, target_story_index=target
                )
                self.assertEqual(
                    first,
                    prepare_player_voice_candidates(
                        roles=("Centurion",), data_directory=root, target_story_index=target
                    ),
                )
                references.write_text(
                    json.dumps({"record_type": "metadata", "revision": 2})
                    + "\n"
                    + json.dumps(source_line)
                    + "\n",
                    encoding="utf-8",
                )
                changed_references = prepare_player_voice_candidates(
                    roles=("Centurion",), data_directory=root, target_story_index=target
                )
                target.write_text(
                    json.dumps({"record_type": "metadata", "revision": 2}) + "\n",
                    encoding="utf-8",
                )
                changed_target = prepare_player_voice_candidates(
                    roles=("Centurion",), data_directory=root, target_story_index=target
                )

            manifest = json.loads(first.read_text(encoding="utf-8"))
            self.assertEqual(
                manifest[PLAYER_VOICE_CANDIDATES_FIELD]["story_index_sha256"],
                target_sha256,
            )
            self.assertEqual(
                builds,
                [
                    (references.resolve(), ("playable-voice:3141:1314101:0",)),
                    (references.resolve(), ("playable-voice:3141:1314101:0",)),
                    (references.resolve(), ("playable-voice:3141:1314101:0",)),
                ],
            )
            self.assertNotEqual(first, changed_references)
            self.assertNotEqual(changed_references, changed_target)

    def test_player_candidates_reject_report_bound_to_wrong_reference_catalog(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "reverse1999"
            output.mkdir()
            (output / "story-index.jsonl").write_text("{}\n", encoding="utf-8")
            references = output / "narrator-index.jsonl"
            references.write_text("{}\n", encoding="utf-8")
            (output / "english-bank-index.json").write_text("{}", encoding="utf-8")

            def build(
                source,
                _banks,
                _roles,
                destination,
                *,
                playable_speech_only=False,
                include_unlinked_bank_media=False,
                reuse_published_references=False,
                reference_index_cache=None,
                reference_admission_policy="transcript-bound",
            ):
                self.assertTrue(include_unlinked_bank_media)
                self.assertTrue(reuse_published_references)
                self.assertTrue(playable_speech_only)
                destination.mkdir(parents=True)
                report = {
                    "schema": REPORT_SCHEMA,
                    "schema_version": REPORT_VERSION,
                    "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                    "reference_admission_policy": "transcript-bound",
                    "story_index": str(Path(source).resolve()),
                    "story_index_sha256": "0" * 64,
                    "groups": [],
                    "candidates": [],
                }
                report_path = destination / "report.json"
                report_path.write_text(json.dumps(report), encoding="utf-8")
                return report_path, report

            with patch("r1999extractor.bootstrap.build_story_voice_candidates", side_effect=build):
                with self.assertRaisesRegex(BootstrapError, "report story index changed"):
                    prepare_player_voice_candidates(roles=("Centurion",), data_directory=root)

    def test_player_candidates_reject_reference_catalog_changed_during_build(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "reverse1999"
            output.mkdir()
            (output / "story-index.jsonl").write_text("{}\n", encoding="utf-8")
            references = output / "narrator-index.jsonl"
            references.write_text("{}\n", encoding="utf-8")
            (output / "english-bank-index.json").write_text("{}", encoding="utf-8")

            def build(
                source,
                _banks,
                _roles,
                destination,
                *,
                playable_speech_only=False,
                include_unlinked_bank_media=False,
                reuse_published_references=False,
                reference_index_cache=None,
                reference_admission_policy="transcript-bound",
            ):
                self.assertTrue(include_unlinked_bank_media)
                self.assertTrue(reuse_published_references)
                self.assertTrue(playable_speech_only)
                Path(source).write_text('{"revision":2}\n', encoding="utf-8")
                destination.mkdir(parents=True)
                report = {
                    "schema": REPORT_SCHEMA,
                    "schema_version": REPORT_VERSION,
                    "admission_policy_version": CANDIDATE_ADMISSION_POLICY_VERSION,
                    "reference_admission_policy": "transcript-bound",
                    "story_index": str(Path(source).resolve()),
                    "story_index_sha256": hashlib.sha256(Path(source).read_bytes()).hexdigest(),
                    "groups": [],
                    "candidates": [],
                }
                report_path = destination / "report.json"
                report_path.write_text(json.dumps(report), encoding="utf-8")
                return report_path, report

            with patch("r1999extractor.bootstrap.build_story_voice_candidates", side_effect=build):
                with self.assertRaisesRegex(BootstrapError, "report story index changed"):
                    prepare_player_voice_candidates(roles=("Centurion",), data_directory=root)


if __name__ == "__main__":
    unittest.main()
