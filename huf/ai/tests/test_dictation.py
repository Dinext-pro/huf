import base64
import io
import json
import os
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
import requests

from huf.ai import audio_service
from huf.ai.voice import dictation


def wav_data(seconds=1):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x01" * (16000 * seconds))
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def response(payload=None, *results):
    return SimpleNamespace(
        status_code=200,
        json=lambda: payload,
        iter_lines=lambda: iter(json.dumps(result).encode() for result in results),
        close=Mock(),
    )


class TestDictation(unittest.TestCase):
    def setUp(self):
        flags = patch.object(frappe, "flags", SimpleNamespace(mute_messages=True))
        self.addCleanup(flags.stop)
        flags.start()
        for module in (audio_service, dictation):
            translate = patch.object(module, "_", side_effect=lambda text: text)
            self.addCleanup(translate.stop)
            translate.start()
        self.agent = SimpleNamespace(provider="ChatProvider", stt_model="yandex-speechkit/general")
        docs = {
            ("Agent", "Raven Agent"): self.agent,
            ("AI Model", self.agent.stt_model): SimpleNamespace(
                provider="SpeechProvider", model_name=self.agent.stt_model
            ),
            ("AI Provider", "SpeechProvider"): frappe._dict(
                provider_name="SpeechProvider",
                api_base_url="https://stt.api.cloud.yandex.net",
                get_password=lambda field: "speech-key",
            ),
        }
        self.docs = docs
        doc_patch = patch.object(frappe, "get_doc", side_effect=lambda *key: docs[key])
        self.addCleanup(doc_patch.stop)
        doc_patch.start()
        config = patch.object(frappe, "conf", {"yandex_speechkit_folder_id": "folder-test"})
        self.addCleanup(config.stop)
        config.start()

    def dictate(self, filename="dictation.wav", data=None):
        return audio_service.transcribe_dictation(
            "Raven Agent", filename, data if data is not None else wav_data(), "ru"
        )

    def test_speechkit_transcribes_only_final_segments_using_agent_stt_provider(self):
        result = response(
            None,
            {"result": {"partial": {"alternatives": [{"text": "unused"}]}}},
            {"result": {"audioCursors": {"finalIndex": "0"},
                        "final": {"alternatives": [{"text": "hello"}]}}},
            {"result": {"finalRefinement": {"finalIndex": "0",
                                            "normalizedText": {"alternatives": [{"text": "Hello."}]}}}},
        )
        with patch.object(requests.Session, "request", side_effect=[
            response({"id": "operation1", "done": False}),
            response({"id": "operation1", "done": True}),
            result,
        ]) as request:
            self.assertEqual(self.dictate(), {"text": "Hello."})
        self.assertEqual(request.call_args_list[0].args, (
            "POST", "https://stt.api.cloud.yandex.net/stt/v3/recognizeFileAsync"
        ))
        options = request.call_args_list[0].kwargs
        self.assertEqual(options["headers"]["Authorization"], "Api-Key speech-key")
        self.assertEqual(options["headers"]["x-folder-id"], "folder-test")
        self.assertFalse(options["allow_redirects"])
        self.assertEqual(options["json"]["content"], wav_data())
        self.assertEqual(request.call_args_list[-1].kwargs["params"], {"operation_id": "operation1"})
        result.close.assert_called_once()

    def test_invalid_audio_is_rejected_before_any_provider_request(self):
        with patch.object(requests.Session, "request") as request:
            for filename, data in (
                ("sample.webm", wav_data()),
                ("sample.wav", "***"),
                ("sample.wav", "YWJj"),
                ("sample.wav", wav_data(31)),
            ):
                with self.subTest(filename=filename, size=len(data)), self.assertRaises(frappe.ValidationError):
                    self.dictate(filename, data)
        request.assert_not_called()

    def test_speechkit_reports_silence(self):
        with patch.object(requests.Session, "request", side_effect=[
            response({"id": "operation1", "done": True}), response()
        ]):
            self.assertEqual(self.dictate(), {"text": ""})

    def test_speechkit_rejects_wrong_configured_endpoint(self):
        self.docs[("AI Provider", "SpeechProvider")].api_base_url = "https://example.com"
        with patch.object(requests.Session, "request") as request:
            with self.assertRaises(frappe.ValidationError):
                self.dictate()
        request.assert_not_called()

    def test_speechkit_timeout_and_provider_error_are_sanitized(self):
        for failure in (requests.Timeout("private credential"), SimpleNamespace(status_code=403, close=Mock())):
            with self.subTest(failure=type(failure).__name__):
                request_options = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                with patch.object(requests.Session, "request", **request_options):
                    with self.assertRaises(frappe.ValidationError) as error:
                        self.dictate()
                self.assertNotIn("private", str(error.exception))

    def test_other_stt_uses_huf_dispatch_and_private_file_is_removed_after_error(self):
        model = self.docs[("AI Model", self.agent.stt_model)]
        model.model_name = "openai/whisper-1"
        paths = []

        def fail(**kwargs):
            path = kwargs["file_path"]
            paths.append(path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertEqual(kwargs["normalized_model"], "openai/whisper-1")
            return {"success": False, "error": "private credentials"}

        with patch.object(audio_service, "_call_stt_provider", side_effect=fail):
            with self.assertRaises(frappe.ValidationError) as error:
                self.dictate()
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(len(paths), 1)
        self.assertFalse(os.path.exists(paths[0]))


    def test_other_stt_private_file_is_removed_after_success(self):
        self.docs[("AI Model", self.agent.stt_model)].model_name = "openai/whisper-1"

        def transcribe(**kwargs):
            self.assertTrue(os.path.isfile(kwargs["file_path"]))
            return " Spoken text. "

        with patch.object(audio_service, "_call_stt_provider", side_effect=transcribe) as dispatch:
            self.assertEqual(self.dictate(), {"text": "Spoken text."})
        self.assertFalse(os.path.exists(dispatch.call_args.kwargs["file_path"]))

    def test_speechkit_polling_stops_at_deadline(self):
        with (
            patch.object(requests.Session, "request", return_value=response({"id": "operation1"})) as request,
            patch.object(audio_service.speechkit, "monotonic", side_effect=[0, 0, 1, 20]),
            patch.object(audio_service.speechkit, "sleep"),
            self.assertRaisesRegex(frappe.ValidationError, "took too long"),
        ):
            self.dictate()
        self.assertEqual(request.call_count, 1)
