"""Transcribe browser voice recordings with the speech model configured on a Huf agent."""

import re
import shutil
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

import frappe
from frappe import _

from huf.ai import audio_service
from huf.ai.voice import speechkit
from huf.ai.voice.dictation import _speechkit_transcription

_RECORDING_FORMATS = {
	".aac": "aac",
	".flac": "flac",
	".m4a": "mov",
	".mp3": "mp3",
	".mp4": "mov",
	".oga": "ogg",
	".ogg": "ogg",
	".opus": "ogg",
	".wav": "wav",
	".weba": "matroska",
	".webm": "matroska",
}
# Raven records up to 600 s and allows 60 s of headroom when saving duration.
_MAX_NOTE_SECONDS = 660
_SAMPLE_RATE = 16000
_CONVERSION_TIMEOUT = 30
_RECOGNITION_TIMEOUT = 180


def transcribe_voice_recording(
	agent_name: str, audio: bytes, filename: str, language: str | None = None
) -> dict:
	"""Transcribe an authorized recording in a background job using the agent's STT model."""
	container = _RECORDING_FORMATS.get(Path(filename).suffix.lower()) if isinstance(filename, str) else None
	if not container:
		frappe.throw(_("This recording uses an unsupported audio format."))
	if not isinstance(audio, bytes) or not audio:
		frappe.throw(_("Audio data is required."))
	if len(audio) > audio_service.MAX_AUDIO_FILE_SIZE:
		frappe.throw(_("The recording exceeds 25 MiB."))
	if language and (
		not isinstance(language, str) or not re.fullmatch(r"[A-Za-z]{2,3}(?:[-_][A-Za-z]{2})?", language)
	):
		frappe.throw(_("The recording language is invalid."))

	try:
		config = audio_service.resolve_stt_config(agent_name)
	except (ValueError, frappe.DoesNotExistError):
		frappe.throw(_("Speech recognition is not configured for this agent."))
	if config["source"] != "agent_config":
		frappe.throw(_("Select a speech recognition model for this agent."))

	try:
		with TemporaryDirectory(prefix="huf-voice-") as directory:
			source = Path(directory, "recording")
			normalized = Path(directory, "recording.wav")
			source.write_bytes(audio)
			_normalize_recording(source, normalized, container)
			if config["stt_model"] == speechkit.MODEL:
				text = _speechkit_transcription(
					normalized.read_bytes(),
					config["provider_doc"],
					config["api_key"],
					language,
					timeout=_RECOGNITION_TIMEOUT,
				)
			else:
				text = audio_service._call_stt_provider(
					provider_name=config["provider_name"],
					normalized_model=config["stt_model"],
					api_key=config["api_key"],
					file_path=str(normalized),
					language=language,
					timeout=_RECOGNITION_TIMEOUT,
				)
	except OSError:
		frappe.throw(_("Could not process this recording."))

	if not isinstance(text, str):
		frappe.throw(_("Speech recognition is temporarily unavailable."))
	text = text.strip()
	return {"text": "" if text.lower() == "[silence]" else text}


def _ffmpeg_executable() -> str | None:
	if ffmpeg := shutil.which("ffmpeg"):
		return ffmpeg
	try:
		from imageio_ffmpeg import get_ffmpeg_exe

		return get_ffmpeg_exe()
	except (ImportError, RuntimeError):
		return None


def _normalize_recording(source: Path, target: Path, container: str) -> None:
	ffmpeg = _ffmpeg_executable()
	if not ffmpeg:
		frappe.throw(_("Speech recognition is temporarily unavailable."))

	# Limit decoded output while allowing enough audio to detect an overlong note.
	# Restrict the demuxer and protocols to the validated local recording.
	command = [
		ffmpeg,
		"-nostdin",
		"-loglevel",
		"error",
		"-xerror",
		"-protocol_whitelist",
		"file",
		"-f",
		container,
		"-i",
		str(source),
		"-map",
		"0:a:0",
		"-map_metadata",
		"-1",
		"-map_chapters",
		"-1",
		"-ac",
		"1",
		"-ar",
		str(_SAMPLE_RATE),
		"-c:a",
		"pcm_s16le",
		"-t",
		str(_MAX_NOTE_SECONDS + 1),
		str(target),
	]
	try:
		subprocess.run(  # noqa: S603
			command,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			check=True,
			timeout=_CONVERSION_TIMEOUT,
		)
		with wave.open(str(target), "rb") as recording:
			frames = recording.getnframes()
	except (subprocess.SubprocessError, EOFError, wave.Error):
		frappe.throw(_("Could not process this recording."))

	if not frames:
		frappe.throw(_("The recording is empty."))
	if frames > _MAX_NOTE_SECONDS * _SAMPLE_RATE:
		frappe.throw(_("Recordings can be up to 11 minutes long."))
