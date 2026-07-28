from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

import psutil

from .config import Config
from .inference_logs import InferenceLogParser
from .models import RequestRecord, Snapshot

GIB = 1024**3
MIB = 1024**2
JOURNAL_AVAILABLE = platform.system() == "Linux" and shutil.which("journalctl") is not None


def _dig(data: Any, *paths: str) -> Any:
    """Return the first non-null dotted path from a mapping."""
    for path in paths:
        node = data
        try:
            for part in path.split("."):
                node = node[int(part)] if isinstance(node, list) else node[part]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if node is not None:
            return node
    return None


def _float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _read_number(path: Path, scale: float = 1.0) -> float | None:
    try:
        return float(path.read_text(encoding="utf-8").strip()) / scale
    except (OSError, ValueError):
        return None


class LemonadeClient:
    """Small dependency-free client supporting old and current API prefixes."""

    def __init__(self, root: str, timeout: float) -> None:
        self.root = root
        self.timeout = timeout
        # ponytail: one prefix cached for the whole server. Split per-endpoint only
        # if a Lemonade release ever serves the two prefixes at the same time.
        self.prefix: str | None = None

    def get(self, endpoint: str) -> tuple[dict[str, Any], float]:
        endpoint = endpoint.lstrip("/")
        # Known-good prefix first; the others stay as fallback so an upgraded server
        # re-probes on its own. A genuinely missing endpoint never clears the cache.
        last_error: Exception | None = None
        for prefix in dict.fromkeys(p for p in (self.prefix, "/api/v1", "/v1") if p):
            started = time.perf_counter()
            request = urllib.request.Request(
                f"{self.root}{prefix}/{endpoint}",
                headers={"Accept": "application/json", "User-Agent": "LemonTop/0.1"},
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.loads(response.read())
                    self.prefix = prefix
                    return payload, (time.perf_counter() - started) * 1000
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code == 404:
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                break
        if last_error:
            raise last_error
        raise RuntimeError(f"No Lemonade endpoint found for {endpoint}")


class LiveCollector:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = LemonadeClient(config.server_url, config.timeout)
        self._previous_time = time.monotonic()
        self._disk = psutil.disk_io_counters()
        self._net = psutil.net_io_counters()
        self._history: list[RequestRecord] = []
        self._last_request_key: tuple[Any, ...] | None = None
        self._inference_logs = InferenceLogParser()
        self._previous_journal_lines: list[str] = []
        self._stream_uri: str | None = None
        self._stream_uri_lock = Lock()
        psutil.cpu_percent(interval=None)

    def collect(self) -> Snapshot:
        snapshot = Snapshot()
        self._collect_system(snapshot)
        health: dict[str, Any] = {}
        system_info: dict[str, Any] = {}
        server_stats: dict[str, Any] = {}

        try:
            health, latency = self.client.get("health")
            snapshot.online = True
            snapshot.server_latency_ms = latency
            self._update_log_stream_uri(health)
        except Exception as exc:
            snapshot.error = f"{type(exc).__name__}: {exc}"

        if snapshot.online:
            for endpoint, target in (
                ("stats", "stats"),
                ("system-stats", "system_stats"),
                ("system-info", "system_info"),
            ):
                try:
                    payload, _ = self.client.get(endpoint)
                    if target == "stats":
                        server_stats = payload
                    elif target == "system_stats":
                        self._apply_lemonade_system_stats(snapshot, payload)
                    else:
                        system_info = payload
                except Exception:
                    # Older versions may lack system-stats; local metrics remain.
                    continue

        self._apply_health(snapshot, health)
        self._apply_stats(snapshot, server_stats)
        self._apply_system_info(snapshot, system_info)
        self._collect_amd_sysfs(snapshot)
        if not self.config.no_logs:
            events = self._journal_lines()
            snapshot.events = events
            self._feed_new_journal_lines(events)
        self._apply_log_activity(snapshot)
        snapshot.request_history = list(self._history)
        return snapshot

    def _apply_log_activity(self, snapshot: Snapshot) -> None:
        """Prefer current log telemetry over stale or zero-valued aggregate stats."""
        snapshot.activity = self._inference_logs.snapshot()
        log_context_used, log_context_size = self._inference_logs.context_snapshot()
        if log_context_used is not None:
            snapshot.context_used = log_context_used
        if log_context_size is not None:
            snapshot.context_size = log_context_size
        if snapshot.activity is not None:
            activity = snapshot.activity
            snapshot.state = activity.state
            if activity.context_used is not None:
                snapshot.context_used = activity.context_used
            if activity.context_size is not None:
                snapshot.context_size = activity.context_size
            if activity.state == "INGESTING":
                snapshot.input_tokens = activity.total_tokens or activity.processed_tokens
                snapshot.prompt_tokens_per_second = activity.tokens_per_second
            elif activity.state == "GENERATING":
                snapshot.output_tokens = activity.output_tokens
                snapshot.tokens_per_second = activity.tokens_per_second

    @property
    def log_stream_uri(self) -> str | None:
        with self._stream_uri_lock:
            return self._stream_uri

    def feed_log_line(self, line: str) -> None:
        """Accept one line from Lemonade's persistent WebSocket log stream."""
        self._inference_logs.feed(line)

    def _update_log_stream_uri(self, health: dict[str, Any]) -> None:
        port = _int(_dig(health, "websocket_port", "websocket.port"))
        if port is None or port <= 0:
            return
        parsed = urlsplit(self.config.server_url)
        hostname = parsed.hostname
        if hostname is None:
            return
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        scheme = "wss" if parsed.scheme == "https" else "ws"
        uri = f"{scheme}://{hostname}:{port}/logs/stream"
        with self._stream_uri_lock:
            self._stream_uri = uri

    def _feed_new_journal_lines(self, lines: list[str]) -> None:
        """Feed only the unseen suffix of journalctl's rolling tail."""
        previous = self._previous_journal_lines
        overlap = next(
            length
            for length in range(min(len(previous), len(lines)), -1, -1)
            if previous[len(previous) - length :] == lines[:length]
        )
        for line in lines[overlap:]:
            self._inference_logs.feed(line)
        self._previous_journal_lines = list(lines)

    def _collect_system(self, snapshot: Snapshot) -> None:
        now = time.monotonic()
        elapsed = max(now - self._previous_time, 0.001)
        memory = psutil.virtual_memory()
        swap = psutil.swap_memory()
        snapshot.cpu_percent = psutil.cpu_percent(interval=None)
        snapshot.ram_used_gib = (memory.total - memory.available) / GIB
        snapshot.ram_total_gib = memory.total / GIB
        snapshot.swap_used_gib = swap.used / GIB
        snapshot.swap_total_gib = swap.total / GIB
        try:
            snapshot.load_avg = tuple(float(v) for v in os.getloadavg())
        except (AttributeError, OSError):
            snapshot.load_avg = None

        disk = psutil.disk_io_counters()
        net = psutil.net_io_counters()
        if disk and self._disk:
            snapshot.disk_read_mib_s = max(0, disk.read_bytes - self._disk.read_bytes) / elapsed / MIB
            snapshot.disk_write_mib_s = max(0, disk.write_bytes - self._disk.write_bytes) / elapsed / MIB
        if net and self._net:
            snapshot.net_rx_mib_s = max(0, net.bytes_recv - self._net.bytes_recv) / elapsed / MIB
            snapshot.net_tx_mib_s = max(0, net.bytes_sent - self._net.bytes_sent) / elapsed / MIB
        self._previous_time, self._disk, self._net = now, disk, net

    @staticmethod
    def _apply_lemonade_system_stats(snapshot: Snapshot, data: dict[str, Any]) -> None:
        # Prefer server-provided accelerator data; retain psutil as system fallback.
        # `is not None`, not `or`: an idle GPU/NPU reports 0.0, which is a real reading.
        for field, key in (
            ("gpu_percent", "gpu_percent"),
            ("npu_percent", "npu_percent"),
            ("vram_used_gib", "vram_gb"),
        ):
            value = _float(data.get(key))
            if value is not None:
                setattr(snapshot, field, value)

    @staticmethod
    def _apply_health(snapshot: Snapshot, data: dict[str, Any]) -> None:
        loaded = _dig(
            data,
            "model_loaded",
            "model",
            "loaded_model",
            "models.0.id",
            "models.0.model_name",
        )
        if isinstance(loaded, bool):
            snapshot.state = "READY" if loaded else "IDLE"
        elif loaded:
            snapshot.model = str(loaded)
            snapshot.state = "READY"
        model_name = _dig(data, "model_name", "model_id", "loaded_models.0.model_name")
        if model_name:
            snapshot.model = str(model_name)
        backend = _dig(data, "backend", "recipe", "loaded_models.0.recipe")
        if backend:
            snapshot.backend = str(backend)
        active = _int(_dig(data, "active_requests", "requests.active"))
        queued = _int(_dig(data, "queued_requests", "queue_size", "requests.queued"))
        snapshot.active_requests = active
        snapshot.queued_requests = queued
        if active and active > 0:
            snapshot.state = "PROCESSING"

    def _apply_stats(self, snapshot: Snapshot, data: dict[str, Any]) -> None:
        snapshot.tokens_per_second = _float(
            _dig(data, "tokens_per_second", "decode_tokens_per_second", "generation_tokens_per_second")
        )
        snapshot.prompt_tokens_per_second = _float(
            _dig(data, "prompt_tokens_per_second", "prefill_tokens_per_second", "prompt_eval_tokens_per_second")
        )
        snapshot.ttft_seconds = _float(_dig(data, "time_to_first_token", "ttft"))
        snapshot.input_tokens = _int(_dig(data, "input_tokens", "usage.prompt_tokens"))
        snapshot.output_tokens = _int(_dig(data, "output_tokens", "usage.completion_tokens"))
        snapshot.context_used = _int(
            _dig(data, "context_used", "context_tokens", "prompt_tokens", "input_tokens")
        )
        snapshot.context_size = _int(
            _dig(data, "context_size", "context_length", "n_ctx", "model_context_size")
        )
        kv_bytes = _float(_dig(data, "kv_cache_bytes", "kv_cache_size_bytes"))
        kv_gib = _float(_dig(data, "kv_cache_gb", "kv_cache_gib"))
        snapshot.kv_cache_gib = kv_bytes / GIB if kv_bytes is not None else kv_gib
        model = _dig(data, "model", "model_name", "model_id")
        if model:
            snapshot.model = str(model)
        if snapshot.output_tokens and snapshot.output_tokens > 0:
            snapshot.state = "GENERATING" if snapshot.active_requests else "LAST REQUEST"

        if data:
            key = (
                snapshot.model,
                snapshot.input_tokens,
                snapshot.output_tokens,
                snapshot.tokens_per_second,
                snapshot.ttft_seconds,
            )
            # ponytail: /stats is an aggregate with no request id, so two identical
            # back-to-back requests collapse into one row. Needs a real per-request
            # API to fix; nothing client-side can tell them apart.
            if key != self._last_request_key:
                record = RequestRecord(
                    model=snapshot.model or "unknown",
                    state="live" if snapshot.state == "GENERATING" else "done",
                    input_tokens=snapshot.input_tokens,
                    output_tokens=snapshot.output_tokens,
                    tokens_per_second=snapshot.tokens_per_second,
                    ttft_seconds=snapshot.ttft_seconds,
                )
                if self._history and self._history[0].state == "live":
                    # Same in-flight request: refresh the row instead of stacking
                    # a new one per poll on servers that stream live counters.
                    record.observed_at = self._history[0].observed_at
                    self._history[0] = record
                else:
                    self._history.insert(0, record)
                    self._history = self._history[:8]
                self._last_request_key = key

    @staticmethod
    def _apply_system_info(snapshot: Snapshot, data: dict[str, Any]) -> None:
        gpu = _dig(data, "devices.amd_gpu.0")
        if isinstance(gpu, dict):
            snapshot.vram_total_gib = _float(gpu.get("vram_gb"))
            snapshot.gtt_total_gib = _float(gpu.get("virtual_mem_gb"))
        storage = data.get("model_storage", {})
        if isinstance(storage, dict):
            used = _float(storage.get("used_bytes"))
            total = _float(storage.get("total_bytes"))
            snapshot.model_storage_used_gib = used / GIB if used is not None else None
            snapshot.model_storage_total_gib = total / GIB if total is not None else None
        recipes = data.get("recipes", {})
        if snapshot.backend and isinstance(recipes, dict):
            recipe = recipes.get(snapshot.backend, {})
            backend_name = _dig(recipe, "default_backend")
            if backend_name:
                snapshot.backend = f"{snapshot.backend}:{backend_name}"

    @staticmethod
    def _collect_amd_sysfs(snapshot: Snapshot) -> None:
        for device in sorted(Path("/sys/class/drm").glob("card*/device")):
            vendor = ""
            try:
                vendor = (device / "vendor").read_text(encoding="utf-8").strip().lower()
            except OSError:
                pass
            if vendor not in ("0x1002", ""):
                continue
            busy = _read_number(device / "gpu_busy_percent")
            vram_used = _read_number(device / "mem_info_vram_used", GIB)
            vram_total = _read_number(device / "mem_info_vram_total", GIB)
            gtt_used = _read_number(device / "mem_info_gtt_used", GIB)
            gtt_total = _read_number(device / "mem_info_gtt_total", GIB)
            if not any(value is not None for value in (busy, vram_used, gtt_used, gtt_total)):
                continue
            snapshot.gpu_percent = busy if busy is not None else snapshot.gpu_percent
            snapshot.vram_used_gib = vram_used if vram_used is not None else snapshot.vram_used_gib
            snapshot.vram_total_gib = vram_total if vram_total is not None else snapshot.vram_total_gib
            snapshot.gtt_used_gib = gtt_used if gtt_used is not None else snapshot.gtt_used_gib
            snapshot.gtt_total_gib = gtt_total if gtt_total is not None else snapshot.gtt_total_gib

            for hwmon in device.glob("hwmon/hwmon*"):
                temp = _read_number(hwmon / "temp1_input", 1000)
                power = _read_number(hwmon / "power1_average", 1_000_000)
                snapshot.gpu_temp_c = temp if temp is not None else snapshot.gpu_temp_c
                snapshot.gpu_power_w = power if power is not None else snapshot.gpu_power_w
            try:
                clocks = (device / "pp_dpm_sclk").read_text(encoding="utf-8")
                active = re.search(r"(\d+)\s*Mhz\s*\*", clocks, re.IGNORECASE)
                if active:
                    snapshot.gpu_clock_mhz = float(active.group(1))
            except OSError:
                pass
            break

    def _journal_lines(self) -> list[str]:
        if not JOURNAL_AVAILABLE:
            return []
        command = [
            "journalctl",
            "-u",
            self.config.service,
            "-n",
            "8",
            "--no-pager",
            "-o",
            "short-iso",
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.config.timeout,
                check=False,
            )
            if result.returncode == 0:
                return [line for line in result.stdout.splitlines() if line.strip()][-8:]
            return [f"journalctl unavailable: {result.stderr.strip() or 'permission denied'}"]
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            return [f"journalctl unavailable: {exc}"]

