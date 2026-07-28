from __future__ import annotations

import math
import random
import time
from datetime import datetime, timedelta

from .models import InferenceActivity, RequestRecord, Snapshot


class DemoCollector:
    """Deterministic-looking synthetic telemetry for UI review."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.generated = 420

    def collect(self) -> Snapshot:
        elapsed = time.monotonic() - self.started
        wave = math.sin(elapsed / 4)
        speed = 42.0 + wave * 3 + random.uniform(-1.0, 1.0)
        self.generated += max(1, round(speed))
        ram = 49.5 + wave * 1.3
        gtt = 45.8 + wave * 0.8
        now = datetime.now()
        history = [
            RequestRecord("Qwen3-32B-Q4_K_M", "live", 8192, self.generated, speed, 0.684, now),
            RequestRecord("Qwen3-32B-Q4_K_M", "done", 4096, 1248, 40.9, 0.721, now - timedelta(minutes=2)),
            RequestRecord("Qwen3-8B-Q4_1", "done", 812, 511, 91.2, 0.302, now - timedelta(minutes=5)),
        ]
        return Snapshot(
            online=True,
            server_latency_ms=10.5 + random.random() * 2,
            model="Qwen3-32B-Q4_K_M",
            backend="llamacpp:rocm",
            state="GENERATING",
            tokens_per_second=speed,
            prompt_tokens_per_second=318 + random.uniform(-8, 8),
            ttft_seconds=0.684 + random.uniform(-0.03, 0.03),
            input_tokens=8192,
            output_tokens=self.generated,
            context_used=8192 + self.generated,
            context_size=40960,
            kv_cache_gib=7.8,
            active_requests=1,
            queued_requests=0,
            cpu_percent=24 + wave * 6,
            load_avg=(3.21, 2.88, 2.41),
            ram_used_gib=ram,
            ram_total_gib=121.2,
            swap_used_gib=0,
            swap_total_gib=8,
            disk_read_mib_s=42 + wave * 12,
            disk_write_mib_s=6 + random.random() * 3,
            net_rx_mib_s=3.1 + wave,
            net_tx_mib_s=0.8 + random.random() * 0.3,
            gpu_percent=87 + wave * 6,
            npu_percent=0,
            gpu_temp_c=68 + wave * 2,
            gpu_power_w=76 + wave * 7,
            gpu_clock_mhz=2610 + wave * 120,
            vram_used_gib=1.2,
            vram_total_gib=2,
            gtt_used_gib=gtt,
            gtt_total_gib=112,
            model_storage_used_gib=217.1,
            model_storage_total_gib=1830.3,
            events=[
                f"{now:%H:%M:%S} INFO generation active · request 91c4 · {speed:.1f} tok/s",
                f"{now:%H:%M:%S} INFO prompt evaluation complete · 318 tok/s",
                f"{now:%H:%M:%S} INFO completion started · prompt 8192 tokens",
                f"{now:%H:%M:%S} WARN context usage exceeded 80% · request 8ab1",
                f"{now:%H:%M:%S} INFO model loaded · 38.2 GiB · 14.8 seconds",
            ],
            request_history=history,
            activity=InferenceActivity(
                state="GENERATING",
                output_tokens=self.generated,
                tokens_per_second=speed,
                elapsed_seconds=elapsed,
                task_id="91c4",
                context_used=8192 + self.generated,
                context_size=40960,
            ),
        )

