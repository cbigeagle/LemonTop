from __future__ import annotations

import asyncio
import json
import math
import sys
from contextlib import suppress
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import websockets
from rich.console import Console

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lemontop.app import LemonTop, _log_entries
from lemontop.collector import LiveCollector
from lemontop.config import Config
from lemontop.inference_logs import InferenceLogParser
from lemontop.models import IngestionStats, Snapshot


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_detailed_prompt_line_produces_live_ingestion_stats() -> None:
    clock = FakeClock()
    parser = InferenceLogParser(clock=clock)
    parser.feed(
        "slot print_timing: id 0 | task 9220 | prompt processing, "
        "n_tokens = 8192, progress = 0.22, "
        "t = 5.20 s / 1575.02 tokens per second"
    )

    stats = parser.snapshot()
    assert stats is not None
    assert stats.task_id == "9220"
    assert stats.processed_tokens == 8192
    assert stats.total_tokens == round(8192 / 0.22)
    assert stats.progress_percent == 22.0
    assert stats.tokens_per_second == 1575.02
    assert stats.elapsed_seconds == 5.2
    assert stats.eta_seconds is not None
    assert math.isclose(stats.eta_seconds, 5.2 * 0.78 / 0.22)

    clock.advance(1.0)
    updated = parser.snapshot()
    assert updated is not None
    assert updated.elapsed_seconds == 6.2


def test_generation_signal_clears_matching_ingestion() -> None:
    parser = InferenceLogParser()
    parser.feed(
        "slot update_slots: id 3 | task 19106 | prompt processing progress, "
        "n_tokens = 2048, batch.n_tokens = 2048, progress = 0.25"
    )
    assert parser.snapshot() is not None

    parser.feed(
        "slot print_timing: id 3 | task 19106 | n_decoded = 30024, tg = 18.58 t/s"
    )
    assert parser.snapshot() is None


def test_normalized_progress_is_useful_without_backend_details() -> None:
    parser = InferenceLogParser()
    parser.feed("[qwen3-coder-next@?] Prompt processing progress: 5.2%")

    stats = parser.snapshot()
    assert stats is not None
    assert stats.progress_percent == 5.2
    assert stats.processed_tokens is None
    assert stats.tokens_per_second is None


def test_normalized_progress_merges_with_the_active_backend_task() -> None:
    parser = InferenceLogParser()
    parser.feed(
        "slot print_timing: id 0 | task 9220 | prompt processing, "
        "n_tokens = 8192, progress = 0.22, "
        "t = 5.20 s / 1575.02 tokens per second"
    )
    parser.feed("[qwen3-coder-next@?] Prompt processing progress: 25.0%")

    stats = parser.snapshot()
    assert stats is not None
    assert stats.task_id == "9220"
    assert stats.processed_tokens == 8192
    assert stats.progress_percent == 25.0
    assert stats.tokens_per_second == 1575.02


def test_parser_expires_abandoned_ingestion() -> None:
    clock = FakeClock()
    parser = InferenceLogParser(clock=clock, stale_after=10.0)
    parser.feed("task 7 | prompt processing progress, n_tokens = 10, progress = 0.1")
    clock.advance(10.1)
    assert parser.snapshot() is None


def test_log_stream_messages_are_normalized_and_invalid_entries_ignored() -> None:
    assert _log_entries(
        {
            "type": "logs.snapshot",
            "entries": [
                {"seq": 4, "line": "four"},
                {"seq": 5, "line": "five"},
                {"seq": 6},
            ],
        }
    ) == [(4, "four"), (5, "five")]
    assert _log_entries({"type": "logs.entry", "entry": {"seq": 6, "line": "six"}}) == [
        (6, "six")
    ]
    assert _log_entries({"type": "error"}) == []


def test_collector_builds_remote_log_stream_uri_from_health() -> None:
    config = Config("https://server.example", 1.0, 0.8, False, "lemond.service", False)
    collector = LiveCollector(config)
    collector._update_log_stream_uri({"websocket_port": 24567})
    assert collector.log_stream_uri == "wss://server.example:24567/logs/stream"


def test_journal_fallback_feeds_only_the_unseen_suffix() -> None:
    config = Config("http://localhost:13305", 1.0, 0.8, False, "lemond.service", False)
    collector = LiveCollector(config)
    parser = Mock()
    collector._inference_logs = parser

    collector._feed_new_journal_lines(["a", "b", "c"])
    collector._feed_new_journal_lines(["b", "c", "d"])
    collector._feed_new_journal_lines(["b", "c", "d"])

    assert [call.args[0] for call in parser.feed.call_args_list] == ["a", "b", "c", "d"]


async def websocket_log_stream() -> None:
    loop = asyncio.get_running_loop()
    subscription_future = loop.create_future()
    log_line = (
        "slot print_timing: id 0 | task 9220 | prompt processing, "
        "n_tokens = 8192, progress = 0.22, "
        "t = 5.20 s / 1575.02 tokens per second"
    )

    async def handler(socket) -> None:
        message = await socket.recv()
        if not subscription_future.done():
            subscription_future.set_result(json.loads(message))
        await socket.send(
            json.dumps(
                {
                    "type": "logs.entry",
                    "entry": {"seq": 1, "line": log_line},
                }
            )
        )
        await socket.wait_closed()

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        config = Config("http://127.0.0.1", 0.2, 0.1, False, "lemond.service", False)
        app = LemonTop(config)
        collector = app.collector
        assert isinstance(collector, LiveCollector)
        collector._update_log_stream_uri({"websocket_port": port})
        task = asyncio.create_task(app._stream_lemonade_logs())
        try:
            subscription = await asyncio.wait_for(subscription_future, timeout=2.0)
            assert subscription == {"type": "logs.subscribe", "after_seq": None}

            deadline = loop.time() + 2.0
            stats = collector._inference_logs.snapshot()
            while stats is None and loop.time() < deadline:
                await asyncio.sleep(0.01)
                stats = collector._inference_logs.snapshot()
            assert stats is not None
            assert stats.task_id == "9220"
            assert stats.tokens_per_second == 1575.02
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def test_websocket_log_stream_reaches_the_ingestion_parser() -> None:
    asyncio.run(websocket_log_stream())


async def ingestion_panel() -> None:

    config = Config("http://localhost:13305", 60.0, 0.2, True, "lemond.service", True)
    app = LemonTop(config)
    async with app.run_test(size=(150, 48)) as pilot:
        await pilot.pause(0.1)
        snapshot = Snapshot(
            online=True,
            model="Qwen3.6-35B-A3B-MTP-GGUF",
            backend="llamacpp:vulkan",
            state="INGESTING",
            ingestion=IngestionStats(
                processed_tokens=8192,
                total_tokens=32768,
                progress_percent=25.0,
                tokens_per_second=1575.02,
                elapsed_seconds=5.2,
                eta_seconds=15.6,
                task_id="19106",
            ),
        )
        app._render_snapshot(snapshot)
        renderable = app.query_one("#inference").content
        output = StringIO()
        console = Console(width=120, color_system=None, record=True, file=output)
        console.print(renderable)
        text = console.export_text()
        assert "INGESTING · task 19106" in text
        assert "8,192 / 32,768 tok · 25%" in text
        assert "1,575.0 tok/s" in text
        assert "Elapsed 5.20 s · ETA 15.60 s" in text


def test_ingestion_panel() -> None:
    asyncio.run(ingestion_panel())
