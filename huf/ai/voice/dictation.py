"""Short speech dictation that leaves the result in the caller's draft."""

import io
import re
import tempfile
import wave

import frappe
from frappe import _

from huf.ai.voice import speechkit

MAX_DICTATION_BYTES = 1024 * 1024
MAX_DICTATION_SECONDS = 30


def _validate_dictation_wav(audio: bytes) -> None:
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                frappe.throw(_("Record mono 16-bit WAV audio."))
            frames = wav.getnframes()
            sample_rate = wav.getframerate()
            if not frames or sample_rate not in (8000, 16000, 24000, 32000, 44100, 48000):
                frappe.throw(_("Record valid mono WAV audio."))
            if frames > sample_rate * MAX_DICTATION_SECONDS or len(audio) > MAX_DICTATION_BYTES:
                frappe.throw(_("Record up to 30 seconds of audio, up to 1 MiB."))
            if len(wav.readframes(frames)) != frames * 2:
                frappe.throw(_("The WAV recording is incomplete."))
    except (wave.Error, EOFError):
        frappe.throw(_("Record valid mono WAV audio."))


def _speechkit_transcription(
    audio: bytes, provider_doc, api_key: str, language: str | None, *, timeout: float = speechkit.TIMEOUT
) -> str:
    folder_id = frappe.conf.get("yandex_speechkit_folder_id")
    if not folder_id or (provider_doc.api_base_url or "").rstrip("/") != speechkit.BASE_URL:
        frappe.throw(_("Yandex SpeechKit is not configured for this site."))

    try:
        return speechkit.recognize(audio, api_key, folder_id, language, timeout=timeout)
    except TimeoutError:
        frappe.throw(_("Speech recognition took too long. Try a shorter recording."))
    except speechkit.SpeechKitError:
        frappe.throw(_("Speech recognition is temporarily unavailable."))


def transcribe_speechkit_file(file_path: str, provider_doc, api_key: str, language: str | None) -> str:
    with open(file_path, "rb") as recording:
        audio = recording.read(MAX_DICTATION_BYTES + 1)
    _validate_dictation_wav(audio)
    return _speechkit_transcription(audio, provider_doc, api_key, language)


def transcribe_dictation(
    agent_name: str,
    filename: str,
    b64data: str,
    language: str | None = None,
) -> dict:
    """Transcribe a short WAV into a draft without creating a File or Agent Message.

    The authenticated application endpoint checks access to its agent and draft
    before calling this service.
    """
    from huf.ai.audio_service import _call_stt_provider, _get_file_extension, decode_audio_base64, resolve_stt_config

    if (
        not isinstance(filename, str)
        or len(filename) > 255
        or _get_file_extension(filename) != "wav"
    ):
        frappe.throw(_("Record mono WAV audio."))
    if not isinstance(b64data, str) or not b64data:
        frappe.throw(_("Audio data is required."))
    if len(b64data) > 4 * ((MAX_DICTATION_BYTES + 2) // 3) + 64:
        frappe.throw(_("The recording exceeds 1 MiB."))
    if language and (not isinstance(language, str) or not re.fullmatch(r"[A-Za-z]{2,3}(?:[-_][A-Za-z]{2})?", language)):
        frappe.throw(_("The recording language is invalid."))

    audio = decode_audio_base64(b64data)
    _validate_dictation_wav(audio)
    try:
        config = resolve_stt_config(agent_name)
    except (ValueError, frappe.DoesNotExistError):
        frappe.throw(_("Speech recognition is not configured for this agent."))
    if config["source"] != "agent_config":
        frappe.throw(_("Select a speech recognition model for this agent."))

    if config["stt_model"] == speechkit.MODEL:
        text = _speechkit_transcription(audio, config["provider_doc"], config["api_key"], language)
    else:
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav") as recording:
                recording.write(audio)
                recording.flush()
                text = _call_stt_provider(
                    provider_name=config["provider_name"],
                    normalized_model=config["stt_model"],
                    api_key=config["api_key"],
                    file_path=recording.name,
                    language=language,
                    timeout=speechkit.TIMEOUT,
                    provider_doc=config.get("provider_doc"),
                )
        except OSError:
            frappe.throw(_("Could not process this recording."))
        if not isinstance(text, str):
            frappe.throw(_("Speech recognition is temporarily unavailable."))

    text = text.strip()
    return {"text": "" if text.lower() == "[silence]" else text}
