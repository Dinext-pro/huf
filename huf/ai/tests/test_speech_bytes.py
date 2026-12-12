from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from huf.ai.handlers import media


class TestSpeechBytes(TestCase):
    def test_speech_uses_the_resolved_model_and_voice_without_persisting(self):
        config = {"tts_model": "openai/tts-1", "voice": "nova", "api_key": "synthetic-key"}
        with (
            patch("litellm.speech", return_value=SimpleNamespace(content=b"ID3-audio")) as speech,
            patch.object(media, "save_file") as save_file,
        ):
            result = media._generate_speech_bytes(config, "Synthetic text", timeout=20)
        self.assertEqual(result, (b"ID3-audio", "mp3"))
        speech.assert_called_once_with(
            model="openai/tts-1", input="Synthetic text", voice="nova", api_key="synthetic-key",
            timeout=20, max_retries=0,
        )
        save_file.assert_not_called()

    def test_gemini_returns_wav_with_the_same_resolved_provider_and_timeout(self):
        config = {"tts_model": "gemini/test-tts", "voice": "Kore", "api_key": "synthetic-key"}
        pcm = SimpleNamespace(data="AAABAA==")
        audio = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(audio=pcm))])
        with patch("litellm.completion", return_value=audio) as completion:
            content, audio_format = media._generate_speech_bytes(config, "Synthetic text", timeout=20)
        self.assertEqual(audio_format, "wav")
        self.assertEqual((content[:4], content[8:12]), (b"RIFF", b"WAVE"))
        self.assertEqual(completion.call_args.kwargs["timeout"], 20)
        self.assertEqual(completion.call_args.kwargs["num_retries"], 0)
        self.assertEqual(completion.call_args.kwargs["api_key"], "synthetic-key")

    def test_existing_unbounded_tool_options_are_unchanged_by_default(self):
        config = {"tts_model": "openai/tts-1", "voice": "nova", "api_key": "synthetic-key"}
        with patch("litellm.speech", return_value=SimpleNamespace(content=b"OggS")) as speech:
            self.assertEqual(
                media._generate_speech_bytes(config, "Synthetic text", speed=1.25, response_format="opus"),
                (b"OggS", "opus"),
            )
        speech.assert_called_once_with(
            model="openai/tts-1", input="Synthetic text", voice="nova", api_key="synthetic-key",
            speed=1.25, response_format="opus",
        )
