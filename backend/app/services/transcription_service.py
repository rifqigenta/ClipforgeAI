import os
import time
import logging
from threading import Lock

from faster_whisper import WhisperModel

_model = None
_model_lock = Lock()
logger = logging.getLogger(__name__)

DEFAULT_WHISPER_MODEL = "small"
WHISPER_CPU_THREADS_ENV = "WHISPER_CPU_THREADS"
DEFAULT_MAX_WHISPER_CPU_THREADS = 4
MAX_WHISPER_CPU_THREADS = 32


def _configured_cpu_threads() -> int:
    configured = os.getenv(WHISPER_CPU_THREADS_ENV)
    if configured is None:
        available = os.cpu_count() or DEFAULT_MAX_WHISPER_CPU_THREADS
        return max(1, min(available, DEFAULT_MAX_WHISPER_CPU_THREADS))
    try:
        threads = int(configured.strip())
    except ValueError as error:
        raise RuntimeError(f"{WHISPER_CPU_THREADS_ENV} must be an integer from 1 to {MAX_WHISPER_CPU_THREADS}.") from error
    if not 1 <= threads <= MAX_WHISPER_CPU_THREADS:
        raise RuntimeError(f"{WHISPER_CPU_THREADS_ENV} must be an integer from 1 to {MAX_WHISPER_CPU_THREADS}.")
    return threads


def _configured_model_name() -> str:
    model_name = os.getenv("WHISPER_MODEL", DEFAULT_WHISPER_MODEL).strip()
    if not model_name:
        raise RuntimeError("WHISPER_MODEL must not be empty.")
    return model_name


def validate_transcription_config() -> int:
    """Validate lazy model settings without initializing or downloading Whisper."""
    _configured_model_name()
    return _configured_cpu_threads()

def get_model() -> WhisperModel:
  global _model
  
  if _model is None:
    with _model_lock:    
      if _model is None:
        model_name = _configured_model_name()
        cpu_threads = _configured_cpu_threads()
        logger.info(
            "event=whisper_model_initializing model_source=%s device=cpu compute_type=int8 cpu_threads=%d",
            "environment" if os.getenv("WHISPER_MODEL") else "default",
            cpu_threads,
        )
        _model = WhisperModel(
          model_name,
          device="cpu",
          compute_type="int8",
          cpu_threads=cpu_threads,
        )
        logger.info("event=whisper_model_ready device=cpu compute_type=int8 cpu_threads=%d", cpu_threads)
  return _model

def transcribe_audio(file_path: str, language: str = "id", hotwords: str | None = None) -> dict:
    model = get_model()
    segments, info = model.transcribe(
        file_path,
        language=language,
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=False,
        word_timestamps=True,
        hallucination_silence_threshold=2,
        hotwords=hotwords,
    )
    return {
        "language": info.language,
        "duration": round(info.duration, 2),
        "segments": [
            {
                "start": round(s.start, 2),
                "end": round(s.end, 2),
                "text": s.text.strip(),
                "words": [
                    {"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word.strip()}
                    for w in (s.words or [])
                ],
            }
            for s in segments
        ],
    }
    
if __name__ == "__main__":
    start_time = time.perf_counter()

    result = transcribe_audio("storage/test_audio.wav")

    end_time = time.perf_counter()
    elapsed = end_time - start_time

    print(f"Transcription time: {elapsed:.2f} seconds")
    print(f"Audio duration: {result['duration']} seconds")
    print(f"Segments: {len(result['segments'])}")

    total_words = sum(
        len(segment["words"])
        for segment in result["segments"]
    )

    print(f"Total words: {total_words}")
