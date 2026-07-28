from __future__ import annotations

import asyncio
import json
import platform
from collections import deque
from typing import Any

import websockets
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Footer, RichLog, Static

from .collector import LiveCollector
from .config import Config, parse_args
from .demo import DemoCollector
from .formatting import duration, number, percent, progress, ratio, sparkline
from .models import Snapshot


def _compact_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return duration(seconds)
    minutes, whole_seconds = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {whole_seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _log_entries(payload: Any) -> list[tuple[int | None, str]]:
    """Normalize Lemonade log snapshot and live-entry messages."""
    if not isinstance(payload, dict):
        return []
    message_type = payload.get("type")
    if message_type == "logs.snapshot":
        raw_entries = payload.get("entries", [])
    elif message_type == "logs.entry":
        raw_entries = [payload.get("entry")]
    else:
        return []

    entries: list[tuple[int | None, str]] = []
    for raw_entry in raw_entries if isinstance(raw_entries, list) else []:
        if not isinstance(raw_entry, dict):
            continue
        line = raw_entry.get("line")
        if not isinstance(line, str):
            continue
        sequence = raw_entry.get("seq")
        entries.append((sequence if isinstance(sequence, int) else None, line))
    return entries


def _contrast_ratio(foreground: str, background: str) -> float:
    """Return WCAG contrast for opaque #RRGGBB colors, or zero otherwise."""

    def luminance(color: str) -> float:
        if len(color) != 7 or not color.startswith("#"):
            raise ValueError(color)
        channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
            for value in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    try:
        lighter, darker = sorted(
            (luminance(foreground), luminance(background)), reverse=True
        )
    except (ValueError, TypeError):
        return 0.0
    return (lighter + 0.05) / (darker + 0.05)


class Panel(Static):
    """Bordered metric panel with a title drawn into the border."""

    def __init__(self, title: str, *, id: str) -> None:
        # classes="panel" is what actually applies the .panel border; without it the
        # rule matched nothing and every metric panel rendered borderless.
        super().__init__("", id=id, classes="panel")
        self.border_title = title


class LemonTop(App[None]):
    TITLE = "LemonTop"
    SUB_TITLE = "Lemonade Server monitor"

    CSS = """
    Screen {
        background: $background;
        color: $foreground;
    }
    #topbar {
        height: 3;
        padding: 0 1;
        background: $panel;
        border-bottom: solid $text-primary;
        content-align: left middle;
    }
    #status {
        width: 1fr;
        text-align: right;
    }
    #main {
        height: 1fr;
        padding: 0 1;
    }
    .row {
        min-height: 0;
    }
    #primary-row {
        height: 16;
    }
    #secondary-row {
        height: 14;
    }
    #events-row {
        height: 1fr;
        min-height: 6;
    }
    .panel {
        border: round $text-primary;
        background: $surface;
        padding: 0 1;
        margin: 0 1 1 0;
        height: 100%;
    }
    DataTable:focus, RichLog:focus {
        border: double $text-primary;
    }
    #inference {
        width: 2fr;
    }
    #accelerator {
        width: 1fr;
    }
    #system, #service {
        width: 1fr;
    }
    #requests {
        width: 2fr;
    }
    #events {
        width: 1fr;
        height: 100%;
        border: round $text-primary;
        background: $surface;
        margin: 0 1 1 0;
        padding: 0 1;
    }
    DataTable {
        border: round $text-primary;
        background: $surface;
        margin: 0 1 1 0;
        height: 100%;
    }
    DataTable > .datatable--header {
        background: $primary-muted;
        color: $text-primary;
        text-style: bold;
    }
    Footer {
        background: $panel;
    }
    """

    BINDINGS = [
        ("q", "quit", "Quit"),
        ("p", "pause", "Pause"),
        ("r", "refresh_now", "Refresh"),
        ("l", "focus_logs", "Logs"),
        ("t", "focus_requests", "Requests"),
        ("?", "help", "Help"),
    ]

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self.collector: Any = DemoCollector() if config.demo else LiveCollector(config)
        self.paused = False
        self.refreshing = False
        self.tps_history: deque[float | None] = deque(maxlen=60)
        self.gpu_history: deque[float | None] = deque(maxlen=60)
        self.last_snapshot: Snapshot | None = None
        self.last_events: list[str] = []
        self.log_stream_task: asyncio.Task[None] | None = None
        self.tps_activity_key: tuple[str, str | None] | None = None

    def _theme_palette(self) -> dict[str, str]:
        """Resolve Rich markup colors against the active Textual theme."""
        if self.theme == "textual-ansi":
            return {
                "label": "ansi_default",
                "model": "ansi_bright_cyan",
                "brand": "ansi_bright_yellow",
                "bar": "ansi_cyan",
                "success": "ansi_bright_green",
                "warning": "ansi_bright_yellow",
                "error": "ansi_bright_red",
            }

        variables = self.get_css_variables()
        backgrounds = [
            variables[name]
            for name in ("background", "surface", "panel")
            if name in variables
        ]

        def accessible(name: str, threshold: float = 4.5) -> str:
            candidates = [
                variables.get(name, ""),
                variables.get("text-primary", ""),
                variables.get("foreground", ""),
            ]
            scored = [
                (
                    min(_contrast_ratio(candidate, background) for background in backgrounds),
                    candidate,
                )
                for candidate in dict.fromkeys(candidates)
                if candidate and backgrounds
            ]
            for score, candidate in scored:
                if score >= threshold:
                    return candidate
            return max(scored, default=(0.0, "white"))[1]

        return {
            "label": accessible("foreground"),
            "model": accessible("text-primary"),
            "brand": accessible("text-warning"),
            "bar": accessible("text-primary", 3.0),
            "success": accessible("text-success"),
            "warning": accessible("text-warning"),
            "error": accessible("text-error"),
        }

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static("[bold]🍋 LemonTop[/]  starting…", id="identity")
            yield Static("● CONNECTING", id="status")
        with Vertical(id="main"):
            with Horizontal(id="primary-row", classes="row"):
                yield Panel("INFERENCE", id="inference")
                yield Panel("GPU / APU", id="accelerator")
            with Horizontal(id="secondary-row", classes="row"):
                yield Panel("SYSTEM", id="system")
                yield Panel("LEMONADE", id="service")
                yield DataTable(id="requests", zebra_stripes=True)
            with Horizontal(id="events-row", classes="row"):
                yield RichLog(id="events", highlight=True, markup=True, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#requests", DataTable)
        table.cursor_type = "row"
        table.border_title = "REQUESTS"
        table.add_columns("TIME", "MODEL", "STATE", "IN", "OUT", "TOK/S", "TTFT")
        log = self.query_one("#events", RichLog)
        log.border_title = "EVENTS / JOURNAL"
        log.write("Waiting for journal events…")
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        self.set_interval(self.config.refresh, self.refresh_snapshot)
        self.call_later(self.refresh_snapshot)
        if isinstance(self.collector, LiveCollector) and not self.config.no_logs:
            self.log_stream_task = asyncio.create_task(self._stream_lemonade_logs())

    def on_unmount(self) -> None:
        if self.log_stream_task is not None:
            self.log_stream_task.cancel()

    async def _stream_lemonade_logs(self) -> None:
        """Subscribe to Lemonade logs and forward backend lines to the parser."""
        collector = self.collector
        if not isinstance(collector, LiveCollector):
            return

        last_sequence: int | None = None
        active_uri: str | None = None
        reconnect_delay = min(2.0, max(0.5, self.config.refresh))
        while True:
            uri = collector.log_stream_uri
            if uri is None:
                await asyncio.sleep(reconnect_delay)
                continue
            if uri != active_uri:
                active_uri = uri
                last_sequence = None

            try:
                async with websockets.connect(
                    uri,
                    open_timeout=max(2.0, self.config.timeout),
                    close_timeout=max(2.0, self.config.timeout),
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=2**20,
                ) as socket:
                    subscription = {"type": "logs.subscribe", "after_seq": last_sequence}
                    await socket.send(json.dumps(subscription))
                    async for raw_message in socket:
                        try:
                            payload = json.loads(raw_message)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        for sequence, line in _log_entries(payload):
                            if (
                                sequence is not None
                                and last_sequence is not None
                                and sequence <= last_sequence
                            ):
                                continue
                            collector.feed_log_line(line)
                            if sequence is not None:
                                last_sequence = sequence
                await asyncio.sleep(reconnect_delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Journal parsing remains active while the optional stream reconnects.
                await asyncio.sleep(reconnect_delay)

    def _on_theme_changed(self, _theme: Any) -> None:
        """Rebuild Rich markup immediately, including while polling is paused."""
        if self.last_snapshot is not None:
            self._render_snapshot(self.last_snapshot)

    async def refresh_snapshot(self) -> None:
        if self.paused or self.refreshing:
            return
        self.refreshing = True
        try:
            snapshot = await asyncio.to_thread(self.collector.collect)
            activity_key = (
                (snapshot.activity.state, snapshot.activity.task_id)
                if snapshot.activity is not None
                else (snapshot.state, None)
            )
            if activity_key != self.tps_activity_key:
                self.tps_history.clear()
                self.tps_activity_key = activity_key
            activity_speed = (
                snapshot.activity.tokens_per_second
                if snapshot.activity is not None
                else snapshot.tokens_per_second
            )
            # Sample only on fresh data; a re-render (pause, resize) must not
            # append a duplicate point to the 60-sample graphs.
            self.tps_history.append(activity_speed)
            self.gpu_history.append(snapshot.gpu_percent)
            self._render_snapshot(snapshot)
        except Exception as exc:
            colors = self._theme_palette()
            self.query_one("#status", Static).update(
                f"[bold {colors['error']}]● COLLECTOR ERROR[/] "
                f"[{colors['label']}]{escape(str(exc))}[/]"
            )
        finally:
            self.refreshing = False

    def _render_snapshot(self, s: Snapshot) -> None:
        self.last_snapshot = s
        colors = self._theme_palette()
        label = colors["label"]
        model = colors["model"]
        brand = colors["brand"]
        bar = colors["bar"]
        success = colors["success"]
        warning = colors["warning"]
        error_color = colors["error"]
        mode = "DEMO" if self.config.demo else self.config.server_url
        self.query_one("#identity", Static).update(
            f"[bold {brand}]🍋 LemonTop[/]  [{model}]{escape(mode)}[/]  "
            f"[{label}]{platform.node() or 'localhost'} · {s.timestamp:%H:%M:%S}[/]"
        )
        if s.online:
            state = f"[bold {success}]● HEALTHY[/]"
        else:
            state = f"[bold {error_color}]● OFFLINE[/]"
        latency = number(s.server_latency_ms, " ms", 0)
        paused = f"  [{warning}]PAUSED[/]" if self.paused else ""
        self.query_one("#status", Static).update(
            f"{state}  [{label}]{escape(s.backend or 'backend —')} · API {latency}[/]{paused}"
        )

        ctx_pct = (
            s.context_used / s.context_size * 100
            if s.context_used is not None and s.context_size
            else None
        )
        if s.activity is not None:
            activity = s.activity
            task = f" · task {activity.task_id}" if activity.task_id else ""
            if activity.state == "INGESTING":
                phase_tokens = (
                    f"{number(activity.processed_tokens)} / "
                    f"{number(activity.total_tokens)} tok"
                    if activity.processed_tokens is not None
                    or activity.total_tokens is not None
                    else "—"
                )
                if activity.total_tokens:
                    phase_bar = progress(
                        activity.processed_tokens, activity.total_tokens, 30
                    )
                else:
                    phase_bar = progress(activity.progress_percent, 100, 30)
                activity_details = (
                    f"[{label}]Prompt[/] {phase_tokens} · "
                    f"{number(activity.progress_percent, '%', 0)}\n"
                    f"[{bar}]{phase_bar}[/]\n"
                    f"[{label}]Prompt speed[/] [bold {success}]"
                    f"{number(activity.tokens_per_second, ' tok/s')}[/]\n"
                    f"[{label}]Elapsed[/] {_compact_duration(activity.elapsed_seconds)} · "
                    f"[{label}]ETA[/] {_compact_duration(activity.eta_seconds)}"
                )
            elif activity.state == "GENERATING":
                activity_details = (
                    f"[{label}]Output[/] {number(activity.output_tokens)} tokens\n"
                    f"[{label}]Output speed[/] [bold {success}]"
                    f"{number(activity.tokens_per_second, ' tok/s')}[/]\n"
                    f"[{label}]Elapsed[/] {_compact_duration(activity.elapsed_seconds)}\n"
                    f"[{label}]Input / output[/] {number(s.input_tokens)} / "
                    f"{number(activity.output_tokens)} tokens"
                )
            else:
                activity_details = (
                    f"[{label}]Input / output[/] {number(s.input_tokens)} / "
                    f"{number(s.output_tokens)} tokens\n"
                    f"[{label}]Activity speed[/] [bold {success}]"
                    f"{number(activity.tokens_per_second, ' tok/s')}[/]\n"
                    f"[{label}]Elapsed[/] {_compact_duration(activity.elapsed_seconds)}"
                )
            inference_left = (
                f"[bold {model}]{escape(s.model or 'No model reported')}[/]\n"
                f"[{label}]State[/]  [bold]{escape(s.state + task)}[/]\n"
                f"{activity_details}"
            )
        else:
            inference_left = (
                f"[bold {model}]{escape(s.model or 'No model reported')}[/]\n"
                f"[{label}]State[/]              [bold]{escape(s.state)}[/]\n"
                f"[{label}]Output speed[/]       [bold {success}]"
                f"{number(s.tokens_per_second, ' tok/s')}[/]\n"
                f"[{label}]Prompt speed[/]       "
                f"{number(s.prompt_tokens_per_second, ' tok/s')}\n"
                f"[{label}]Time to first token[/] {duration(s.ttft_seconds)}\n"
                f"[{label}]Input / output[/]      {number(s.input_tokens)} / "
                f"{number(s.output_tokens)} tokens"
            )
        context_bar = (
            f"[{bar}]{progress(s.context_used, s.context_size, 30)}[/]"
            if s.context_size
            else f"[{label}]Context limit unavailable[/]"
        )
        valid_tps = [value for value in self.tps_history if value is not None]
        average_tps = sum(valid_tps) / len(valid_tps) if valid_tps else None
        peak_tps = max(valid_tps) if valid_tps else None
        current_speed = (
            s.activity.tokens_per_second
            if s.activity is not None
            else s.tokens_per_second
        )
        inference_right = (
            f"[{label}]Context[/] {ratio(s.context_used, s.context_size, ' tok')}  {number(ctx_pct, '%', 0)}\n"
            f"{context_bar}\n"
            f"[{label}]KV cache[/] {number(s.kv_cache_gib, ' GiB')}\n"
            f"[{label}]Activity throughput · last 60 samples[/]\n"
            f"[{success}]{sparkline(self.tps_history, 30)}[/]\n"
            f"[{label}]current[/] {number(current_speed)}  "
            f"[{label}]avg[/] {number(average_tps)}  "
            f"[{label}]peak[/] {number(peak_tps)} tok/s"
        )
        inference = Table.grid(expand=True, padding=(0, 3))
        inference.add_column(ratio=1)
        inference.add_column(ratio=1)
        inference.add_row(Text.from_markup(inference_left), Text.from_markup(inference_right))
        self.query_one("#inference", Panel).update(inference)

        accelerator = (
            f"[{label}]GPU[/]  {percent(s.gpu_percent)}\n"
            f"[{bar}]{progress(s.gpu_percent, 100, 28)}[/]\n"
            f"[{label}]GTT[/]  {ratio(s.gtt_used_gib, s.gtt_total_gib, ' GiB')}\n"
            f"[{bar}]{progress(s.gtt_used_gib, s.gtt_total_gib, 28)}[/]\n"
            f"[{label}]VRAM[/] {ratio(s.vram_used_gib, s.vram_total_gib, ' GiB')}\n"
            f"[{bar}]{progress(s.vram_used_gib, s.vram_total_gib, 28)}[/]\n"
            f"[{label}]Temperature[/]  {number(s.gpu_temp_c, '°C', 0)}\n"
            f"[{label}]Power[/]        {number(s.gpu_power_w, ' W')}\n"
            f"[{label}]GPU clock[/]    {number(s.gpu_clock_mhz, ' MHz', 0)}\n"
            f"[{label}]NPU[/]          {percent(s.npu_percent)}\n"
            f"[{label}]GPU · last 60 samples[/]\n"
            f"[{warning}]{sparkline(self.gpu_history, 28)}[/]"
        )
        self.query_one("#accelerator", Panel).update(accelerator)

        load = "—" if not s.load_avg else " ".join(f"{v:.2f}" for v in s.load_avg)
        system = (
            f"[{label}]CPU[/]  {percent(s.cpu_percent)}\n"
            f"[{bar}]{progress(s.cpu_percent, 100, 24)}[/]\n"
            f"[{label}]RAM[/]  {ratio(s.ram_used_gib, s.ram_total_gib, ' GiB')}\n"
            f"[{bar}]{progress(s.ram_used_gib, s.ram_total_gib, 24)}[/]\n"
            f"[{label}]Swap[/]    {ratio(s.swap_used_gib, s.swap_total_gib, ' GiB')}\n"
            f"[{bar}]{progress(s.swap_used_gib, s.swap_total_gib, 24)}[/]\n"
            f"[{label}]Load[/]    {load}\n"
            f"[{label}]Disk[/]    {number(s.disk_read_mib_s, '↓')} {number(s.disk_write_mib_s, '↑')} MiB/s\n"
            f"[{label}]Network[/] {number(s.net_rx_mib_s, '↓')} {number(s.net_tx_mib_s, '↑')} MiB/s"
        )
        self.query_one("#system", Panel).update(system)

        error = escape(s.error) if s.error else "none"
        service = (
            f"[{label}]Endpoint[/]  {escape(self.config.server_url)}\n"
            f"[{label}]Backend[/]   {escape(s.backend or '—')}\n"
            f"[{label}]Active[/]    {number(s.active_requests)}\n"
            f"[{label}]Queued[/]    {number(s.queued_requests)}\n"
            f"[{label}]API[/]       {number(s.server_latency_ms, ' ms', 0)}\n\n"
            f"[{label}]Models[/]    {ratio(s.model_storage_used_gib, s.model_storage_total_gib, ' GiB')}\n"
            f"[{label}]Last error[/] {error}"
        )
        self.query_one("#service", Panel).update(service)
        self._update_requests(s)
        self._update_events(s)

    def _update_requests(self, snapshot: Snapshot) -> None:
        table = self.query_one("#requests", DataTable)
        cursor = table.cursor_coordinate
        table.clear(columns=False)
        for request in snapshot.request_history:
            table.add_row(
                request.observed_at.strftime("%H:%M:%S"),
                request.model[-28:],
                request.state,
                number(request.input_tokens),
                number(request.output_tokens),
                number(request.tokens_per_second, "", 1),
                duration(request.ttft_seconds),
            )
        if not snapshot.request_history:
            table.add_row("—", "No request history available", "—", "—", "—", "—", "—")
        # clear() homes the cursor; put the user's row selection back.
        if table.row_count:
            table.move_cursor(row=min(cursor.row, table.row_count - 1), column=cursor.column)

    def _update_events(self, snapshot: Snapshot) -> None:
        # journalctl hands us a rolling tail. Append only the lines past the overlap
        # with the previous batch, so scrollback survives and repeats are kept.
        previous, events = self.last_events, snapshot.events
        overlap = next(
            k
            for k in range(min(len(previous), len(events)), -1, -1)
            if previous[len(previous) - k :] == events[:k]
        )
        self.last_events = list(events)
        log = self.query_one("#events", RichLog)
        colors = self._theme_palette()
        for line in events[overlap:]:
            safe = escape(line)
            lowered = line.lower()
            if "error" in lowered or "fail" in lowered:
                log.write(f"[{colors['error']}]{safe}[/]")
            elif "warn" in lowered:
                log.write(f"[{colors['warning']}]{safe}[/]")
            else:
                log.write(safe)

    def action_pause(self) -> None:
        self.paused = not self.paused
        if self.last_snapshot:
            self._render_snapshot(self.last_snapshot)

    async def action_refresh_now(self) -> None:
        was_paused = self.paused
        self.paused = False
        await self.refresh_snapshot()
        self.paused = was_paused

    def action_focus_logs(self) -> None:
        self.query_one("#events", RichLog).focus()

    def action_focus_requests(self) -> None:
        self.query_one("#requests", DataTable).focus()

    def action_help(self) -> None:
        self.notify(
            "q quit · p pause · r refresh · l focus logs · t focus requests",
            title="LemonTop keys",
            timeout=5,
        )


def main() -> None:
    config = parse_args()
    LemonTop(config).run()


if __name__ == "__main__":
    main()
