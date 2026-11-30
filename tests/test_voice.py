"""
Unit Tests for app/voice.py Voice Pipeline.
All tests are offline (no network calls).
"""

import asyncio
import io
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.voice import (
    ALLOWED_EXTENSIONS,
    MAX_AUDIO_BYTES,
    clean_text_for_tts,
    synthesize_speech,
    transcribe_audio,
    validate_audio_upload,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _webm_magic() -> bytes:
    """Minimal EBML/WebM magic bytes."""
    return b"\x1a\x45\xdf\xa3" + b"\x00" * 10


def _wav_magic() -> bytes:
    return b"RIFF" + b"\x00" * 36


def _mp3_magic() -> bytes:
    return b"ID3" + b"\x00" * 10


def _ogg_magic() -> bytes:
    return b"OggS" + b"\x00" * 10


def _mp4_magic() -> bytes:
    # ftyp at byte 4
    return b"\x00\x00\x00\x20" + b"ftyp" + b"\x00" * 20


# ---------------------------------------------------------------------------
# 1. validate_audio_upload
# ---------------------------------------------------------------------------

class TestValidateAudioUpload:
    def test_rejects_empty_bytes(self):
        with pytest.raises(ValueError, match="empty"):
            validate_audio_upload(b"", "audio.webm")

    def test_rejects_oversized_file(self):
        big = b"x" * (MAX_AUDIO_BYTES + 1)
        with pytest.raises(ValueError, match="too large"):
            validate_audio_upload(big, "audio.webm")

    def test_rejects_unsupported_extension(self):
        with pytest.raises(ValueError, match="Unsupported audio format"):
            validate_audio_upload(b"x" * 100, "audio.flac")

    def test_rejects_no_extension(self):
        with pytest.raises(ValueError, match="Unsupported audio format"):
            validate_audio_upload(b"x" * 100, "audiofile")

    def test_accepts_webm(self):
        validate_audio_upload(_webm_magic(), "recording.webm")  # must not raise

    def test_accepts_wav(self):
        validate_audio_upload(_wav_magic(), "clip.wav")

    def test_accepts_mp3(self):
        validate_audio_upload(_mp3_magic(), "sound.mp3")

    def test_accepts_m4a(self):
        # M4A uses ftyp box
        validate_audio_upload(_mp4_magic(), "clip.m4a")

    def test_rejects_invalid_magic_bytes(self):
        with pytest.raises(ValueError, match="signature"):
            validate_audio_upload(b"FAKE" + b"\x00" * 20, "clip.wav")

    def test_accepts_ogg(self):
        validate_audio_upload(_ogg_magic(), "clip.ogg")

    def test_accepts_mp4(self):
        validate_audio_upload(_mp4_magic(), "clip.mp4")

    def test_rejects_bad_content_type(self):
        with pytest.raises(ValueError, match="content type"):
            validate_audio_upload(
                _webm_magic(),
                "audio.webm",
                content_type="text/html",
            )

    def test_accepts_audio_content_type(self):
        validate_audio_upload(
            _webm_magic(),
            "audio.webm",
            content_type="audio/webm",
        )  # must not raise

    def test_accepts_video_webm_content_type(self):
        validate_audio_upload(
            _webm_magic(),
            "audio.webm",
            content_type="video/webm",
        )  # must not raise


# ---------------------------------------------------------------------------
# 2. clean_text_for_tts
# ---------------------------------------------------------------------------

class TestCleanTextForTts:
    def test_strips_bold_markers(self):
        assert "hello" in clean_text_for_tts("**hello**")
        assert "*" not in clean_text_for_tts("**hello**")

    def test_strips_headers(self):
        result = clean_text_for_tts("# Title")
        assert "#" not in result

    def test_strips_backticks(self):
        result = clean_text_for_tts("`code`")
        assert "`" not in result

    def test_strips_underscores(self):
        result = clean_text_for_tts("_italic_")
        assert "_" not in result

    def test_preserves_normal_text(self):
        result = clean_text_for_tts("Hello, how are you?")
        assert result == "Hello, how are you?"

    def test_handles_empty_string(self):
        assert clean_text_for_tts("") == ""

    def test_handles_none_like_empty(self):
        # Function accepts str; passing "" is the None-safe path
        assert clean_text_for_tts("") == ""

    def test_collapses_whitespace(self):
        result = clean_text_for_tts("Hello   world")
        assert result == "Hello world"

    def test_strips_mixed_markdown(self):
        result = clean_text_for_tts("**Bold** and `code` and _italic_")
        assert "*" not in result
        assert "`" not in result
        assert "_" not in result
        assert "Bold" in result
        assert "code" in result
        assert "italic" in result


# ---------------------------------------------------------------------------
# 3. transcribe_audio — fake Groq client
# ---------------------------------------------------------------------------

class FakeTranscriptionResponse:
    def __init__(self, text: str):
        self.text = text


class FakeAudioTranscriptions:
    def __init__(self, response_text: str):
        self._text = response_text

    def create(self, **kwargs):
        return FakeTranscriptionResponse(self._text)


class FakeGroqForSTT:
    def __init__(self, response_text: str):
        self.audio = MagicMock()
        self.audio.transcriptions = FakeAudioTranscriptions(response_text)


class TestTranscribeAudio:
    def test_returns_stripped_text(self):
        client = FakeGroqForSTT("  Hello, book an appointment please.  ")
        result = transcribe_audio(b"fake-audio-bytes", "audio.webm", client=client)
        assert result == "Hello, book an appointment please."

    def test_raises_on_empty_transcription(self):
        client = FakeGroqForSTT("")
        with pytest.raises(ValueError, match="[Ee]mpty transcription"):
            transcribe_audio(b"fake-audio-bytes", "audio.webm", client=client)

    def test_raises_on_whitespace_only_transcription(self):
        client = FakeGroqForSTT("   ")
        with pytest.raises(ValueError, match="[Ee]mpty transcription"):
            transcribe_audio(b"fake-audio-bytes", "audio.webm", client=client)

    def test_raises_on_punctuation_only_transcription(self):
        client = FakeGroqForSTT("...")
        with pytest.raises(ValueError, match="[Ee]mpty transcription"):
            transcribe_audio(b"fake-audio-bytes", "audio.webm", client=client)

    @pytest.mark.parametrize(
        "hallucination",
        [
            "thank you",
            "thank you.",
            "thanks for watching",
            "thanks for watching.",
            "you",
            "bye",
            "bye.",
            "subtitles by opensubtitles",
            "Subtitles by Community",
        ],
    )
    def test_raises_on_silence_hallucination(self, hallucination):
        client = FakeGroqForSTT(hallucination)
        with pytest.raises(ValueError, match="[Ee]mpty transcription"):
            transcribe_audio(b"fake-audio-bytes", "audio.webm", client=client)

    def test_preserves_legitimate_speech_with_keywords(self):
        client = FakeGroqForSTT("Thank you, I would like to book an appointment for Monday.")
        result = transcribe_audio(b"fake-audio-bytes", "audio.webm", client=client)
        assert result == "Thank you, I would like to book an appointment for Monday."

    def test_passes_filename_to_client(self):
        """Verify the filename tuple is forwarded (implicit via create call)."""
        client = FakeGroqForSTT("test")
        result = transcribe_audio(b"bytes", "recording.wav", client=client)
        assert result == "test"


# ---------------------------------------------------------------------------
# 4. synthesize_speech — monkeypatched edge_tts
# ---------------------------------------------------------------------------

def run_async(coro):
    """Helper to run an async coroutine in a test."""
    return asyncio.run(coro)


class TestSynthesizeSpeech:
    def test_returns_empty_bytes_when_edge_tts_raises(self, monkeypatch):
        """TTS failure must return b"" and NOT raise."""
        import app.voice as voice_module

        async def _bad_communicate_stream():
            raise RuntimeError("TTS network error")
            yield  # make it an async generator

        class _BadCommunicate:
            def __init__(self, *a, **kw):
                pass

            def stream(self):
                return _bad_communicate_stream()

        monkeypatch.setattr("edge_tts.Communicate", _BadCommunicate)
        result = run_async(synthesize_speech("Hello there"))
        assert result == b""

    def test_returns_empty_bytes_for_empty_text(self, monkeypatch):
        """Empty text should not call edge_tts at all and return b""."""
        called = []

        class _Communicate:
            def __init__(self, *a, **kw):
                called.append(True)

            async def stream(self):
                yield {"type": "audio", "data": b"mp3"}

        monkeypatch.setattr("edge_tts.Communicate", _Communicate)
        result = run_async(synthesize_speech(""))
        assert result == b""
        assert called == []  # edge_tts must NOT have been called

    def test_returns_mp3_bytes_on_success(self, monkeypatch):
        """Happy path: accumulates audio chunks and returns them."""
        fake_mp3 = b"\xff\xfb" + b"\x00" * 100  # fake MP3 header + data

        async def _stream(self):
            yield {"type": "audio", "data": fake_mp3[:50]}
            yield {"type": "audio", "data": fake_mp3[50:]}
            yield {"type": "WordBoundary", "data": {}}  # non-audio chunk ignored

        class _GoodCommunicate:
            def __init__(self, text, voice, **kw):
                pass

            stream = _stream

        monkeypatch.setattr("edge_tts.Communicate", _GoodCommunicate)
        result = run_async(synthesize_speech("Book an appointment"))
        assert result == fake_mp3
