"""Optional local speaker diarization powered by pyannote.audio.

Provides lightweight helpers to detect speakers on a 16 kHz mono WAV file and
assign speaker labels (``SPEAKER_00``, ``SPEAKER_01``, ...) to timed
``TranscriptSegment`` items. Heavy dependencies (``pyannote.audio``, ``torch``)
are imported lazily so ``podcast-ctl`` stays fast and torch-free unless
``--diarize`` is explicitly requested.
"""

from __future__ import annotations

import logging
import os
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from podcast_ctl.engines.base import EngineUnavailableError
from podcast_ctl.models.transcript import TranscriptSegment

logger = logging.getLogger(__name__)

DEFAULT_DIARIZATION_MODEL = "pyannote/speaker-diarization-community-1"
_HF_TOKEN_ENV_VARS = ("HF_TOKEN", "HUGGINGFACE_TOKEN", "HUGGING_FACE_HUB_TOKEN")


@dataclass(frozen=True)
class SpeakerTurn:
    """A contiguous speaker interval returned by a diarization pipeline."""

    start: float
    end: float
    speaker: str


@dataclass(frozen=True)
class TimedWord:
    """A single word with timestamps produced by ``faster-whisper``."""

    start: float
    end: float
    word: str


def _probe_diarization_import() -> tuple[str, str | None]:
    """Probe ``pyannote.audio`` / ``torch`` imports.

    Returns ``("ok", None)``, ``("missing", reason)`` for ``ImportError``, or
    ``("broken", error_text)`` when a native dependency (e.g. torchcodec) fails
    to load at import time.
    """
    try:
        import pyannote.audio  # noqa: F401
        import torch  # noqa: F401
    except ImportError as exc:
        return "missing", str(exc)
    except Exception as exc:  # native load failures surface as RuntimeError/OSError
        logger.debug(f"pyannote.audio is installed but failed to import: {exc}")
        return "broken", str(exc)
    return "ok", None


def is_diarization_available() -> bool:
    """Return True if ``pyannote.audio`` and ``torch`` can be imported."""
    status, _ = _probe_diarization_import()
    return status == "ok"


def resolve_hf_token(explicit_token: str | None = None) -> str | None:
    """Resolve a Hugging Face access token from an explicit value or environment."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    for env_var in _HF_TOKEN_ENV_VARS:
        value = os.environ.get(env_var)
        if value and value.strip():
            return value.strip()
    return None


def diarization_unavailable_reason(explicit_token: str | None = None) -> str | None:
    """Explain why local diarization cannot run, or return None if ready."""
    status, detail = _probe_diarization_import()
    if status == "missing":
        return (
            "pyannote-audio is not installed - install it with "
            "'uv sync --extra whisper --extra diarization' "
            "(or: pip install 'podcast-ctl[whisper,diarization]')"
        )
    if status == "broken":
        return (
            f"pyannote-audio is installed but failed to load: {detail}. "
            "A common cause is torchcodec failing against the system FFmpeg; "
            "reinstall the diarization extra or use a matching FFmpeg build."
        )
    if not resolve_hf_token(explicit_token):
        return (
            "no Hugging Face token found - accept the model terms on Hugging Face "
            "and set HF_TOKEN (e.g. in mise.local.toml or your environment)"
        )
    return None


def detect_diarization_device() -> str:
    """Select the best PyTorch device available: ``cuda``, ``mps``, or ``cpu``."""
    try:
        import torch

        if torch.cuda.is_available():
            return "cuda"
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            return "mps"
    except Exception:
        pass
    return "cpu"


def _ensure_ssl_certs() -> None:
    """Point Python's SSL stack to certifi CA bundle if unset (fixes macOS framework Python)."""
    if os.environ.get("SSL_CERT_FILE"):
        return
    try:
        import certifi

        ca_bundle = certifi.where()
        os.environ.setdefault("SSL_CERT_FILE", ca_bundle)
        os.environ.setdefault("REQUESTS_CA_BUNDLE", ca_bundle)
    except ImportError:
        pass


def load_wav_waveform(wav_path: Path) -> dict[str, Any]:
    """Load a PCM 16-bit WAV into the in-memory dict expected by pyannote.

    Using stdlib ``wave`` avoids requiring ``torchcodec`` (which breaks against
    newer Homebrew FFmpeg versions on macOS).
    """
    import numpy as np
    import torch

    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM WAV (sampwidth=2), got sampwidth={sampwidth} for {wav_path}")

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if n_channels > 1:
        samples = samples.reshape(-1, n_channels).mean(axis=1)
    waveform = torch.from_numpy(samples).unsqueeze(0)
    return {"waveform": waveform, "sample_rate": sample_rate}


@dataclass
class _TurnCursor:
    """Monotonic position over a turn list, shared by every span of one transcript."""

    turn_idx: int = 0
    # Latest-ending turn already left behind, i.e. the nearest one behind the next span.
    before_idx: int = -1


def _pick_speaker_with_cursor(
    start: float,
    end: float,
    turns: list[SpeakerTurn],
    cursor: _TurnCursor,
    *,
    nearest_max_gap: float = 1.0,
) -> str | None:
    """Pick speaker for ``[start, end]`` using a monotonic cursor over sorted turns.

    Advances the cursor past turns that end before ``start`` so scanning a sorted list of
    words or segments runs in O(N + T) instead of O(N * T).

    Turns are sorted by start time and may overlap (a short backchannel inside a longer
    turn, or overlapped-speech regions), so the nearest turn *behind* a span is the one
    that ends last, not necessarily the one just before the cursor. The cursor keeps that
    turn, so the nearest-turn fallback matches a full scan while staying linear.
    """
    n_turns = len(turns)

    while cursor.turn_idx < n_turns and turns[cursor.turn_idx].end <= start:
        if cursor.before_idx < 0 or turns[cursor.turn_idx].end >= turns[cursor.before_idx].end:
            cursor.before_idx = cursor.turn_idx
        cursor.turn_idx += 1

    overlap_by_speaker: dict[str, float] = {}
    j = cursor.turn_idx
    while j < n_turns and turns[j].start < end:
        turn = turns[j]
        if turn.end <= start:
            # A nested turn that already finished is still a candidate for the fallback.
            if cursor.before_idx < 0 or turn.end >= turns[cursor.before_idx].end:
                cursor.before_idx = j
        else:
            overlap = min(end, turn.end) - max(start, turn.start)
            if overlap > 0:
                overlap_by_speaker[turn.speaker] = overlap_by_speaker.get(turn.speaker, 0.0) + overlap
        j += 1

    if overlap_by_speaker:
        return max(overlap_by_speaker.items(), key=lambda item: item[1])[0]

    # No direct overlap: the nearest turn behind the span and the first one after it.
    # ``j`` is the first turn starting at or after ``end`` (or ``len(turns)``).
    mid = (start + end) / 2.0
    best_gap = nearest_max_gap
    best_speaker: str | None = None
    for candidate_idx in (cursor.before_idx, j):
        if 0 <= candidate_idx < n_turns:
            turn = turns[candidate_idx]
            if mid < turn.start:
                gap = turn.start - mid
            elif mid > turn.end:
                gap = mid - turn.end
            else:
                gap = 0.0
            if gap <= best_gap:
                best_gap = gap
                best_speaker = turn.speaker
    return best_speaker


def assign_speakers_to_segments(
    segments: list[TranscriptSegment],
    turns: list[SpeakerTurn],
    *,
    nearest_max_gap: float = 1.0,
) -> list[TranscriptSegment]:
    """Assign each transcript segment the speaker with maximum temporal overlap.

    Falls back to the closest turn within ``nearest_max_gap`` seconds when a
    segment falls strictly between detected turns (e.g. short filler words).
    """
    if not turns:
        return list(segments)

    assigned: list[TranscriptSegment] = []
    cursor = _TurnCursor()
    for seg in segments:
        speaker = _pick_speaker_with_cursor(
            seg.start,
            seg.end,
            turns,
            cursor,
            nearest_max_gap=nearest_max_gap,
        )
        assigned.append(seg.model_copy(update={"speaker": speaker}))

    return assigned


def assign_speakers_to_words(
    words: list[TimedWord],
    turns: list[SpeakerTurn],
    *,
    nearest_max_gap: float = 1.0,
    max_pause_seconds: float = 3.0,
) -> list[TranscriptSegment]:
    """Assign a speaker to each word and group consecutive same-speaker words into segments.

    Splitting on speaker changes at word granularity prevents rapid back-and-forth
    exchanges (e.g. a question and immediate reply merged by Whisper into a single
    segment) from being attributed to only one speaker.
    """
    if not words:
        return []

    grouped: list[TranscriptSegment] = []
    cur_speaker: str | None = None
    cur_start = 0.0
    cur_end = 0.0
    cur_parts: list[str] = []
    cursor = _TurnCursor()

    def flush() -> None:
        if not cur_parts:
            return
        text = "".join(cur_parts).strip()
        if text:
            grouped.append(
                TranscriptSegment(
                    start=round(cur_start, 3),
                    end=round(max(cur_start, cur_end), 3),
                    text=text,
                    speaker=cur_speaker,
                )
            )

    for w in words:
        raw_word = w.word
        if not raw_word.strip():
            continue
        if turns:
            speaker = _pick_speaker_with_cursor(w.start, w.end, turns, cursor, nearest_max_gap=nearest_max_gap)
        else:
            speaker = None
        if not cur_parts:
            cur_speaker = speaker
            cur_start = w.start
            cur_end = w.end
            cur_parts = [raw_word]
        else:
            speaker_changed = speaker != cur_speaker
            pause_exceeded = (w.start - cur_end) > max_pause_seconds
            if speaker_changed or pause_exceeded:
                flush()
                cur_speaker = speaker
                cur_start = w.start
                cur_end = w.end
                cur_parts = [raw_word]
            else:
                cur_parts.append(raw_word)
                cur_end = max(cur_end, w.end)

    flush()
    return grouped


def _extract_turns(diarization_output: Any) -> list[SpeakerTurn]:
    """Normalize pyannote 4.x ``DiarizeOutput`` or 3.x ``Annotation`` into sorted turns."""
    annotation = getattr(diarization_output, "speaker_diarization", diarization_output)
    turns: list[SpeakerTurn] = []
    for segment, _track, label in annotation.itertracks(yield_label=True):
        turns.append(
            SpeakerTurn(
                start=round(float(segment.start), 3),
                end=round(float(segment.end), 3),
                speaker=str(label),
            )
        )
    turns.sort(key=lambda t: (t.start, t.end))
    return turns


def diarize_audio(
    audio_path: Path,
    *,
    model_name: str = DEFAULT_DIARIZATION_MODEL,
    min_speakers: int | None = None,
    max_speakers: int | None = None,
    hf_token: str | None = None,
    device: str | None = None,
) -> list[SpeakerTurn]:
    """Run pyannote speaker diarization on a 16 kHz mono WAV file."""
    reason = diarization_unavailable_reason(hf_token)
    if reason is not None:
        raise EngineUnavailableError(f"Speaker diarization is unavailable: {reason}")

    _ensure_ssl_certs()

    try:
        import torch
        from pyannote.audio import Pipeline
    except ImportError as exc:
        raise EngineUnavailableError(
            "pyannote-audio is not installed - install it with "
            "'uv sync --extra whisper --extra diarization' "
            "(or: pip install 'podcast-ctl[whisper,diarization]')"
        ) from exc
    except Exception as exc:
        raise EngineUnavailableError(
            f"pyannote-audio is installed but failed to load: {exc}. A common cause is torchcodec "
            "failing against the system FFmpeg; reinstall the diarization extra or use a matching FFmpeg build."
        ) from exc

    token = resolve_hf_token(hf_token)
    target_device = device or detect_diarization_device()

    logger.info(f"Loading diarization pipeline '{model_name}' (device={target_device})...")
    pipeline = Pipeline.from_pretrained(model_name, token=token)
    if pipeline is None:
        raise EngineUnavailableError(
            f"Failed to load diarization model '{model_name}'. "
            "Check that your HF_TOKEN is valid and you accepted the model terms on Hugging Face."
        )
    pipeline.to(torch.device(target_device))

    audio_input = load_wav_waveform(audio_path)

    diarize_kwargs: dict[str, Any] = {}
    if min_speakers is not None:
        diarize_kwargs["min_speakers"] = min_speakers
    if max_speakers is not None:
        diarize_kwargs["max_speakers"] = max_speakers

    logger.info(f"Running diarization on '{audio_path.name}' ({diarize_kwargs or 'auto speakers'})...")
    output = pipeline(audio_input, **diarize_kwargs)
    turns = _extract_turns(output)
    logger.info(f"Detected {len(turns)} speaker turn(s) across {len({t.speaker for t in turns})} speaker(s).")
    return turns
