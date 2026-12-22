import unittest

from r1999extractor.effect_captions import matched_story_cue


def cue(event, start=0.0, bank="new_story"):
    return {
        "source_event": event,
        "source_bank": bank,
        "source_audio_id": "314159",
        "audio_kind": "other_audio",
        "localized_parameter_2": start,
    }


def caption(text, *events, **overrides):
    return {
        "text": text,
        "kind": "narration",
        "speaker": "Narrator",
        "speakable": True,
        "source_audio_status": "absent",
        "story_audio_cues": list(events),
        **overrides,
    }


class EffectCaptionTests(unittest.TestCase):
    def test_selects_the_named_effect_among_ambient_cues(self):
        radio = cue("play_plotsfx_chap5_radio_electromagnetic_wave")
        row = caption(
            "... Bzz ... Bzzzt ...",
            cue("play_chap14_air_amb_lp"),
            radio,
            cue("play_chap13_listening_noise"),
        )
        self.assertIs(matched_story_cue(row), radio)
        for text in ("A crackle of static comes through at her ear.", "Bzz. Hello?", "Beep!"):
            self.assertIsNone(matched_story_cue({**row, "text": text}))

    def test_new_events_match_by_family_without_asset_ids(self):
        for text, event in (
            ("BZZ—bzzzt…", "play_future_radio_static_7"),
            ("*beep-beep*", "play_next_communicator_connect"),
            ('"Knock, knock, knock ..."', "play_house_knockdoor"),
            ("*knock* *knock*", "play_visitor_knocking_wall"),
            ("*click*", "play_next_press_switch"),
            ("*ding-dong*", "play_hotel_doorbell"),
            ("*ring—ring*", "play_phone_ringing"),
            ("Drip.", "play_water_drip"),
            ("Clap! Clap!", "play_theater_applause"),
        ):
            with self.subTest(text=text):
                effect = cue(event)
                self.assertIs(matched_story_cue(caption(text, effect)), effect)

    def test_presence_of_audio_does_not_identify_its_subject(self):
        for event in ("play_wind", "play_beep_loop", "play_music_beep", "stop_beep", "play_beeper"):
            self.assertIsNone(matched_story_cue(caption("Beep!", cue(event))))
        self.assertIsNone(matched_story_cue(caption("... Bzz ... Bzzzt ...")))
        self.assertIsNone(matched_story_cue(caption("...", cue("play_knock"))))

    def test_never_suppress_a_voice(self):
        row = caption("Knock!", cue("play_knock"))
        for override in (
            {"speaker": "Collector"},
            {"kind": "dialogue"},
            {"source_voice_spec": "a|b"},
            {"source_voice_id": "999"},
            {"source_audio_status": "available"},
            {"story_audio_cues": [cue("play_knock"), cue("play_plotvoc_line", bank="plotvoc_1")]},
        ):
            self.assertIsNone(matched_story_cue({**row, **override}))

    def test_repeated_plays_wait_for_last_start_but_distinct_matches_are_ambiguous(self):
        late = cue("play_line_busy", 1.2)
        early = cue("play_line_busy")
        self.assertIs(matched_story_cue(caption("Beep beep", late, early)), late)
        self.assertIsNone(matched_story_cue(caption("Beep beep", early, cue("play_beep"))))
        self.assertIsNone(
            matched_story_cue(caption("Beep beep", early, cue("play_line_busy", None)))
        )

    def test_incomplete_matched_cues_cannot_suppress_a_line(self):
        for field in ("source_audio_id", "source_bank", "source_event", "localized_parameter_2"):
            effect = cue("play_radio_static")
            del effect[field]
            with self.subTest(field=field):
                self.assertIsNone(matched_story_cue(caption("Bzz...", effect)))
