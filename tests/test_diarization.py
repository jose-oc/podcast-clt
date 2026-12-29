"""Unit tests for optional local speaker diarization helpers and Whisper wiring."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from podcast_ctl.engines.base import EngineUnavailableError
from podcast_ctl.engines.diarization import (
    SpeakerTurn,
    TimedWord,
    _extract_turns,
    assign_speakers_to_segments,
    assign_speakers_to_words,
    diarization_unavailable_reason,
    diarize_audio,
    is_diarization_available,
    resolve_hf_token,
)
from podcast_ctl.engines.whisper_engine import WhisperTranscriptionEngine
from podcast_ctl.models.transcript import EpisodeMetadata, TranscriptSegment


class TestSpeakerAssignment:
    def test_assign_by_maximum_overlap(self) -> None:
        segments = [
            TranscriptSegment(start=0.0, end=2.0, text="Hola"),
            TranscriptSegment(start=2.0, end=6.0, text="Muy bien"),
            TranscriptSegment(start=6.0, end=9.0, text="Exacto"),
        ]
        turns = [
            SpeakerTurn(start=0.0, end=2.5, speaker="SPEAKER_00"),
            SpeakerTurn(start=2.5, end=7.0, speaker="SPEAKER_01"),
            SpeakerTurn(start=7.0, end=10.0, speaker="SPEAKER_02"),
        ]

        out = assign_speakers_to_segments(segments, turns)
        assert [s.speaker for s in out] == ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"]

    def test_fallback_to_nearest_turn_within_gap(self) -> None:
        segments = [
            TranscriptSegment(start=5.2, end=5.4, text="Sí"),
            TranscriptSegment(start=20.0, end=21.0, text="Lejos"),
        ]
        turns = [SpeakerTurn(start=0.0, end=5.0, speaker="SPEAKER_01")]

        out = assign_speakers_to_segments(segments, turns, nearest_max_gap=1.0)
        assert out[0].speaker == "SPEAKER_01"
        assert out[1].speaker is None

    def test_nearest_turn_fallback_with_nested_turns(self) -> None:
        """Overlapped speech nests turns, so the nearest turn behind a span is the latest-ending one."""
        turns = [
            SpeakerTurn(start=0.0, end=10.0, speaker="SPEAKER_00"),
            SpeakerTurn(start=5.0, end=14.0, speaker="SPEAKER_01"),
            SpeakerTurn(start=8.0, end=9.0, speaker="SPEAKER_02"),
        ]
        segments = [
            TranscriptSegment(start=11.0, end=11.5, text="Muy bien"),
            TranscriptSegment(start=14.2, end=14.5, text="Gracias por venir"),
            TranscriptSegment(start=16.0, end=16.5, text="Hasta luego"),
        ]

        out = assign_speakers_to_segments(segments, turns)
        # 11.0 overlaps the long turn; 14.2 sits 0.2 s after it ends, and the nested 8-9 s turn
        # comes later in the list but ends 5 s earlier; 16.0 is past every turn.
        assert [s.speaker for s in out] == ["SPEAKER_01", "SPEAKER_01", None]

    def test_assign_words_keeps_label_after_nested_turn(self) -> None:
        """Word-level assignment shares the cursor and must not fall back to the nested turn."""
        turns = [
            SpeakerTurn(start=0.0, end=10.0, speaker="SPEAKER_00"),
            SpeakerTurn(start=5.0, end=14.0, speaker="SPEAKER_01"),
            SpeakerTurn(start=8.0, end=9.0, speaker="SPEAKER_02"),
        ]
        words = [
            TimedWord(start=14.2, end=14.4, word=" Gracias"),
            TimedWord(start=14.5, end=14.7, word=" por"),
            TimedWord(start=14.8, end=15.0, word=" venir"),
        ]

        out = assign_speakers_to_words(words, turns)
        assert [(s.speaker, s.text) for s in out] == [("SPEAKER_01", "Gracias por venir")]

    def test_empty_turns_preserves_segments(self) -> None:
        segments = [TranscriptSegment(start=0.0, end=2.0, text="Hola", speaker=None)]
        out = assign_speakers_to_segments(segments, [])
        assert out == segments

    def test_assign_words_splits_rapid_exchange(self) -> None:
        words = [
            TimedWord(start=0.1, end=0.5, word=" Valentí,"),
            TimedWord(start=0.5, end=0.8, word=" ¿cómo"),
            TimedWord(start=0.8, end=1.1, word=" va?"),
            TimedWord(start=1.3, end=1.6, word=" Pues"),
            TimedWord(start=1.6, end=2.0, word=" bien."),
        ]
        turns = [
            SpeakerTurn(start=0.0, end=1.2, speaker="SPEAKER_01"),
            SpeakerTurn(start=1.2, end=2.5, speaker="SPEAKER_02"),
        ]

        out = assign_speakers_to_words(words, turns)
        assert len(out) == 2
        assert out[0].speaker == "SPEAKER_01"
        assert out[0].text == "Valentí, ¿cómo va?"
        assert out[1].speaker == "SPEAKER_02"
        assert out[1].text == "Pues bien."


class TestExtractTurns:
    def test_supports_pyannote_v4_diarize_output(self) -> None:
        class FakeAnnotation:
            def itertracks(self, yield_label: bool = False):
                assert yield_label is True
                yield SimpleNamespace(start=5.0, end=8.0), 0, "SPEAKER_01"
                yield SimpleNamespace(start=0.5, end=4.0), 0, "SPEAKER_00"

        output = SimpleNamespace(speaker_diarization=FakeAnnotation())
        turns = _extract_turns(output)
        assert turns == [
            SpeakerTurn(start=0.5, end=4.0, speaker="SPEAKER_00"),
            SpeakerTurn(start=5.0, end=8.0, speaker="SPEAKER_01"),
        ]

    def test_supports_pyannote_v3_annotation(self) -> None:
        class FakeAnnotation:
            def itertracks(self, yield_label: bool = False):
                assert yield_label is True
                yield SimpleNamespace(start=1.0, end=3.0), 0, "SPEAKER_00"

        turns = _extract_turns(FakeAnnotation())
        assert turns == [SpeakerTurn(start=1.0, end=3.0, speaker="SPEAKER_00")]


class TestTokenAndAvailability:
    def test_resolve_hf_token_prefers_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HF_TOKEN", "env-token")
        assert resolve_hf_token("explicit-token") == "explicit-token"

    def test_resolve_hf_token_reads_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("HF_TOKEN", "hf_test_token")
        assert resolve_hf_token() == "hf_test_token"

    def test_unavailable_reason_missing_package(self) -> None:
        with patch(
            "podcast_ctl.engines.diarization._probe_diarization_import",
            return_value=("missing", "No module named 'pyannote'"),
        ):
            reason = diarization_unavailable_reason("hf_token")
            assert reason is not None
            assert "is not installed" in reason

    def test_unavailable_reason_broken_package(self) -> None:
        with patch(
            "podcast_ctl.engines.diarization._probe_diarization_import",
            return_value=("broken", "Could not load libtorchcodec"),
        ):
            reason = diarization_unavailable_reason("hf_token")
            assert reason is not None
            assert "installed but failed to load" in reason
            assert "libtorchcodec" in reason

    def test_unavailable_reason_missing_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        with patch("podcast_ctl.engines.diarization._probe_diarization_import", return_value=("ok", None)):
            reason = diarization_unavailable_reason()
            assert reason is not None
            assert "HF_TOKEN" in reason


class TestWhisperEngineDiarizationWiring:
    @pytest.mark.asyncio
    async def test_diarize_fails_fast_when_unavailable(self, tmp_path: Path) -> None:
        audio = tmp_path / "ep.mp3"
        audio.write_bytes(b"fake")
        ep = EpisodeMetadata(
            show_title="Test Show",
            episode_title="Test Ep",
            episode_id="ep-1",
            audio_url=str(audio),
        )
        engine = WhisperTranscriptionEngine(default_model_size="base")
        with (
            patch.object(engine, "is_available", return_value=True),
            patch(
                "podcast_ctl.engines.whisper_engine.diarization_unavailable_reason",
                return_value="pyannote-audio is not installed",
            ),
        ):
            with pytest.raises(EngineUnavailableError, match="pyannote-audio"):
                await engine.transcribe(ep, diarize=True)

    @pytest.mark.asyncio
    async def test_diarize_assigns_speakers_to_segments(self, tmp_path: Path) -> None:
        audio = tmp_path / "ep.mp3"
        audio.write_bytes(b"fake")
        ep = EpisodeMetadata(
            show_title="Test Show",
            episode_title="Test Ep",
            episode_id="ep-2",
            audio_url=str(audio),
        )
        mock_segments = [
            TranscriptSegment(start=0.0, end=2.0, text="Hola"),
            TranscriptSegment(start=2.0, end=5.0, text="Qué tal"),
        ]
        mock_turns = [
            SpeakerTurn(start=0.0, end=2.0, speaker="SPEAKER_00"),
            SpeakerTurn(start=2.0, end=5.0, speaker="SPEAKER_01"),
        ]

        async def fake_convert(_src: Path, dst: Path) -> bool:
            dst.write_bytes(b"RIFFfakewav")  # noqa: ASYNC240
            return True

        engine = WhisperTranscriptionEngine(default_model_size="base")
        with (
            patch.object(engine, "is_available", return_value=True),
            patch("podcast_ctl.engines.whisper_engine.diarization_unavailable_reason", return_value=None),
            patch.object(engine, "_convert_to_wav", new_callable=AsyncMock, side_effect=fake_convert),
            patch("podcast_ctl.engines.whisper_engine.shutil.which", return_value="/usr/bin/ffmpeg"),
            patch.object(
                engine,
                "_run_transcription_with_words",
                return_value=(mock_segments, []),
            ) as mock_transcribe,
            patch("podcast_ctl.engines.whisper_engine.diarize_audio", return_value=mock_turns) as mock_diarize,
        ):
            result = await engine.transcribe(
                ep,
                diarize=True,
                min_speakers=2,
                max_speakers=3,
                initial_prompt="Joan Boluda, Valentí Acconcia",
            )

        assert [s.speaker for s in result.segments] == ["SPEAKER_00", "SPEAKER_01"]
        assert mock_diarize.call_args.kwargs["min_speakers"] == 2
        assert mock_diarize.call_args.kwargs["max_speakers"] == 3
        assert mock_transcribe.call_args.kwargs["initial_prompt"] == "Joan Boluda, Valentí Acconcia"

    @pytest.mark.asyncio
    async def test_diarize_uses_word_timestamps_when_available(self, tmp_path: Path) -> None:
        audio = tmp_path / "ep.mp3"
        audio.write_bytes(b"fake")
        ep = EpisodeMetadata(
            show_title="Test Show",
            episode_title="Test Ep",
            episode_id="ep-3",
            audio_url=str(audio),
        )
        mock_words = [
            TimedWord(start=0.0, end=0.6, word=" Valentí,"),
            TimedWord(start=0.6, end=1.0, word=" ¿qué tal?"),
            TimedWord(start=1.2, end=1.6, word=" Muy"),
            TimedWord(start=1.6, end=2.0, word=" bien."),
        ]
        mock_turns = [
            SpeakerTurn(start=0.0, end=1.1, speaker="SPEAKER_01"),
            SpeakerTurn(start=1.1, end=2.2, speaker="SPEAKER_02"),
        ]

        async def fake_convert(_src: Path, dst: Path) -> bool:
            dst.write_bytes(b"RIFFfakewav")  # noqa: ASYNC240
            return True

        engine = WhisperTranscriptionEngine(default_model_size="base")
        with (
            patch.object(engine, "is_available", return_value=True),
            patch("podcast_ctl.engines.whisper_engine.diarization_unavailable_reason", return_value=None),
            patch.object(engine, "_convert_to_wav", new_callable=AsyncMock, side_effect=fake_convert),
            patch("podcast_ctl.engines.whisper_engine.shutil.which", return_value="/usr/bin/ffmpeg"),
            patch.object(engine, "_run_transcription_with_words", return_value=([], mock_words)),
            patch("podcast_ctl.engines.whisper_engine.diarize_audio", return_value=mock_turns) as mock_diarize,
        ):
            stages: list[str] = []
            result = await engine.transcribe(
                ep,
                diarize=True,
                min_speakers=2,
                max_speakers=3,
                device="cpu",
                progress_callback=stages.append,
            )

        assert [(s.speaker, s.text) for s in result.segments] == [
            ("SPEAKER_01", "Valentí, ¿qué tal?"),
            ("SPEAKER_02", "Muy bien."),
        ]
        assert mock_diarize.call_args.kwargs["device"] == "cpu"
        assert stages == ["Diarizing 'Test Ep'..."]


class TestDiarizationAvailabilityProbe:
    def test_native_import_failure_counts_as_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """torchcodec/FFmpeg load failures are not ImportError; they must still read as unavailable."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith("pyannote"):
                raise RuntimeError("Could not load libtorchcodec")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        assert is_diarization_available() is False

    def test_diarize_audio_reports_native_load_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A broken pyannote/torch install raises the friendly error, not a traceback."""
        import builtins

        real_import = builtins.__import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name.startswith(("torch", "pyannote")):
                raise RuntimeError("Could not load libtorchcodec")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(
            "podcast_ctl.engines.diarization._probe_diarization_import",
            lambda *a, **k: ("ok", None),
        )
        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(EngineUnavailableError, match="failed to load"):
            diarize_audio(tmp_path / "episode.wav", hf_token="hf_test_token")

    @pytest.mark.asyncio
    async def test_diarize_fails_before_transcribing_when_ffmpeg_is_missing(self, tmp_path: Path) -> None:
        """Without ffmpeg there is no WAV to diarize, so fail before paying for the transcription."""
        audio = tmp_path / "ep.mp3"
        audio.write_bytes(b"fake")
        ep = EpisodeMetadata(
            show_title="Test Show",
            episode_title="Test Ep",
            episode_id="ep-4",
            audio_url=str(audio),
        )
        engine = WhisperTranscriptionEngine(default_model_size="base")
        with (
            patch.object(engine, "is_available", return_value=True),
            patch("podcast_ctl.engines.whisper_engine.diarization_unavailable_reason", return_value=None),
            patch("podcast_ctl.engines.whisper_engine.shutil.which", return_value=None),
            patch.object(engine, "_run_transcription_with_words") as mock_transcribe,
        ):
            with pytest.raises(EngineUnavailableError, match="ffmpeg"):
                await engine.transcribe(ep, diarize=True)

        mock_transcribe.assert_not_called()


class TestDeviceAndCliGuards:
    def test_validate_whisper_device_cpu_always_ok(self) -> None:
        from podcast_ctl.engines.whisper_engine import validate_whisper_device

        assert validate_whisper_device("cpu") is None

    def test_validate_whisper_device_rejects_unknown(self) -> None:
        from podcast_ctl.engines.whisper_engine import validate_whisper_device

        err = validate_whisper_device("tpu")
        assert err is not None
        assert "tpu" in err

    def test_missing_speakers_hint_forced_does_not_loop_force(self) -> None:
        from podcast_ctl.cli.commands.transcribe import _missing_speakers_hint
        from podcast_ctl.models.transcript import TranscriptResult

        ep = EpisodeMetadata(show_title="S", episode_title="E", episode_id="1")
        result = TranscriptResult(metadata=ep, segments=[], tier_used="whisper")
        hint = _missing_speakers_hint(result, forced=True)
        assert "no speaker turns" in hint
        assert "will not add labels" in hint

    def test_cli_invalid_device_exits_2(self) -> None:
        from typer.testing import CliRunner

        from podcast_ctl.cli.main import app

        runner = CliRunner()
        res = runner.invoke(app, ["transcribe", "dummy.mp3", "--device", "tpu"])
        assert res.exit_code == 2
        assert "Invalid --device" in res.output

    def test_cli_diarize_missing_ffmpeg_exits_2(self) -> None:
        from typer.testing import CliRunner

        from podcast_ctl.cli.main import app

        runner = CliRunner()
        with (
            patch("podcast_ctl.cli.commands.transcribe.diarization_unavailable_reason", return_value=None),
            patch("podcast_ctl.cli.commands.transcribe.shutil.which", return_value=None),
        ):
            res = runner.invoke(app, ["transcribe", "dummy.mp3", "--engine", "whisper", "--diarize"])
        assert res.exit_code == 2
        assert "ffmpeg" in res.output
