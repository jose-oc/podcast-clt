"""Tier 3: Local Whisper Transcription Engine.

Uses `faster-whisper` for on-device inference with automatic hardware detection
(CUDA, Apple Silicon ARM, CPU) and temporary audio normalization via ffmpeg.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import platform
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx

from podcast_ctl import DEFAULT_USER_AGENT
from podcast_ctl.engines.base import (
    BaseTranscriptionEngine,
    EngineUnavailableError,
    TranscriptionEngineError,
)
from podcast_ctl.engines.diarization import (
    DEFAULT_DIARIZATION_MODEL,
    TimedWord,
    assign_speakers_to_segments,
    assign_speakers_to_words,
    diarization_unavailable_reason,
    diarize_audio,
)
from podcast_ctl.models.transcript import (
    EpisodeMetadata,
    TranscriptResult,
    TranscriptSegment,
)

logger = logging.getLogger(__name__)


def validate_whisper_device(device: str) -> str | None:
    """Return an error message if ``device`` is not supported by this CTranslate2 build."""
    dev = device.lower()
    if dev == "cpu":
        return None
    try:
        import ctranslate2
    except ImportError:
        return None
    if dev == "cuda":
        try:
            if ctranslate2.get_cuda_device_count() > 0:
                return None
        except Exception:
            pass
        return "CUDA device requested, but no CUDA GPU is available to CTranslate2. Use '--device auto' or '--device cpu'."
    if dev == "mps":
        try:
            supported = ctranslate2.get_supported_compute_types("mps")
            if supported:
                return None
        except Exception as exc:
            return (
                f"MPS device requested, but this CTranslate2 build does not support MPS ({exc}). "
                "Use '--device auto' or '--device cpu'."
            )
        return "MPS device requested, but no MPS compute types are supported. Use '--device auto' or '--device cpu'."
    return f"Unsupported device '{device}'. Choose from: auto, cpu, mps, cuda."


def detect_optimal_device_and_compute_type() -> tuple[str, str]:
    """Auto-detect optimal device ('cuda', 'mps', or 'cpu') and compute_type for faster-whisper."""
    # Check for CUDA
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:
        pass

    # Check for Apple Silicon / macOS ARM64 with CTranslate2 MPS support
    is_apple_silicon = platform.system() == "Darwin" and platform.machine() == "arm64"
    if is_apple_silicon:
        try:
            import ctranslate2

            supported = ctranslate2.get_supported_compute_types("mps")
            if supported and "float16" in supported:
                return "mps", "float16"
        except Exception:
            pass
        return "cpu", "int8"

    # Default CPU fallback
    return "cpu", "int8"


def default_compute_type_for(device: str) -> str:
    """Compute type that matches ``device`` when the caller does not choose one."""
    return "int8" if device == "cpu" else "float16"


class WhisperTranscriptionEngine(BaseTranscriptionEngine):
    """Tier 3: Local Whisper engine using faster-whisper (CTranslate2)."""

    name: str = "whisper"
    tier: str = "whisper"

    def __init__(
        self,
        default_model_size: str = "base",
        device: str | None = None,
        compute_type: str | None = None,
        download_timeout: float = 300.0,
    ) -> None:
        self.default_model_size = default_model_size
        self._custom_device = device
        self._custom_compute_type = compute_type
        self.download_timeout = download_timeout
        self._model_cache: dict[str, Any] = {}

    def is_available(self) -> bool:
        """Check if faster-whisper is installed."""
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            return False

    def unavailable_reason(self) -> str | None:
        """Explain how to install the missing faster-whisper dependency."""
        if self.is_available():
            return None
        return (
            "faster-whisper is not installed - install it with "
            "'uv sync --extra whisper' (or: pip install 'podcast-ctl[whisper]')"
        )

    def resolve_device_and_compute_type(
        self,
        device: str | None = None,
        compute_type: str | None = None,
    ) -> tuple[str, str]:
        """Pick the device/compute pair, keeping the compute type matched to the device used.

        The compute type has to follow the device that will actually run. On Apple Silicon the
        detector returns ``("mps", "float16")``; before this, an explicit ``--device cpu`` kept
        ``float16``, which CTranslate2 runs as ``float32`` on the CPU, losing the int8 path.
        """
        detected_device, detected_compute = detect_optimal_device_and_compute_type()
        resolved_device = device or self._custom_device or detected_device
        resolved_compute = compute_type or self._custom_compute_type
        if resolved_compute is not None:
            return resolved_device, resolved_compute
        if resolved_device == detected_device:
            return resolved_device, detected_compute
        return resolved_device, default_compute_type_for(resolved_device)

    def get_model(self, model_size: str, device: str, compute_type: str) -> Any:
        """Load or retrieve cached WhisperModel instance."""
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise EngineUnavailableError(
                "faster-whisper is not installed. "
                "Install it with the optional extra: pip install 'podcast-ctl[whisper]' "
                "(or `uv sync --extra whisper` from a source checkout)."
            ) from exc

        cache_key = f"{model_size}::{device}::{compute_type}"
        if cache_key not in self._model_cache:
            logger.info(f"Loading faster-whisper model '{model_size}' (device={device}, compute_type={compute_type})...")
            self._model_cache[cache_key] = WhisperModel(
                model_size,
                device=device,
                compute_type=compute_type,
            )
        return self._model_cache[cache_key]

    async def _download_audio(self, url: str, target_path: Path) -> None:
        """Stream download audio enclosure to a local file."""
        async with httpx.AsyncClient(
            timeout=self.download_timeout,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_USER_AGENT},
        ) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                with open(target_path, "wb") as f:  # noqa: ASYNC230 - streamed download; sync file write kept simple
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        f.write(chunk)

    async def _convert_to_wav(self, input_path: Path, output_wav_path: Path) -> bool:
        """Convert audio file to 16kHz mono PCM 16-bit WAV using ffmpeg if installed."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            logger.debug("ffmpeg not found on PATH; using raw audio directly with PyAV.")
            return False

        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(input_path),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(output_wav_path),
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            logger.warning(f"ffmpeg conversion failed (code {proc.returncode}): {stderr.decode('utf-8', errors='replace')}")
            return False
        return True

    def _run_transcription(
        self,
        audio_file_path: str,
        model_size: str,
        device: str,
        compute_type: str,
        language: str | None = None,
        beam_size: int = 5,
        vad_filter: bool = True,
        initial_prompt: str | None = None,
        **whisper_kwargs: Any,
    ) -> list[TranscriptSegment]:
        """Execute faster-whisper transcription in a worker thread."""
        model = self.get_model(model_size, device, compute_type)

        if initial_prompt:
            whisper_kwargs["initial_prompt"] = initial_prompt

        segments_iter, _info = model.transcribe(
            audio_file_path,
            beam_size=beam_size,
            language=language,
            vad_filter=vad_filter,
            **whisper_kwargs,
        )

        segments: list[TranscriptSegment] = []
        for seg in segments_iter:
            confidence = None
            if hasattr(seg, "avg_logprob") and seg.avg_logprob is not None:
                try:
                    confidence = round(max(0.0, min(1.0, math.exp(seg.avg_logprob))), 3)
                except OverflowError:
                    confidence = 1.0

            text = seg.text.strip()
            if text:
                segments.append(
                    TranscriptSegment(
                        start=round(seg.start, 3),
                        end=round(seg.end, 3),
                        text=text,
                        confidence=confidence,
                    )
                )

        return segments

    def _run_transcription_with_words(
        self,
        audio_file_path: str,
        model_size: str,
        device: str,
        compute_type: str,
        language: str | None = None,
        beam_size: int = 5,
        vad_filter: bool = True,
        initial_prompt: str | None = None,
        **whisper_kwargs: Any,
    ) -> tuple[list[TranscriptSegment], list[TimedWord]]:
        """Execute faster-whisper with ``word_timestamps=True`` for precise speaker splitting."""
        model = self.get_model(model_size, device, compute_type)

        if initial_prompt:
            whisper_kwargs["initial_prompt"] = initial_prompt

        segments_iter, _info = model.transcribe(
            audio_file_path,
            beam_size=beam_size,
            language=language,
            vad_filter=vad_filter,
            word_timestamps=True,
            **whisper_kwargs,
        )

        segments: list[TranscriptSegment] = []
        words: list[TimedWord] = []
        for seg in segments_iter:
            confidence = None
            if hasattr(seg, "avg_logprob") and seg.avg_logprob is not None:
                try:
                    confidence = round(max(0.0, min(1.0, math.exp(seg.avg_logprob))), 3)
                except OverflowError:
                    confidence = 1.0

            text = seg.text.strip()
            if text:
                segments.append(
                    TranscriptSegment(
                        start=round(seg.start, 3),
                        end=round(seg.end, 3),
                        text=text,
                        confidence=confidence,
                    )
                )

            seg_words = getattr(seg, "words", None) or []
            for w in seg_words:
                w_text = getattr(w, "word", "")
                if w_text and w_text.strip():
                    words.append(
                        TimedWord(
                            start=float(w.start),
                            end=float(w.end),
                            word=w_text,
                        )
                    )

        return segments, words

    async def transcribe(
        self,
        episode: EpisodeMetadata,
        **kwargs: Any,
    ) -> TranscriptResult:
        """Download audio, convert to 16kHz WAV, and run local Whisper transcription."""
        if not self.is_available():
            raise EngineUnavailableError(
                "Local Whisper engine is not available: `faster-whisper` is not installed. "
                "Install it with the optional extra: pip install 'podcast-ctl[whisper]' "
                "(or `uv sync --extra whisper` from a source checkout)."
            )

        # Device & compute type resolution
        device, compute_type = self.resolve_device_and_compute_type(
            kwargs.get("device"),
            kwargs.get("compute_type"),
        )
        model_size = kwargs.get("model_size") or self.default_model_size
        language = kwargs.get("language")
        beam_size = kwargs.get("beam_size", 5)
        keep_audio = kwargs.get("keep_audio", False)
        initial_prompt = kwargs.get("initial_prompt")
        diarize = bool(kwargs.get("diarize", False))
        min_speakers = kwargs.get("min_speakers")
        max_speakers = kwargs.get("max_speakers")
        diarize_model = kwargs.get("diarize_model") or DEFAULT_DIARIZATION_MODEL
        hf_token = kwargs.get("hf_token")
        explicit_device = kwargs.get("device")
        progress_callback = kwargs.get("progress_callback")

        if diarize:
            reason = diarization_unavailable_reason(hf_token)
            if reason is not None:
                raise EngineUnavailableError(f"Speaker diarization is unavailable: {reason}")
            if shutil.which("ffmpeg") is None:
                raise EngineUnavailableError(
                    "Speaker diarization needs ffmpeg to normalize the audio to a 16 kHz mono PCM WAV. "
                    "Install ffmpeg (macOS: 'brew install ffmpeg', Debian/Ubuntu: 'sudo apt install ffmpeg') "
                    "or re-run without --diarize."
                )

        # Audio source resolution
        local_path_arg = kwargs.get("audio_path") or kwargs.get("local_path")
        temp_dir: str | None = None
        temp_raw_file: Path | None = None
        temp_wav_file: Path | None = None
        transcribe_target_file: str | None = None

        try:
            if local_path_arg and Path(local_path_arg).exists():  # noqa: ASYNC240 - cheap metadata check
                audio_input = Path(local_path_arg)
            elif episode.audio_url and (
                episode.audio_url.startswith("http://") or episode.audio_url.startswith("https://")
            ):
                temp_dir = tempfile.mkdtemp(prefix="podcast_whisper_")
                # Determine file extension hint
                ext = ".mp3"
                url_path = episode.audio_url.split("?")[0].lower()
                for known_ext in (".mp3", ".m4a", ".wav", ".aac", ".ogg", ".flac"):
                    if url_path.endswith(known_ext):
                        ext = known_ext
                        break

                temp_raw_file = Path(temp_dir) / f"input_audio{ext}"
                logger.info(f"Downloading episode audio from {episode.audio_url}...")
                await self._download_audio(episode.audio_url, temp_raw_file)
                audio_input = temp_raw_file
            elif episode.audio_url and Path(episode.audio_url).exists():  # noqa: ASYNC240 - cheap metadata check
                audio_input = Path(episode.audio_url)
            else:
                raise TranscriptionEngineError(
                    f"No valid audio URL or local audio path found for episode '{episode.episode_title}'."
                )

            # Convert to 16kHz WAV
            if temp_dir is None:
                temp_dir = tempfile.mkdtemp(prefix="podcast_whisper_")
            temp_wav_file = Path(temp_dir) / "converted_16k.wav"

            converted = await self._convert_to_wav(audio_input, temp_wav_file)
            if converted and temp_wav_file.exists():
                transcribe_target_file = str(temp_wav_file)
            else:
                transcribe_target_file = str(audio_input)

            logger.info(f"Transcribing '{episode.episode_title}' with model '{model_size}'...")
            words: list[TimedWord] = []
            if diarize:
                segments, words = await asyncio.to_thread(
                    self._run_transcription_with_words,
                    transcribe_target_file,
                    model_size,
                    device,
                    compute_type,
                    language=language,
                    beam_size=beam_size,
                    initial_prompt=initial_prompt,
                )
            else:
                segments = await asyncio.to_thread(
                    self._run_transcription,
                    transcribe_target_file,
                    model_size,
                    device,
                    compute_type,
                    language=language,
                    beam_size=beam_size,
                    initial_prompt=initial_prompt,
                )

            if diarize:
                if not converted or not temp_wav_file.exists():
                    raise TranscriptionEngineError(
                        f"Speaker diarization needs a 16 kHz mono PCM WAV and converting '{audio_input.name}' with "
                        "ffmpeg failed. Check that ffmpeg can read the source audio (the ffmpeg error is in the log) "
                        "or re-run without --diarize."
                    )
                logger.info(f"Diarizing '{episode.episode_title}' with '{diarize_model}'...")
                if callable(progress_callback):
                    progress_callback(f"Diarizing '{episode.episode_title}'...")
                turns = await asyncio.to_thread(
                    diarize_audio,
                    temp_wav_file,
                    model_name=diarize_model,
                    min_speakers=min_speakers,
                    max_speakers=max_speakers,
                    hf_token=hf_token,
                    device=explicit_device,
                )
                if words:
                    segments = assign_speakers_to_words(words, turns)
                else:
                    segments = assign_speakers_to_segments(segments, turns)

            return TranscriptResult(
                metadata=episode,
                segments=segments,
                tier_used="whisper",
            )

        finally:
            if not keep_audio and temp_dir is not None and os.path.exists(temp_dir):  # noqa: ASYNC240 - best-effort cleanup
                try:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                except Exception as exc:
                    logger.warning(f"Failed to clean up temporary audio directory {temp_dir}: {exc}")
