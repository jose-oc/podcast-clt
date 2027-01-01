"""Local-only speaker diarization test running on Apple Silicon MPS.

Excluded from GitHub Actions CI (Linux runners have no MPS, no ``HF_TOKEN``, and
no cached pyannote model). Run manually in local environments with:

    mise exec -- uv run --locked pytest -v -m mps

Run this test whenever changing ``src/podcast_ctl/engines/diarization.py`` (or
its integration in ``transcribe.py`` / ``whisper_engine.py``) or when upgrading
ML dependencies (``torch``, ``torchaudio``, ``scikit-learn``,
``pyannote-audio``, ``av``, ``faster-whisper``).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from podcast_ctl.engines.diarization import (
    SpeakerTurn,
    detect_diarization_device,
    diarization_unavailable_reason,
    diarize_audio,
)

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "diarization_aba.ogg"

# Approximate windows for the synthetic A -> B -> A fixture (~22.06 s total).
# Generated with macOS `say` (Mónica, Eddy [es_ES], Mónica) with 1.0 s silence gaps.
# Windows leave a small margin around each boundary so minor timestamp drift passes.
_TOTAL_DURATION = 22.06
_WINDOW_A1 = (0.5, 5.8)
_WINDOW_B1 = (7.8, 14.7)
_WINDOW_A2 = (16.7, 21.5)


def _dominant_speaker(turns: list[SpeakerTurn], window: tuple[float, float]) -> str | None:
    """Return the speaker with the most overlap inside ``window``."""
    w_start, w_end = window
    overlap_by_speaker: dict[str, float] = {}
    for turn in turns:
        overlap = min(w_end, turn.end) - max(w_start, turn.start)
        if overlap > 0:
            overlap_by_speaker[turn.speaker] = overlap_by_speaker.get(turn.speaker, 0.0) + overlap
    if not overlap_by_speaker:
        return None
    return max(overlap_by_speaker.items(), key=lambda item: item[1])[0]


def _decode_to_wav(source: Path, dest: Path) -> None:
    """Decode fixture audio to 16 kHz mono 16-bit PCM WAV using ffmpeg."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-ac",
            "1",
            "-ar",
            "16000",
            "-sample_fmt",
            "s16",
            str(dest),
        ],
        check=True,
    )


@pytest.mark.mps
def test_diarize_audio_aba_on_mps(tmp_path: Path) -> None:
    """Verify real pyannote diarization runs on MPS and preserves the A-B-A pattern."""
    reason = diarization_unavailable_reason()
    if reason is not None:
        pytest.skip(f"Diarization unavailable: {reason}")

    device = detect_diarization_device()
    if device != "mps":
        pytest.skip(f"Apple Silicon MPS device is required (detected: {device})")

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is required to decode the diarization test fixture")

    assert FIXTURE_PATH.is_file(), f"Missing fixture: {FIXTURE_PATH}"

    wav_path = tmp_path / "diarization_aba.wav"
    _decode_to_wav(FIXTURE_PATH, wav_path)

    turns = diarize_audio(wav_path, device="mps")

    assert turns, "Expected at least one detected speaker turn"

    # Structural invariants: sorted, valid ranges within audio duration.
    prev_key = (-1.0, -1.0)
    for turn in turns:
        assert 0.0 <= turn.start < turn.end <= _TOTAL_DURATION + 0.5, f"Invalid turn bounds: {turn}"
        key = (turn.start, turn.end)
        assert key >= prev_key, f"Turns are not sorted: {prev_key} > {key}"
        prev_key = key

    speakers = {turn.speaker for turn in turns}
    assert len(speakers) == 2, f"Expected 2 speakers, got {len(speakers)}: {turns}"

    # Speaker consistency invariant (permutation-independent: SPEAKER_00 <-> SPEAKER_01).
    speaker_a1 = _dominant_speaker(turns, _WINDOW_A1)
    speaker_b1 = _dominant_speaker(turns, _WINDOW_B1)
    speaker_a2 = _dominant_speaker(turns, _WINDOW_A2)

    assert speaker_a1 is not None, f"No speaker detected in window A1 {_WINDOW_A1}: {turns}"
    assert speaker_b1 is not None, f"No speaker detected in window B1 {_WINDOW_B1}: {turns}"
    assert speaker_a2 is not None, f"No speaker detected in window A2 {_WINDOW_A2}: {turns}"

    assert speaker_a1 == speaker_a2, f"Expected same speaker in A1 and A2, got {speaker_a1} vs {speaker_a2}: {turns}"
    assert speaker_b1 != speaker_a1, f"Expected different speaker in B1, got {speaker_b1} (same as A1): {turns}"
