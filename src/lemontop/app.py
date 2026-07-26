from __future__ import annotations

import asyncio
import platform
from collections import deque
from typing import Any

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
        background: #071012;
        color: #d7e3df;
    }
    #topbar {
        height: 3;
        padding: 0 1;
        background: #0c1b1c;
        border-bottom: solid #264c49;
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
        border: round #2d5a55;
        background: #0a1718;
        padding: 0 1;
        margin: 0 1 1 0;
        height: 100%;
    }
    DataTable:focus, RichLog:focus {
        border: round #9ee66f;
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
        border: round #2d5a55;
        background: #071314;
        margin: 0 1 1 0;
        padding: 0 1;
    }
    DataTable {
        border: round #2d5a55;
        background: #0a1718;
        margin: 0 1 1 0;
        height: 100%;
    }
    DataTable > .datatable--header {
        background: #12302d;
        color: #b8f58f;
        text-style: bold;
    }
    Footer {
        background: #0c1b1c;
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

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static("[bold #dfff73]🍋 LemonTop[/]  [#708a84]starting…[/]", id="identity")
            yield Static("[#e9b44c]● CONNECTING[/]", id="status")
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
        log.write("[#708a84]Waiting for journal events…[/]")
        self.set_interval(self.config.refresh, self.refresh_snapshot)
        self.call_later(self.refresh_snapshot)

    async def refresh_snapshot(self) -> None:
        if self.paused or self.refreshing:
            return
        self.refreshing = True
        try:
            snapshot = await asyncio.to_thread(self.collector.collect)
            # Sample only on fresh data; a re-render (pause, resize) must not
            # append a duplicate point to the 60-sample graphs.
            self.tps_history.append(snapshot.tokens_per_second)
            self.gpu_history.append(snapshot.gpu_percent)
            self._render_snapshot(snapshot)
        except Exception as exc:
            self.query_one("#status", Static).update(
                f"[bold #ff6b6b]● COLLECTOR ERROR[/] [#708a84]{escape(str(exc))}[/]"
            )
        finally:
            self.refreshing = False

    def _render_snapshot(self, s: Snapshot) -> None:
        self.last_snapshot = s
        mode = "DEMO" if self.config.demo else self.config.server_url
        self.query_one("#identity", Static).update(
            f"[bold #dfff73]🍋 LemonTop[/]  [#8eb5ad]{escape(mode)}[/]  "
            f"[#708a84]{platform.node() or 'localhost'} · {s.timestamp:%H:%M:%S}[/]"
        )
        if s.online:
            state = "[bold #9ee66f]● HEALTHY[/]"
        else:
            state = "[bold #ff6b6b]● OFFLINE[/]"
        latency = number(s.server_latency_ms, " ms", 0)
        paused = "  [#e9b44c]PAUSED[/]" if self.paused else ""
        self.query_one("#status", Static).update(
            f"{state}  [#708a84]{escape(s.backend or 'backend —')} · API {latency}[/]{paused}"
        )

        ctx_pct = (
            s.context_used / s.context_size * 100
            if s.context_used is not None and s.context_size
            else None
        )
        inference_left = (
            f"[#8eb5ad]{escape(s.model or 'No model reported')}[/]\n"
            f"[#708a84]State[/]              [bold]{escape(s.state)}[/]\n"
            f"[#708a84]Output speed[/]       [bold #dfff73]{number(s.tokens_per_second, ' tok/s')}[/]\n"
            f"[#708a84]Prompt speed[/]       {number(s.prompt_tokens_per_second, ' tok/s')}\n"
            f"[#708a84]Time to first token[/] {duration(s.ttft_seconds)}\n"
            f"[#708a84]Input / output[/]      {number(s.input_tokens)} / {number(s.output_tokens)} tokens"
        )
        context_bar = (
            f"[#72c7b6]{progress(s.context_used, s.context_size, 30)}[/]"
            if s.context_size
            else "[#526b66]Context limit unavailable[/]"
        )
        valid_tps = [value for value in self.tps_history if value is not None]
        average_tps = sum(valid_tps) / len(valid_tps) if valid_tps else None
        peak_tps = max(valid_tps) if valid_tps else None
        inference_right = (
            f"[#708a84]Context[/] {ratio(s.context_used, s.context_size, ' tok')}  {number(ctx_pct, '%', 0)}\n"
            f"{context_bar}\n"
            f"[#708a84]KV cache[/] {number(s.kv_cache_gib, ' GiB')}\n"
            f"[#708a84]Throughput · last 60 samples[/]\n"
            f"[#9ee66f]{sparkline(self.tps_history, 30)}[/]\n"
            f"[#708a84]current[/] {number(s.tokens_per_second)}  "
            f"[#708a84]avg[/] {number(average_tps)}  "
            f"[#708a84]peak[/] {number(peak_tps)} tok/s"
        )
        inference = Table.grid(expand=True, padding=(0, 3))
        inference.add_column(ratio=1)
        inference.add_column(ratio=1)
        inference.add_row(Text.from_markup(inference_left), Text.from_markup(inference_right))
        self.query_one("#inference", Panel).update(inference)

        accelerator = (
            f"[#708a84]GPU[/]  {percent(s.gpu_percent)}\n"
            f"[#72c7b6]{progress(s.gpu_percent, 100, 28)}[/]\n"
            f"[#708a84]GTT[/]  {ratio(s.gtt_used_gib, s.gtt_total_gib, ' GiB')}\n"
            f"[#72c7b6]{progress(s.gtt_used_gib, s.gtt_total_gib, 28)}[/]\n"
            f"[#708a84]VRAM[/] {ratio(s.vram_used_gib, s.vram_total_gib, ' GiB')}\n"
            f"[#72c7b6]{progress(s.vram_used_gib, s.vram_total_gib, 28)}[/]\n"
            f"[#708a84]Temperature[/]  {number(s.gpu_temp_c, '°C', 0)}\n"
            f"[#708a84]Power[/]        {number(s.gpu_power_w, ' W')}\n"
            f"[#708a84]GPU clock[/]    {number(s.gpu_clock_mhz, ' MHz', 0)}\n"
            f"[#708a84]NPU[/]          {percent(s.npu_percent)}\n"
            f"[#708a84]GPU · last 60 samples[/]\n"
            f"[#e9b44c]{sparkline(self.gpu_history, 28)}[/]"
        )
        self.query_one("#accelerator", Panel).update(accelerator)

        load = "—" if not s.load_avg else " ".join(f"{v:.2f}" for v in s.load_avg)
        system = (
            f"[#708a84]CPU[/]  {percent(s.cpu_percent)}\n"
            f"[#72c7b6]{progress(s.cpu_percent, 100, 24)}[/]\n"
            f"[#708a84]RAM[/]  {ratio(s.ram_used_gib, s.ram_total_gib, ' GiB')}\n"
            f"[#72c7b6]{progress(s.ram_used_gib, s.ram_total_gib, 24)}[/]\n"
            f"[#708a84]Swap[/]    {ratio(s.swap_used_gib, s.swap_total_gib, ' GiB')}\n"
            f"[#72c7b6]{progress(s.swap_used_gib, s.swap_total_gib, 24)}[/]\n"
            f"[#708a84]Load[/]    {load}\n"
            f"[#708a84]Disk[/]    {number(s.disk_read_mib_s, '↓')} {number(s.disk_write_mib_s, '↑')} MiB/s\n"
            f"[#708a84]Network[/] {number(s.net_rx_mib_s, '↓')} {number(s.net_tx_mib_s, '↑')} MiB/s"
        )
        self.query_one("#system", Panel).update(system)

        error = escape(s.error) if s.error else "none"
        service = (
            f"[#708a84]Endpoint[/]  {escape(self.config.server_url)}\n"
            f"[#708a84]Backend[/]   {escape(s.backend or '—')}\n"
            f"[#708a84]Active[/]    {number(s.active_requests)}\n"
            f"[#708a84]Queued[/]    {number(s.queued_requests)}\n"
            f"[#708a84]API[/]       {number(s.server_latency_ms, ' ms', 0)}\n\n"
            f"[#708a84]Models[/]    {ratio(s.model_storage_used_gib, s.model_storage_total_gib, ' GiB')}\n"
            f"[#708a84]Last error[/] {error}"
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
        for line in events[overlap:]:
            safe = escape(line)
            lowered = line.lower()
            if "error" in lowered or "fail" in lowered:
                log.write(f"[#ff6b6b]{safe}[/]")
            elif "warn" in lowered:
                log.write(f"[#e9b44c]{safe}[/]")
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
