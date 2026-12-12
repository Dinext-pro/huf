# Copyright (c) 2026, Huf and Contributors
# For license information, please see license.txt

import base64
import unittest
from unittest.mock import patch

import frappe

from huf.ai.meetings import meeting_api, meeting_recording

# 1x1 transparent-ish tiny payload used as a stand-in for audio bytes; the
# validation under test cares about extension/size, not real audio content.
TINY_AUDIO_B64 = base64.b64encode(b"fake-audio-bytes").decode("ascii")


class TestMeetingRecording(unittest.TestCase):
    def setUp(self):
        frappe.set_user("Administrator")
        self._meetings = []
        self.meeting = self._create_meeting()
        meeting_api.start_recording(self.meeting)
        enqueue = patch("frappe.enqueue")
        self.enqueue = enqueue.start()
        self.addCleanup(enqueue.stop)

    def _create_meeting(self):
        name = meeting_api.create_meeting()["meeting_name"]
        self._meetings.append(name)
        return name

    def tearDown(self):
        frappe.set_user("Administrator")
        for name in self._meetings:
            try:
                frappe.delete_doc("Meeting", name, ignore_permissions=True, force=True)
            except Exception:
                pass
        frappe.db.commit()

    def _upload(self, meeting=None, **kwargs):
        return meeting_recording.upload_chunk(
            meeting=meeting or self.meeting,
            sequence=kwargs.pop("sequence", 0),
            client_started_at=kwargs.pop("client_started_at", None),
            duration_seconds=kwargs.pop("duration_seconds", 30),
            audio_b64=kwargs.pop("audio_b64", TINY_AUDIO_B64),
            **kwargs,
        )

    def test_upload_chunk_creates_row_and_increments_count(self):
        result = self._upload(sequence=0)

        self.assertEqual(result["upload_status"], "Uploaded")
        self.assertEqual(result["chunk_count"], 1)

        chunk = frappe.get_doc("Meeting Recording Chunk", result["chunk_name"])
        self.assertEqual(chunk.meeting, self.meeting)
        self.assertEqual(chunk.sequence, 0)
        self.assertEqual(chunk.upload_status, "Uploaded")

        meeting_doc = frappe.get_doc("Meeting", self.meeting)
        self.assertEqual(meeting_doc.chunk_count, 1)

    def test_upload_chunk_count_increments_across_multiple_chunks(self):
        self._upload(sequence=0)
        self._upload(sequence=1)
        result = self._upload(sequence=2)

        self.assertEqual(result["chunk_count"], 3)

    def test_upload_chunk_requires_exactly_one_source(self):
        with self.assertRaises(frappe.ValidationError):
            self._upload(audio_b64=None, file=None)

    def test_upload_chunk_rejects_when_both_sources_given(self):
        with self.assertRaises(frappe.ValidationError):
            self._upload(audio_b64=TINY_AUDIO_B64, file="some-file")

    def test_upload_chunk_requires_sequence(self):
        with self.assertRaises(frappe.ValidationError):
            self._upload(sequence=None)

    def test_upload_chunk_rejects_a_completed_meeting(self):
        frappe.db.set_value("Meeting", self.meeting, "status", "Completed")
        with self.assertRaises(frappe.ValidationError):
            self._upload()

    def test_upload_chunk_rejects_a_meeting_that_has_not_started(self):
        draft = self._create_meeting()
        with self.assertRaises(frappe.ValidationError):
            self._upload(meeting=draft)
        self.enqueue.assert_not_called()
        self.assertFalse(frappe.db.exists("Meeting Recording Chunk", {"meeting": draft}))

    def test_final_chunk_is_ingested_after_stop(self):
        meeting_api.stop_recording(self.meeting)
        result = self._upload(sequence=0)
        self.assertEqual(result["upload_status"], "Uploaded")
        self.assertEqual(result["chunk_count"], 1)
        self.enqueue.assert_any_call(
            "huf.ai.meetings.meeting_transcription.transcribe_meeting_chunk",
            queue="default",
            chunk_name=result["chunk_name"],
        )
        self.enqueue.assert_any_call(
            "huf.ai.meetings.meeting_transcription._maybe_finalize_meeting",
            queue="default",
            meeting_name=self.meeting,
        )

    def test_upload_chunk_rejects_oversized_payload(self):
        from huf.ai import audio_service

        oversized = base64.b64encode(b"0" * (audio_service.MAX_AUDIO_FILE_SIZE + 1)).decode("ascii")
        with self.assertRaises(frappe.ValidationError):
            self._upload(sequence=0, audio_b64=oversized)


if __name__ == "__main__":
    unittest.main()
