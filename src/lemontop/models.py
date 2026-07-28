from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(slots=True)
class RequestRecord:
    model: str
    state: str
    input_tokens: int | None
    output_tokens: int | None
    tokens_per_second: float | None
    ttft_seconds: float | None
    observed_at: datetime = field(default_factory=datetime.now)


@dataclass(slots=True)
class InferenceActivity:
    """Live phase-aware inference telemetry recovered from backend logs."""

    state: str = "PROCESSING"
    processed_tokens: int | None = None
    total_tokens: int | None = None
    output_tokens: int | None = None
    progress_percent: float | None = None
    tokens_per_second: float | None = None
    elapsed_seconds: float | None = None
    eta_seconds: float | None = None
    task_id: str | None = None
    context_used: int | None = None
    context_size: int | None = None


# Compatibility for code importing the original prompt-only model.
IngestionStats = InferenceActivity


@dataclass(slots=True)
class Snapshot:
    timestamp: datetime = field(default_factory=datetime.now)
    online: bool = False
    server_latency_ms: float | None = None
    error: str | None = None
    model: str | None = None
    backend: str | None = None
    state: str = "IDLE"
    tokens_per_second: float | None = None
    prompt_tokens_per_second: float | None = None
    ttft_seconds: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    context_used: int | None = None
    context_size: int | None = None
    kv_cache_gib: float | None = None
    active_requests: int | None = None
    queued_requests: int | None = None
    cpu_percent: float | None = None
    load_avg: tuple[float, float, float] | None = None
    ram_used_gib: float | None = None
    ram_total_gib: float | None = None
    swap_used_gib: float | None = None
    swap_total_gib: float | None = None
    disk_read_mib_s: float | None = None
    disk_write_mib_s: float | None = None
    net_rx_mib_s: float | None = None
    net_tx_mib_s: float | None = None
    gpu_percent: float | None = None
    npu_percent: float | None = None
    gpu_temp_c: float | None = None
    gpu_power_w: float | None = None
    gpu_clock_mhz: float | None = None
    vram_used_gib: float | None = None
    vram_total_gib: float | None = None
    gtt_used_gib: float | None = None
    gtt_total_gib: float | None = None
    model_storage_used_gib: float | None = None
    model_storage_total_gib: float | None = None
    events: list[str] = field(default_factory=list)
    request_history: list[RequestRecord] = field(default_factory=list)
    activity: InferenceActivity | None = None

