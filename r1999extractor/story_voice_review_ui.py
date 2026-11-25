"""Qt interface for checksum-bound Character Story reference review."""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt, QUrl
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QGridLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from r1999extractor.story_voice_evidence import (
    StoryVoiceEvidenceError,
    load_story_voice_evidence,
)
from r1999extractor.story_voice_review import (
    ReviewCandidate,
    StoryVoiceReviewError,
    load_review_session,
    record_review_decision,
)


class StoryVoiceReviewDialog(QDialog):
    """Review one immutable candidate report without changing its sources."""

    def __init__(
        self,
        report_path,
        review_path=None,
        evidence_path=None,
        portrait_directory=None,
        *,
        session_loader=load_review_session,
        decision_recorder=record_review_decision,
        evidence_loader=load_story_voice_evidence,
        player_factory=QMediaPlayer,
        audio_output_factory=QAudioOutput,
        parent=None,
    ):
        super().__init__(parent)
        self.report_path = Path(report_path).expanduser().resolve()
        self.review_path = None if review_path is None else Path(review_path).expanduser().resolve()
        self.portrait_directory = (
            None if portrait_directory is None else Path(portrait_directory).expanduser().resolve()
        )
        if self.portrait_directory is not None and not self.portrait_directory.is_dir():
            raise StoryVoiceReviewError(f"Portrait directory is missing: {self.portrait_directory}")
        self._session_loader = session_loader
        self._decision_recorder = decision_recorder
        self.session = self._session_loader(self.report_path, self.review_path)
        self.evidence_path, self.evidence = evidence_loader(self.report_path, evidence_path)
        self._visible_candidates: tuple[ReviewCandidate, ...] = ()
        self._playback_buffer = None
        self._playing_candidate_key = None
        self._heard_candidate_keys = set()
        self._portrait_snapshot = None
        self._ab_keys = {"A": None, "B": None}
        self._notes_candidate_key = None
        self._note_drafts = {}

        self.setWindowTitle("Character Story voice reference review")
        self.setMinimumSize(640, 480)
        self.resize(1180, 720)

        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Character, portrait, bank, media ID, or transcript")
        self.decision_filter = QComboBox()
        self.decision_filter.addItems(["All", "Pending", "Accepted", "Rejected", "Uncertain"])
        self.recommended_only = QCheckBox("Recommended first pass only")
        self.recommended_only.setChecked(True)
        self.evidence_filter = QComboBox()
        self.evidence_filter.addItems(
            ["All evidence", "Obvious reject", "Speaker outlier", "ASR mismatch", "Not analyzed"]
        )

        filters = QGridLayout()
        filters.addWidget(QLabel("Find"), 0, 0)
        filters.addWidget(self.search, 0, 1, 1, 3)
        filters.addWidget(QLabel("Decision"), 1, 0)
        filters.addWidget(self.decision_filter, 1, 1)
        filters.addWidget(self.evidence_filter, 1, 2, 1, 2)
        filters.addWidget(self.recommended_only, 2, 1, 1, 3)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            [
                "Decision",
                "Character",
                "Portrait",
                "Bank",
                "Media",
                "Duration",
                "Score / flags",
                "Transcript evidence",
            ]
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        for column in range(7):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)

        self.details = QLabel()
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.portrait_image = QLabel()
        self.portrait_image.setAccessibleName("Exact game portrait")
        self.portrait_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.portrait_image.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.notes = QLineEdit()
        self.notes.setPlaceholderText("Optional decision note")

        self.previous_pending = QPushButton("Previous pending")
        self.play = QPushButton("Play")
        self.stop = QPushButton("Stop playback")
        self.stop.setEnabled(False)
        self.accept = QPushButton("Accept")
        self.reject = QPushButton("Reject")
        self.uncertain = QPushButton("Uncertain")
        self.next_pending = QPushButton("Next pending")
        self.decision_reason = QLabel()
        self.decision_reason.setWordWrap(True)
        self.decision_reason.setAccessibleName("Character Story decision availability")
        actions = QGridLayout()
        for index, button in enumerate(
            (
                self.previous_pending,
                self.play,
                self.stop,
                self.accept,
                self.reject,
                self.uncertain,
                self.next_pending,
            )
        ):
            actions.addWidget(button, index // 4, index % 4)

        self.set_a = QPushButton("Set current as A")
        self.play_a = QPushButton("Play A")
        self.play_a.setEnabled(False)
        self.a_label = QLabel("A: not selected")
        self.a_label.setWordWrap(True)
        self.set_b = QPushButton("Set current as B")
        self.play_b = QPushButton("Play B")
        self.play_b.setEnabled(False)
        self.b_label = QLabel("B: not selected")
        self.b_label.setWordWrap(True)
        self.clear_ab = QPushButton("Clear A/B")
        self.clear_ab.setEnabled(False)
        self.clear_ab.setAccessibleName("Clear Character Story A/B comparison")
        compare = QGridLayout()
        compare.addWidget(self.set_a, 0, 0)
        compare.addWidget(self.play_a, 0, 1)
        compare.addWidget(self.a_label, 0, 2)
        compare.addWidget(self.set_b, 1, 0)
        compare.addWidget(self.play_b, 1, 1)
        compare.addWidget(self.b_label, 1, 2)
        compare.addWidget(self.clear_ab, 2, 0, 1, 2)

        self.status = QLabel()
        self.status.setWordWrap(True)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        content_layout.addWidget(self.summary)
        content_layout.addLayout(filters)
        content_layout.addWidget(self.table, 1)
        content_layout.addWidget(self.portrait_image)
        content_layout.addWidget(self.details)
        content_layout.addWidget(self.notes)
        content_layout.addWidget(self.decision_reason)
        content_layout.addLayout(actions)
        content_layout.addLayout(compare)
        content_layout.addWidget(self.status)
        content_layout.addStretch()
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll_area.setWidget(content)
        layout = QVBoxLayout(self)
        layout.addWidget(self.scroll_area)

        controls = (
            (self.search, "Search Character Story candidates", "Filter by identity or evidence"),
            (self.decision_filter, "Filter by decision", "Show candidates with one decision state"),
            (
                self.evidence_filter,
                "Filter by automatic evidence",
                "Show candidates matching one evidence category",
            ),
            (
                self.recommended_only,
                "Recommended candidates only",
                "Limit the table to recommended first-pass candidates",
            ),
            (self.table, "Character Story candidates", "Select one candidate to review"),
            (self.notes, "Decision note", "Optional note retained per candidate until saved"),
            (
                self.previous_pending,
                "Previous pending candidate",
                "Select the previous undecided candidate",
            ),
            (self.play, "Play selected candidate", "Play the checksum-verified selected reference"),
            (self.stop, "Stop candidate playback", "Stop the currently playing reference"),
            (
                self.accept,
                "Accept selected candidate",
                "Save an accept decision after complete playback",
            ),
            (
                self.reject,
                "Reject selected candidate",
                "Save a reject decision after complete playback",
            ),
            (
                self.uncertain,
                "Mark selected candidate uncertain",
                "Save an uncertain decision after complete playback",
            ),
            (self.next_pending, "Next pending candidate", "Select the next undecided candidate"),
            (
                self.set_a,
                "Set selected candidate as A",
                "Assign the selected candidate to comparison slot A",
            ),
            (self.play_a, "Play comparison candidate A", "Play the candidate assigned to slot A"),
            (
                self.set_b,
                "Set selected candidate as B",
                "Assign the selected candidate to comparison slot B",
            ),
            (self.play_b, "Play comparison candidate B", "Play the candidate assigned to slot B"),
            (
                self.clear_ab,
                "Clear Character Story A/B comparison",
                "Clear both comparison slots and stop playback",
            ),
        )
        for widget, name, description in controls:
            widget.setAccessibleName(name)
            widget.setAccessibleDescription(description)
        focus_order = tuple(widget for widget, _name, _description in controls)
        for current, following in zip(focus_order, focus_order[1:]):
            self.setTabOrder(current, following)

        self.audio_output = audio_output_factory(self)
        self.player = player_factory(self)
        self.player.setAudioOutput(self.audio_output)
        self.player.mediaStatusChanged.connect(self._media_status_changed)
        self.player.errorOccurred.connect(self._media_error)

        self.search.textChanged.connect(self.refresh)
        self.decision_filter.currentIndexChanged.connect(self.refresh)
        self.evidence_filter.currentIndexChanged.connect(self.refresh)
        self.recommended_only.toggled.connect(self.refresh)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.previous_pending.clicked.connect(lambda: self._move_pending(-1))
        self.next_pending.clicked.connect(lambda: self._move_pending(1))
        self.play.clicked.connect(self.play_selected)
        self.stop.clicked.connect(self.stop_playback)
        self.accept.clicked.connect(lambda: self.save_decision("accept"))
        self.reject.clicked.connect(lambda: self.save_decision("reject"))
        self.uncertain.clicked.connect(lambda: self.save_decision("uncertain"))
        self.set_a.clicked.connect(lambda: self._set_ab("A"))
        self.set_b.clicked.connect(lambda: self._set_ab("B"))
        self.play_a.clicked.connect(lambda: self._play_ab("A"))
        self.play_b.clicked.connect(lambda: self._play_ab("B"))
        self.clear_ab.clicked.connect(self._clear_ab)

        self._shortcuts = []
        self._add_shortcut("Space", self.play_selected)
        self._add_shortcut("Ctrl+Return", lambda: self.save_decision("accept"))
        self._add_shortcut("Ctrl+Backspace", lambda: self.save_decision("reject"))
        self._add_shortcut("Ctrl+Shift+Return", lambda: self.save_decision("uncertain"))
        self._add_shortcut("Alt+Left", lambda: self._move_pending(-1))
        self._add_shortcut("Alt+Right", lambda: self._move_pending(1))

        self.refresh()

    def _add_shortcut(self, sequence, callback):
        shortcut = QShortcut(QKeySequence(sequence), self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(callback)
        self._shortcuts.append(shortcut)

    def _candidate_decision(self, candidate):
        return self.session.decisions.get(candidate.key, {}).get("decision")

    def _candidate_by_key(self, key):
        return next((item for item in self.session.candidates if item.key == key), None)

    def _candidate_evidence(self, candidate):
        return self.evidence.get(candidate.key, {})

    def _evidence_summary(self, candidate):
        evidence = self._candidate_evidence(candidate)
        if not evidence:
            return "not analyzed"
        content = evidence.get("content", {})
        speaker = evidence.get("speaker", {})
        asr = evidence.get("asr", {})
        values = [str(content.get("classification") or "uncertain")]
        if content.get("obvious_rejection_candidate") is True:
            values.append("OBVIOUS REJECT")
        group = speaker.get("group_similarity", {})
        if group.get("outlier_risk") is True:
            values.append("SPEAKER OUTLIER")
        if asr.get("status") == "complete":
            values.append(f"ASR {float(asr.get('best_similarity', 0.0)):.2f}")
        return "; ".join(values)

    def _selected_candidate(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self._visible_candidates):
            return None
        return self._visible_candidates[row]

    def refresh(self, *_arguments, selected_key=None):
        if selected_key is None:
            selected = self._selected_candidate()
            selected_key = None if selected is None else selected.key
        query = self.search.text().strip().casefold()
        decision_filter = self.decision_filter.currentText()
        evidence_filter = self.evidence_filter.currentText()

        def included(candidate):
            decision = self._candidate_decision(candidate)
            if self.recommended_only.isChecked() and not candidate.recommended:
                return False
            if decision_filter == "Pending" and decision is not None:
                return False
            if decision_filter == "Accepted" and decision != "accept":
                return False
            if decision_filter == "Rejected" and decision != "reject":
                return False
            if decision_filter == "Uncertain" and decision != "uncertain":
                return False
            evidence = self._candidate_evidence(candidate)
            content = evidence.get("content", {})
            speaker = evidence.get("speaker", {})
            asr = evidence.get("asr", {})
            if (
                evidence_filter == "Obvious reject"
                and content.get("obvious_rejection_candidate") is not True
            ):
                return False
            if (
                evidence_filter == "Speaker outlier"
                and speaker.get("group_similarity", {}).get("outlier_risk") is not True
            ):
                return False
            if evidence_filter == "ASR mismatch" and not (
                asr.get("status") == "complete" and float(asr.get("best_similarity", 0.0)) < 0.58
            ):
                return False
            if evidence_filter == "Not analyzed" and evidence:
                return False
            searchable = " ".join(
                (
                    candidate.character,
                    candidate.portrait or "",
                    candidate.source_bank,
                    str(candidate.media_id),
                    *candidate.transcripts,
                )
            ).casefold()
            return not query or query in searchable

        def priority(candidate):
            evidence = self._candidate_evidence(candidate)
            obvious = evidence.get("content", {}).get("obvious_rejection_candidate") is True
            outlier = (
                evidence.get("speaker", {}).get("group_similarity", {}).get("outlier_risk") is True
            )
            return (not obvious, not outlier, not candidate.recommended)

        self._visible_candidates = tuple(
            sorted(
                (candidate for candidate in self.session.candidates if included(candidate)),
                key=priority,
            )
        )
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(self._visible_candidates))
            selected_row = -1
            for row, candidate in enumerate(self._visible_candidates):
                decision = self._candidate_decision(candidate) or "pending"
                flags = ", ".join(candidate.technical_flags) or "pass"
                values = (
                    decision,
                    candidate.character,
                    candidate.portrait or "-",
                    candidate.source_bank,
                    str(candidate.media_id),
                    (
                        "-"
                        if candidate.duration_seconds is None
                        else f"{candidate.duration_seconds:.2f}s"
                    ),
                    (
                        f"{candidate.quality_score if candidate.quality_score is not None else '-'} / "
                        f"{flags}; {self._evidence_summary(candidate)}"
                    ),
                    " | ".join(candidate.transcripts),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, candidate.key)
                    self.table.setItem(row, column, item)
                if candidate.key == selected_key:
                    selected_row = row
            if selected_row < 0 and self._visible_candidates:
                selected_row = 0
            if selected_row >= 0:
                self.table.setCurrentCell(selected_row, 0)
        finally:
            self.table.blockSignals(False)
        self.table.setMaximumHeight(
            self.table.horizontalHeader().sizeHint().height()
            + self.table.verticalHeader().length()
            + self.table.horizontalScrollBar().sizeHint().height()
            + 2 * self.table.frameWidth()
        )
        self.summary.setText(
            f"Candidates: {len(self.session.candidates)} | Decisions: "
            f"{len(self.session.decisions)} | Pending: {self.session.pending_count} | "
            f"Invalidated evidence: {len(self.session.invalidated_decisions)} | "
            f"Automatic evidence: {len(self.evidence)} | "
            f"Visible: {len(self._visible_candidates)}"
        )
        self._selection_changed()

    def _selection_changed(self):
        previous_note = self._preserve_note_draft()
        candidate = self._selected_candidate()
        enabled = candidate is not None
        for button in (
            self.play,
            self.set_a,
            self.set_b,
        ):
            button.setEnabled(enabled)
        decision_enabled = bool(
            candidate is not None and candidate.key in self._heard_candidate_keys
        )
        reason = (
            "Decision ready: this candidate played completely."
            if decision_enabled
            else "Decision locked: play this candidate completely before choosing."
        )
        self.decision_reason.setText(reason)
        for button, action in (
            (self.accept, "Accept this candidate"),
            (self.reject, "Reject this candidate"),
            (self.uncertain, "Mark this candidate uncertain"),
        ):
            button.setEnabled(decision_enabled)
            button.setAccessibleDescription(
                action if decision_enabled else f"Unavailable. {reason}"
            )
        self.previous_pending.setEnabled(self.session.pending_count > 0)
        self.next_pending.setEnabled(self.session.pending_count > 0)
        self.portrait_image.setVisible(candidate is not None)
        if candidate is None:
            self._notes_candidate_key = None
            self._portrait_snapshot = None
            self.portrait_image.clear()
            self.details.setText("No candidate matches the active filter.")
            self.notes.clear()
            return
        decision = self.session.decisions.get(candidate.key, {})
        self._show_portrait(candidate)
        self.notes.setText(
            self._note_drafts[candidate.key]
            if candidate.key in self._note_drafts
            else decision.get("notes", "")
        )
        self._notes_candidate_key = candidate.key
        if previous_note is not None and previous_note.key != candidate.key:
            self.status.setText(
                f"Draft note kept for {previous_note.character} / media {previous_note.media_id}."
            )
        lines = ", ".join(value for value in candidate.line_ids if value) or "not recorded"
        context_parts = []
        for title, (previous, following) in zip(
            candidate.collection_titles, candidate.contexts, strict=True
        ):
            context_parts.append(
                f"{title or 'Untitled story'}: before={previous or '-'}; after={following or '-'}"
            )
        coverage = (
            "not recorded in this report"
            if candidate.affected_character_line_count is None
            else (
                f"{candidate.affected_character_line_count} missing-source lines for the character; "
                f"{candidate.affected_portrait_line_count} for this exact portrait"
            )
        )
        evidence = self._candidate_evidence(candidate)
        automatic = "not analyzed"
        if evidence:
            asr = evidence["asr"]
            content = evidence["content"]
            speaker = evidence["speaker"]
            automatic = (
                f"classification={content.get('classification')}; "
                f"reasons={', '.join(content.get('reasons', [])) or 'none'}; "
                f"ASR={asr.get('transcript', asr.get('status'))!r}; "
                f"WER={asr.get('best_word_error_rate', '-')}; "
                f"speaker_count={speaker.get('speaker_count_estimate', speaker.get('status'))}; "
                f"group={speaker.get('group_similarity', {}) or 'not available'}"
            )
        self.details.setText(
            f"Character: {candidate.character} | Portrait: {candidate.portrait or '-'} | "
            f"Bank: {candidate.source_bank} | Media: {candidate.media_id} | "
            f"Origin: {candidate.candidate_origin} | "
            f"Events: {', '.join(map(str, candidate.source_event_ids)) or '-'} | "
            f"Source evidence lines: {len(candidate.transcripts)} ({lines})\n"
            f"Transcript: {' | '.join(candidate.transcripts) or 'unrouted media; listen manually'}\n"
            f"Context: {' | '.join(context_parts) or 'not recorded in this report'}\n"
            f"Potential coverage: {coverage}\n"
            f"Automatic advisory evidence: {automatic}\n"
            f"Technical: {'pass' if candidate.technical_pass else 'needs attention'}; "
            f"flags: {', '.join(candidate.technical_flags) or 'none'}; "
            f"transcript conflict: {'yes' if candidate.transcript_conflict else 'no'}; "
            f"recommended: {'yes' if candidate.recommended else 'no'}"
        )

    def _preserve_note_draft(self):
        key = self._notes_candidate_key
        if key is None:
            return None
        candidate = self._candidate_by_key(key)
        if candidate is None:
            return None
        persisted = self.session.decisions.get(key, {}).get("notes", "")
        current = self.notes.text()
        if current == persisted:
            self._note_drafts.pop(key, None)
            return None
        self._note_drafts[key] = current
        return candidate

    def _portrait_payload(self, candidate):
        if self.portrait_directory is None or not candidate.portrait:
            return None
        portrait = candidate.portrait
        if "\\" in portrait or Path(portrait).name != portrait:
            raise StoryVoiceReviewError("Portrait identity is not a safe filename")
        path = (self.portrait_directory / portrait).resolve()
        try:
            path.relative_to(self.portrait_directory)
        except ValueError as error:
            raise StoryVoiceReviewError("Portrait image leaves its root") from error
        if not path.exists():
            return None
        if not path.is_file():
            raise StoryVoiceReviewError(f"Portrait image is not a file: {path}")
        try:
            payload = path.read_bytes()
        except OSError as error:
            raise StoryVoiceReviewError(f"Unable to read portrait image {path}: {error}") from error
        return payload, hashlib.sha256(payload).hexdigest()

    def _show_portrait(self, candidate):
        try:
            snapshot = self._portrait_payload(candidate)
        except StoryVoiceReviewError as error:
            self._portrait_snapshot = None
            self.portrait_image.setPixmap(QPixmap())
            self.portrait_image.setText(f"Portrait blocked: {error}")
            return
        if snapshot is None:
            self._portrait_snapshot = None
            self.portrait_image.setPixmap(QPixmap())
            self.portrait_image.setText("Exact game portrait is not installed")
            return
        payload, digest = snapshot
        pixmap = QPixmap()
        if not pixmap.loadFromData(payload, "PNG"):
            self._portrait_snapshot = None
            self.portrait_image.setPixmap(QPixmap())
            self.portrait_image.setText("Portrait blocked: invalid PNG")
            return
        self._portrait_snapshot = (candidate.key, digest)
        self.portrait_image.setText("")
        self.portrait_image.setPixmap(
            pixmap.scaled(
                204,
                180,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        self.portrait_image.setToolTip(f"SHA-256 {digest}")

    def _portrait_is_unchanged(self, candidate):
        if self._portrait_snapshot is None:
            return True
        key, digest = self._portrait_snapshot
        if key != candidate.key:
            return False
        snapshot = self._portrait_payload(candidate)
        return snapshot is not None and snapshot[1] == digest

    def _move_pending(self, offset):
        pending = [
            candidate
            for candidate in self._visible_candidates
            if self._candidate_decision(candidate) is None
        ]
        if not pending:
            self.status.setText("No pending candidate matches the active filter.")
            return
        current = self._selected_candidate()
        try:
            index = pending.index(current)
        except ValueError:
            index = -1 if offset > 0 else 0
        target = pending[(index + offset) % len(pending)]
        row = self._visible_candidates.index(target)
        self.table.setCurrentCell(row, 0)
        self.table.scrollToItem(self.table.item(row, 0))

    def _read_verified_audio(self, candidate):
        try:
            audio_bytes = candidate.reference.read_bytes()
        except OSError as error:
            raise StoryVoiceReviewError(
                f"Unable to read candidate reference {candidate.reference}: {error}"
            ) from error
        if hashlib.sha256(audio_bytes).hexdigest() != candidate.reference_sha256:
            raise StoryVoiceReviewError("Candidate reference checksum changed before playback")
        return audio_bytes

    def _play_candidate(self, candidate):
        try:
            audio_bytes = self._read_verified_audio(candidate)
        except StoryVoiceReviewError as error:
            self.status.setText(f"PLAYBACK BLOCKED: {error}")
            return
        self.stop_playback(clear_status=False)
        playback = QBuffer(self)
        playback.setData(QByteArray(audio_bytes))
        if not playback.open(QIODevice.OpenModeFlag.ReadOnly):
            playback.deleteLater()
            self.status.setText("PLAYBACK BLOCKED: unable to open immutable audio buffer")
            return
        self._playback_buffer = playback
        self._playing_candidate_key = candidate.key
        self.stop.setEnabled(True)
        self.player.setSourceDevice(playback, QUrl("r1999-story-reference.wav"))
        self.player.play()
        self.status.setText(
            f"PLAYING {candidate.character} / media {candidate.media_id} / "
            f"SHA-256 {candidate.reference_sha256[:12]}..."
        )
        self._selection_changed()

    def play_selected(self):
        candidate = self._selected_candidate()
        if candidate is not None:
            self._play_candidate(candidate)

    def stop_playback(self, *, clear_status=True):
        self.player.stop()
        self.stop.setEnabled(False)
        self._playing_candidate_key = None
        playback = self._playback_buffer
        self._playback_buffer = None
        if playback is not None:
            self.player.setSource(QUrl())
            playback.close()
            playback.deleteLater()
        if clear_status:
            self.status.setText("Playback stopped.")

    def save_decision(self, decision):
        candidate = self._selected_candidate()
        if candidate is None:
            return
        if candidate.key not in self._heard_candidate_keys:
            self.status.setText(
                "DECISION NOT SAVED: play this candidate completely before choosing."
            )
            return
        try:
            portrait_unchanged = self._portrait_is_unchanged(candidate)
        except StoryVoiceReviewError as error:
            self.status.setText(f"DECISION NOT SAVED: {error}")
            return
        if not portrait_unchanged:
            self.status.setText("DECISION NOT SAVED: portrait changed after display")
            return
        try:
            self.session = self._decision_recorder(
                self.report_path,
                candidate.key,
                decision,
                notes=self.notes.text(),
                review_path=self.review_path,
            )
        except StoryVoiceReviewError as error:
            self.status.setText(f"DECISION NOT SAVED: {error}")
            return
        self.status.setText(
            f"SAVED {decision.upper()}: {candidate.character} / media {candidate.media_id}."
        )
        self._note_drafts.pop(candidate.key, None)
        self.refresh(selected_key=candidate.key)

    def _set_ab(self, slot):
        candidate = self._selected_candidate()
        if candidate is None:
            return
        other_slot = "B" if slot == "A" else "A"
        other = self._candidate_by_key(self._ab_keys[other_slot])
        if other is not None and other.key == candidate.key:
            self.status.setText("A/B comparison blocked: choose two different candidates.")
            return
        if other is not None and other.character != candidate.character:
            self.status.setText(
                "A/B comparison blocked: both candidates must belong to the same character."
            )
            return
        self._ab_keys[slot] = candidate.key
        label = self.a_label if slot == "A" else self.b_label
        label.setText(f"{slot}: {candidate.character} / {candidate.media_id}")
        self._update_ab_controls()

    def _update_ab_controls(self):
        self.play_a.setEnabled(self._ab_keys["A"] is not None)
        self.play_b.setEnabled(self._ab_keys["B"] is not None)
        self.clear_ab.setEnabled(any(self._ab_keys.values()))

    def _clear_ab(self):
        self.stop_playback(clear_status=False)
        self._ab_keys = {"A": None, "B": None}
        self.a_label.setText("A: not selected")
        self.b_label.setText("B: not selected")
        self._update_ab_controls()
        self.status.setText("A/B comparison cleared.")

    def _ab_is_valid(self):
        first = self._candidate_by_key(self._ab_keys["A"])
        second = self._candidate_by_key(self._ab_keys["B"])
        return (
            first is None
            or second is None
            or (first.key != second.key and first.character == second.character)
        )

    def _play_ab(self, slot):
        if not self._ab_is_valid():
            self.status.setText(
                "A/B comparison blocked: choose different candidates for one character."
            )
            return
        candidate = self._candidate_by_key(self._ab_keys[slot])
        if candidate is None:
            self.status.setText(f"A/B slot {slot} has no candidate.")
            return
        self._play_candidate(candidate)

    def _media_error(self, _error, message):
        self._playing_candidate_key = None
        self.stop.setEnabled(False)
        self.status.setText(f"PLAYBACK ERROR: {message}")

    def _media_status_changed(self, status):
        if status != QMediaPlayer.MediaStatus.EndOfMedia or self._playing_candidate_key is None:
            return
        candidate_key = self._playing_candidate_key
        self._playing_candidate_key = None
        self.stop.setEnabled(False)
        self._heard_candidate_keys.add(candidate_key)
        candidate = self._candidate_by_key(candidate_key)
        if candidate is not None:
            self.status.setText(
                f"HEARD COMPLETELY: {candidate.character} / media {candidate.media_id}."
            )
        self._selection_changed()

    def closeEvent(self, event):
        self.stop_playback(clear_status=False)
        event.accept()


def create_parser():
    parser = argparse.ArgumentParser(
        description="Review checksum-bound Character Story voice candidates in Qt"
    )
    parser.add_argument("report", type=Path)
    parser.add_argument("--review", type=Path)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--portrait-directory", type=Path)
    return parser


def main(arguments=None):
    options = create_parser().parse_args(arguments)
    application = QApplication.instance() or QApplication(sys.argv[:1])
    try:
        dialog = StoryVoiceReviewDialog(
            options.report,
            options.review,
            options.evidence,
            portrait_directory=options.portrait_directory,
        )
    except (StoryVoiceEvidenceError, StoryVoiceReviewError) as error:
        QMessageBox.critical(None, "Character Story voice review", str(error))
        return 1
    dialog.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
