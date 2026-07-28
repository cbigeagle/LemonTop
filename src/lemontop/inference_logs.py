from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from .models import IngestionStats

_TASK = re.compile(r"\btask\s+([0-9]+)\b", re.IGNORECASE)
_PROCESSED = re.compile(
    r"\bn_(?:prompt_)?tokens(?:_processed)?\s*=\s*([0-9]+)",
    re.IGNORECASE,
)
_PROGRESS = re.compile(r"\bprogress\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_PROGRESS_PERCENT = re.compile(
    r"prompt processing progress\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*%",
    re.IGNORECASE,
)
_ELAPSED = re.compile(r"\bt\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*s\b", re.IGNORECASE)
_PROMPT_SPEED = re.compile(
    r"/\s*([0-9]+(?:\.[0-9]+)?)\s*"
    r"(?:tokens?\s+per\s+second|tok(?:en)?s?/s|t/s)\b",
    re.IGNORECASE,
)

_INGESTION_MARKERS = (
    "prompt processing",
    "prompt evaluation",
)
_COMPLETION_MARKERS = (
    "n_decoded =",
    "generation eval time",
    "prompt eval time",
    "prompt evaluation complete",
    "prompt evaluation finished",
    "slot released",
    "request completed",
)
_UNKNOWN_TASK = "_unknown"


def _match_float(pattern: re.Pattern[str], line: str) -> float | None:
    match = pattern.search(line)
    return float(match.group(1)) if match else None


def _match_int(pattern: re.Pattern[str], line: str) -> int | None:
    match = pattern.search(line)
    return int(match.group(1)) if match else None


@dataclass(slots=True)
class _ActiveIngestion:
    task_id: str
    first_seen: float
    last_seen: float
    processed_tokens: int | None = None
    total_tokens: int | None = None
    progress_fraction: float | None = None
    tokens_per_second: float | None = None
    measured_elapsed_seconds: float | None = None


class InferenceLogParser:
    """Thread-safe state machine for llama.cpp prompt-processing log lines."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        stale_after: float = 90.0,
    ) -> None:
        self._clock = clock
        self._stale_after = stale_after
        self._active: dict[str, _ActiveIngestion] = {}
        self._lock = Lock()

    def feed(self, line: str) -> None:
        """Consume one raw Lemonade/backend log line."""
        lowered = line.lower()
        task_match = _TASK.search(line)
        task_id = task_match.group(1) if task_match else _UNKNOWN_TASK

        if any(marker in lowered for marker in _COMPLETION_MARKERS):
            self._finish(task_id)
            return

        if not any(marker in lowered for marker in _INGESTION_MARKERS):
            return

        percent = _match_float(_PROGRESS_PERCENT, line)
        progress = (
            percent / 100.0 if percent is not None else _match_float(_PROGRESS, line)
        )
        if progress is not None:
            progress = max(0.0, min(1.0, progress))
        processed = _match_int(_PROCESSED, line)
        elapsed = _match_float(_ELAPSED, line)
        speed = _match_float(_PROMPT_SPEED, line)
        now = self._clock()

        with self._lock:
            if task_id == _UNKNOWN_TASK and len(self._active) == 1:
                # Lemonade may follow a raw task line with a normalized line.
                task_id = next(iter(self._active))

            if task_id != _UNKNOWN_TASK and task_id not in self._active:
                unknown = self._active.pop(_UNKNOWN_TASK, None)
                if unknown is not None:
                    unknown.task_id = task_id
                    self._active[task_id] = unknown

            active = self._active.get(task_id)
            if active is None:
                active = _ActiveIngestion(task_id, now, now)
                self._active[task_id] = active
            elif (
                processed is not None
                and active.processed_tokens is not None
                and processed < active.processed_tokens
            ) or (
                progress is not None
                and active.progress_fraction is not None
                and progress + 0.01 < active.progress_fraction
            ):
                # llama.cpp task ids may be reused; a backwards jump starts a new prompt.
                active = _ActiveIngestion(task_id, now, now)
                self._active[task_id] = active

            active.last_seen = now
            if processed is not None:
                active.processed_tokens = processed
            if progress is not None:
                active.progress_fraction = progress
            if elapsed is not None:
                active.measured_elapsed_seconds = elapsed
            if speed is not None:
                active.tokens_per_second = speed

            if (
                active.processed_tokens is not None
                and active.progress_fraction is not None
                and active.progress_fraction > 0
            ):
                active.total_tokens = max(
                    active.processed_tokens,
                    round(active.processed_tokens / active.progress_fraction),
                )

    def snapshot(self) -> IngestionStats | None:
        """Return the newest active prompt, expiring abandoned log state."""
        now = self._clock()
        with self._lock:
            expired = [
                task_id
                for task_id, active in self._active.items()
                if now - active.last_seen > self._stale_after
            ]
            for task_id in expired:
                self._active.pop(task_id, None)
            if not self._active:
                return None

            active = max(self._active.values(), key=lambda item: item.last_seen)
            since_update = max(0.0, now - active.last_seen)
            if active.measured_elapsed_seconds is not None:
                elapsed = active.measured_elapsed_seconds + since_update
            else:
                elapsed = max(0.0, now - active.first_seen)

            progress = active.progress_fraction
            eta = (
                elapsed * (1.0 - progress) / progress
                if progress is not None and 0 < progress < 1
                else None
            )
            task_id = None if active.task_id == _UNKNOWN_TASK else active.task_id
            return IngestionStats(
                processed_tokens=active.processed_tokens,
                total_tokens=active.total_tokens,
                progress_percent=progress * 100.0 if progress is not None else None,
                tokens_per_second=active.tokens_per_second,
                elapsed_seconds=elapsed,
                eta_seconds=eta,
                task_id=task_id,
            )

    def clear(self) -> None:
        with self._lock:
            self._active.clear()

    def _finish(self, task_id: str) -> None:
        with self._lock:
            if task_id == _UNKNOWN_TASK:
                self._active.clear()
                return
            self._active.pop(task_id, None)
            # Lemonade's normalized progress line may omit the task id.
            self._active.pop(_UNKNOWN_TASK, None)
