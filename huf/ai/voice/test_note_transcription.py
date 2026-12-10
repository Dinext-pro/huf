import base64
import io
import os
import shutil
import subprocess
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import requests

from huf.ai import audio_service
from huf.ai.tests.test_dictation import response
from huf.ai.voice import note_transcription

_FFMPEG = note_transcription._ffmpeg_executable()


def copy_normalized(command, **options):
	shutil.copyfile(command[command.index("-i") + 1], command[-1])


def wav_audio(seconds, *, channels=1, sample_rate=16000):
	buffer = io.BytesIO()
	with wave.open(buffer, "wb") as recording:
		recording.setparams((channels, 2, sample_rate, 0, "NONE", "not compressed"))
		recording.writeframes(b"\x01\x01" * (sample_rate * channels * seconds))
	return buffer.getvalue()


def speechkit_result():
	return response(
		None,
		{"result": {"audioCursors": {"finalIndex": "0"}, "final": {"alternatives": [{"text": " Hello. "}]}}},
	)


class TestNoteTranscription(unittest.TestCase):
	def setUp(self):
		self.docs = {
			("Agent", "Raven Agent"): SimpleNamespace(
				provider="Chat Provider", stt_model="Recognition Model"
			),
			("AI Model", "Recognition Model"): SimpleNamespace(
				provider="Speech Provider", model_name="yandex-speechkit/general"
			),
			("AI Provider", "Speech Provider"): SimpleNamespace(
				provider_name="Speech Provider",
				api_base_url="https://stt.api.cloud.yandex.net",
				get_password=lambda field: "speech-key",
			),
		}
		for target, name, options in (
			(frappe, "flags", {"new": SimpleNamespace(mute_messages=True)}),
			(frappe, "get_doc", {"side_effect": lambda *key: self.docs[key]}),
			(frappe, "conf", {"new": {"yandex_speechkit_folder_id": "folder-test"}}),
			(note_transcription, "_", {"side_effect": lambda text: text}),
			(note_transcription, "_ffmpeg_executable", {"return_value": _FFMPEG or "/usr/bin/ffmpeg"}),
		):
			patcher = patch.object(target, name, **options)
			self.addCleanup(patcher.stop)
			patcher.start()

	def transcribe(self, audio, filename="recording.wav"):
		return note_transcription.transcribe_voice_recording("Raven Agent", audio, filename, "ru")

	@unittest.skipUnless(_FFMPEG, "ffmpeg is required for real recording conversion")
	def test_normalizes_native_recordings_for_the_agent_speechkit_model(self):
		with TemporaryDirectory() as directory:
			source = Path(directory, "stereo.wav")
			source.write_bytes(wav_audio(2, channels=2, sample_rate=48000))
			for extension, muxer, codec in (
				("m4a", "mp4", "aac"),
				("ogg", "ogg", "libopus"),
				("weba", "webm", "libopus"),
				("wav", "wav", "pcm_s16le"),
			):
				with self.subTest(extension=extension):
					encoded = Path(directory, f"source.{extension}")
					subprocess.run(  # noqa: S603
						[
							_FFMPEG,
							"-nostdin",
							"-loglevel",
							"error",
							"-i",
							str(source),
							"-c:a",
							codec,
							"-f",
							muxer,
							str(encoded),
						],
						check=True,
					)
					with patch.object(
						requests.Session,
						"request",
						side_effect=[response({"id": "op", "done": True}), speechkit_result()],
					) as request:
						self.assertEqual(
							self.transcribe(encoded.read_bytes(), encoded.name), {"text": "Hello."}
						)
					options = request.call_args_list[0].kwargs
					self.assertEqual(options["headers"]["Authorization"], "Api-Key speech-key")
					self.assertEqual(options["headers"]["x-folder-id"], "folder-test")
					self.assertEqual(
						options["json"]["recognitionModel"]["languageRestriction"]["languageCode"], ["ru-RU"]
					)
					with wave.open(io.BytesIO(base64.b64decode(options["json"]["content"]))) as recording:
						self.assertEqual(recording.getnchannels(), 1)
						self.assertEqual(recording.getsampwidth(), 2)
						self.assertEqual(recording.getframerate(), 16000)
						self.assertGreater(recording.getnframes(), 16000)

	def test_long_recording_continues_polling_past_the_dictation_deadline(self):
		recording = wav_audio(660)
		with (
			patch.object(note_transcription.subprocess, "run", side_effect=copy_normalized),
			patch.object(
				requests.Session,
				"request",
				side_effect=[
					response({"id": "op"}),
					response({"id": "op", "done": True}),
					speechkit_result(),
				],
			) as request,
			patch.object(audio_service.speechkit, "monotonic", side_effect=[0, 0, 1, 21, 22, 23]),
			patch.object(audio_service.speechkit, "sleep"),
		):
			self.assertEqual(self.transcribe(recording), {"text": "Hello."})

		self.assertEqual(len(base64.b64decode(request.call_args_list[0].kwargs["json"]["content"])), 21120044)
		self.assertGreater(request.call_args_list[0].kwargs["timeout"][1], 3)

	def test_rejects_overlong_decoded_audio_before_recognition(self):
		with (
			patch.object(note_transcription.subprocess, "run", side_effect=copy_normalized),
			patch.object(requests.Session, "request") as request,
			self.assertRaises(frappe.ValidationError),
		):
			self.transcribe(wav_audio(661))
		request.assert_not_called()

	def test_removes_audio_copies_on_provider_success_and_error(self):
		self.docs[("AI Model", "Recognition Model")].model_name = "openai/whisper-1"
		paths = []

		def transcribe(**kwargs):
			path = Path(kwargs["file_path"])
			paths.append(path)
			self.assertEqual(os.stat(path.parent).st_mode & 0o777, 0o700)
			self.assertEqual(kwargs["normalized_model"], "openai/whisper-1")
			self.assertTrue(path.is_file())
			return result

		for result in (" Spoken text. ", {"success": False, "error": "private credential"}):
			with (
				self.subTest(error=isinstance(result, dict)),
				patch.object(note_transcription.subprocess, "run", side_effect=copy_normalized),
				patch.object(audio_service, "_call_stt_provider", side_effect=transcribe),
			):
				if isinstance(result, dict):
					with self.assertRaises(frappe.ValidationError) as error:
						self.transcribe(wav_audio(1))
					self.assertNotIn("private", str(error.exception))
				else:
					self.assertEqual(self.transcribe(wav_audio(1)), {"text": "Spoken text."})
			self.assertFalse(paths[-1].parent.exists())

	def test_conversion_failure_does_not_call_provider(self):
		paths = []

		def corrupt_audio(command, **options):
			paths.append(Path(command[-1]))
			raise subprocess.CalledProcessError(1, command, stderr=b"private audio details")

		with (
			patch.object(note_transcription.subprocess, "run", side_effect=corrupt_audio),
			patch.object(requests.Session, "request") as request,
			self.assertRaises(frappe.ValidationError) as error,
		):
			self.transcribe(b"bad recording", "recording.m4a")
		self.assertNotIn("private", str(error.exception))
		self.assertFalse(paths[0].parent.exists())
		request.assert_not_called()
