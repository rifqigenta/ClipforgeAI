"""Bounded process-local retrieval for completed transcription job results."""

from collections import OrderedDict
from threading import RLock


MAX_TRANSCRIPTION_RESULTS = 10


class TranscriptionResultStore:
    """Keep recent results available to the API without retaining them indefinitely."""

    def __init__(self, max_results: int = MAX_TRANSCRIPTION_RESULTS):
        if max_results < 1:
            raise ValueError("Transcription result capacity must be positive.")
        self._max_results = max_results
        self._results: OrderedDict[str, dict] = OrderedDict()
        self._lock = RLock()

    def put(self, job_id: str, result: dict) -> None:
        if not isinstance(job_id, str) or not job_id or not isinstance(result, dict):
            raise ValueError("Transcription result reference is invalid.")
        with self._lock:
            self._results.pop(job_id, None)
            self._results[job_id] = result
            while len(self._results) > self._max_results:
                self._results.popitem(last=False)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            result = self._results.get(job_id)
            return result

    def delete(self, job_id: str) -> None:
        with self._lock:
            self._results.pop(job_id, None)
