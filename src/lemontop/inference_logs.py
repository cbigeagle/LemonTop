from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from .models import InferenceActivity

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
_DECODED = re.compile(r"\bn_decoded\s*=\s*([0-9]+)", re.IGNORECASE)
_GENERATION_SPEED = re.compile(
    r"\btg(_3s)?\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*t/s\b",
    re.IGNORECASE,
)
_FINAL_EVAL = re.compile(
    r"\beval time\s*=\s*[0-9.]+\s*ms\s*/\s*([0-9]+)\s*tokens?.*?,\s*"
    r"([0-9]+(?:\.[0-9]+)?)\s*tokens?\s+per\s+second",
    re.IGNORECASE,
)
_CONTEXT_TOKENS = re.compile(r"\bn_tokens\s*=\s*([0-9]+)", re.IGNORECASE)
_CONTEXT_PAST = re.compile(r"\bn_past\s*=\s*([0-9]+)", re.IGNORECASE)
_RUNTIME_CONTEXT = re.compile(
    r"\bn_ctx(?:_slot)?\s*=\s*([0-9]+)",
    re.IGNORECASE,
)
_LIMIT_CONTEXT = re.compile(
    r"\blimits?\s*:.*?\b([0-9]+(?:\.[0-9]+)?)\s+tokens?\b",
    re.IGNORECASE,
)

_INGESTION_MARKERS = (
    "prompt processing",
    "prompt evaluation",
)
_REQUEST_END_MARKERS = (
    "slot released",
    "slot release:",
    "stop processing:",
    "streaming completed",
    "done request:",
    "request completed",
)
_GENERIC_ACTIVITY_MARKERS = (
    " - streaming",
    "processing task",
)
_CONTEXT_CHECKPOINT_MARKERS = (
    "created context checkpoint",
    "restored context checkpoint",
)
_UNKNOWN_TASK = "_unknown"


def _match_float(pattern: re.Pattern[str], line: str) -> float | None:
    match = pattern.search(line)
    return float(match.group(1)) if match else None


def _match_int(pattern: re.Pattern[str], line: str) -> int | None:
    match = pattern.search(line)
    return int(match.group(1)) if match else None


@dataclass(slots=True)
class _ActiveActivity:
    task_id: str
    first_seen: float
    last_seen: float
    phase_started: float
    state: str = "PROCESSING"
    processed_tokens: int | None = None
    total_tokens: int | None = None
    output_tokens: int | None = None
    progress_fraction: float | None = None
    tokens_per_second: float | None = None
    measured_elapsed_seconds: float | None = None
    context_base: int = 0
    context_used: int | None = None


class InferenceLogParser:
    """Thread-safe state machine for live inference and context log lines."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        stale_after: float = 90.0,
    ) -> None:
        self._clock = clock
        self._stale_after = stale_after
        self._active: dict[str, _ActiveActivity] = {}
        self._runtime_context_size: int | None = None
        self._last_context_used: int | None = None
        self._lock = Lock()

    def feed(self, line: str) -> None:
        """Consume one raw Lemonade/backend log line."""
        lowered = line.lower()
        task_match = _TASK.search(line)
        task_id = task_match.group(1) if task_match else _UNKNOWN_TASK

        runtime_context = _match_int(_RUNTIME_CONTEXT, line)
        limit_context = _match_float(_LIMIT_CONTEXT, line)
        with self._lock:
            if runtime_context is not None:
                self._runtime_context_size = runtime_context
            if limit_context is not None:
                self._runtime_context_size = round(limit_context)

        checkpoint_tokens = (
            _match_int(_CONTEXT_TOKENS, line)
            if any(marker in lowered for marker in _CONTEXT_CHECKPOINT_MARKERS)
            or "stop processing:" in lowered
            or "slot decode token" in lowered
            else None
        )
        context_past = _match_int(_CONTEXT_PAST, line)
        if checkpoint_tokens is not None or context_past is not None:
            absolute_context = checkpoint_tokens if checkpoint_tokens is not None else context_past
            self._update_context(task_id, absolute_context, "restored" in lowered)

        if "context" in lowered and any(
            marker in lowered
            for marker in ("limit", "exceed", "too large", "not enough", "maximum")
        ):
            self._mark_context_limit(task_id)

        decoded = _match_int(_DECODED, line)
        generation_matches = _GENERATION_SPEED.findall(line)
        final_eval = (
            _FINAL_EVAL.search(line) if "prompt eval time" not in lowered else None
        )
        if decoded is not None or generation_matches or final_eval:
            output_tokens = decoded
            speed = None
            if generation_matches:
                # llama.cpp emits cumulative tg and a more useful rolling tg_3s;
                # use the rolling value when both are present.
                rolling = [float(value) for suffix, value in generation_matches if suffix]
                speed = rolling[-1] if rolling else float(generation_matches[-1][1])
            if final_eval is not None:
                output_tokens = int(final_eval.group(1))
                speed = float(final_eval.group(2))
            self._mark_generation(task_id, output_tokens, speed)
            return

        if any(marker in lowered for marker in _REQUEST_END_MARKERS):
            self._finish(task_id)
            return

        if any(marker in lowered for marker in _INGESTION_MARKERS):
            percent = _match_float(_PROGRESS_PERCENT, line)
            progress = (
                percent / 100.0 if percent is not None else _match_float(_PROGRESS, line)
            )
            if progress is not None:
                progress = max(0.0, min(1.0, progress))
            self._mark_ingestion(
                task_id,
                _match_int(_PROCESSED, line),
                progress,
                _match_float(_ELAPSED, line),
                _match_float(_PROMPT_SPEED, line),
            )
            return

        if any(marker in lowered for marker in _GENERIC_ACTIVITY_MARKERS):
            self._ensure_activity(task_id)

    def _activity_locked(self, task_id: str, now: float) -> _ActiveActivity:
        if task_id == _UNKNOWN_TASK and len(self._active) == 1:
            task_id = next(iter(self._active))
        if task_id != _UNKNOWN_TASK and task_id not in self._active:
            unknown = self._active.pop(_UNKNOWN_TASK, None)
            if unknown is not None:
                unknown.task_id = task_id
                self._active[task_id] = unknown
        active = self._active.get(task_id)
        if active is None:
            active = _ActiveActivity(task_id, now, now, now)
            self._active[task_id] = active
        return active

    def _ensure_activity(self, task_id: str) -> None:
        now = self._clock()
        with self._lock:
            active = self._activity_locked(task_id, now)
            active.last_seen = now

    def _mark_ingestion(
        self,
        task_id: str,
        processed: int | None,
        progress: float | None,
        elapsed: float | None,
        speed: float | None,
    ) -> None:
        now = self._clock()
        with self._lock:
            active = self._activity_locked(task_id, now)
            if (
                processed is not None
                and active.processed_tokens is not None
                and processed < active.processed_tokens
            ) or (
                progress is not None
                and active.progress_fraction is not None
                and progress + 0.01 < active.progress_fraction
            ):
                # llama.cpp task ids may be reused; a backwards jump starts a new prompt.
                key = active.task_id
                active = _ActiveActivity(key, now, now, now, state="INGESTING")
                self._active[key] = active

            if active.state != "INGESTING":
                active.state = "INGESTING"
                active.phase_started = now
            active.last_seen = now
            if processed is not None:
                active.processed_tokens = processed
                active.context_used = active.context_base + processed
                self._last_context_used = active.context_used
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

    def _mark_generation(
        self, task_id: str, output_tokens: int | None, speed: float | None
    ) -> None:
        now = self._clock()
        with self._lock:
            active = self._activity_locked(task_id, now)
            if active.state != "GENERATING":
                active.state = "GENERATING"
                active.phase_started = now
                active.measured_elapsed_seconds = None
                active.context_base = (
                    active.context_used
                    if active.context_used is not None
                    else self._last_context_used or 0
                )
            active.last_seen = now
            if output_tokens is not None:
                active.output_tokens = output_tokens
                active.context_used = active.context_base + output_tokens
                self._last_context_used = active.context_used
            if speed is not None:
                active.tokens_per_second = speed

    def _update_context(
        self, task_id: str, context_tokens: int | None, restored: bool
    ) -> None:
        if context_tokens is None:
            return
        now = self._clock()
        with self._lock:
            self._last_context_used = context_tokens
            if task_id != _UNKNOWN_TASK or self._active:
                active = self._activity_locked(task_id, now)
                active.context_used = context_tokens
                if restored:
                    active.context_base = context_tokens

    def _mark_context_limit(self, task_id: str) -> None:
        now = self._clock()
        with self._lock:
            active = self._activity_locked(task_id, now)
            active.state = "CONTEXT LIMIT"
            active.phase_started = now
            active.last_seen = now

    def snapshot(self) -> InferenceActivity | None:
        """Return the newest active phase, expiring abandoned log state."""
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

            progress = active.progress_fraction if active.state == "INGESTING" else None
            eta = (
                elapsed * (1.0 - progress) / progress
                if progress is not None and 0 < progress < 1
                else None
            )
            task_id = None if active.task_id == _UNKNOWN_TASK else active.task_id
            return InferenceActivity(
                state=active.state,
                processed_tokens=active.processed_tokens,
                total_tokens=active.total_tokens,
                output_tokens=active.output_tokens,
                progress_percent=progress * 100.0 if progress is not None else None,
                tokens_per_second=active.tokens_per_second,
                elapsed_seconds=elapsed,
                eta_seconds=eta,
                task_id=task_id,
                context_used=active.context_used or self._last_context_used,
                context_size=self._runtime_context_size,
            )

    def context_snapshot(self) -> tuple[int | None, int | None]:
        """Return the latest absolute context use and best reported runtime limit."""
        with self._lock:
            return (
                self._last_context_used,
                self._runtime_context_size,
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
