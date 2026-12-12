import os
import time
from threading import Lock

from faster_whisper import WhisperModel

_model = None
_model_lock = Lock()

def get_model() -> WhisperModel:
  global _model
  
  if _model is None:
    with _model_lock:    
      if _model is None:
        print("[Whisper] Initializing model...")
        _model = WhisperModel(
          os.getenv("WHISPER_MODEL", "small"),
          device="cpu",
          compute_type="int8",
          cpu_threads=os.cpu_count() or 4,
        )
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