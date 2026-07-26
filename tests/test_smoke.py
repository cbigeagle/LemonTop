from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lemontop.app import LemonTop
from lemontop.collector import LiveCollector
from lemontop.config import Config, parse_args
from lemontop.formatting import sparkline
from lemontop.models import Snapshot


async def smoke() -> None:
    config = Config(
        server_url="http://localhost:13305",
        refresh=1.0,
        timeout=0.2,
        demo=True,
        service="lemond.service",
        no_logs=False,
    )
    app = LemonTop(config)
    async with app.run_test(size=(150, 48)) as pilot:
        await pilot.pause(1.2)
        assert "HEALTHY" in str(app.query_one("#status").content)
        assert app.query_one("#requests").row_count >= 3
        assert app.query_one("#primary-row").size.height == 16
        assert app.query_one("#secondary-row").size.height == 14
        samples = len(app.tps_history)
        app.action_pause()
        app.action_pause()
        assert len(app.tps_history) == samples, "pause must not inject graph samples"


async def event_tail() -> None:
    """journalctl hands back a rolling tail; appending must not lose or repeat lines."""
    config = Config("http://localhost:13305", 60.0, 0.2, True, "lemond.service", True)
    app = LemonTop(config)
    async with app.run_test(size=(150, 48)) as pilot:
        await pilot.pause(0.1)
        log = app.query_one("#events")
        log.clear()
        app.last_events = []
        app._update_events(Snapshot(events=["a", "b", "c"]))
        assert len(log.lines) == 3
        app._update_events(Snapshot(events=["b", "c", "d"]))  # scrolled by one
        assert len(log.lines) == 4, "overlapping lines must not be written twice"
        app._update_events(Snapshot(events=["b", "c", "d"]))  # unchanged batch
        assert len(log.lines) == 4, "an unchanged batch must write nothing"
        app._update_events(Snapshot(events=["e", "e"]))  # genuine repeat
        assert len(log.lines) == 6, "identical repeated lines must both survive"


async def compact_layout() -> None:
    """The overview remains usable in a smaller SSH terminal."""
    config = Config("http://localhost:13305", 1.0, 0.2, True, "lemond.service", True)
    app = LemonTop(config)
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause(0.2)
        assert app.query_one("#primary-row").size.height == 16
        assert app.query_one("#secondary-row").size.height == 14
        assert app.query_one("#events-row").size.height >= 6


def test_smoke() -> None:
    asyncio.run(smoke())


def test_event_tail() -> None:
    asyncio.run(event_tail())


def test_compact_layout() -> None:
    asyncio.run(compact_layout())


def test_zero_readings_are_not_dropped() -> None:
    snapshot = Snapshot()
    snapshot.gpu_percent = 55.0
    LiveCollector._apply_lemonade_system_stats(snapshot, {"gpu_percent": 0.0, "vram_gb": 0.0})
    assert snapshot.gpu_percent == 0.0
    assert snapshot.vram_used_gib == 0.0


def test_sparkline_pads_without_drawing_samples() -> None:
    assert sparkline([1, 5, 9], 10) == "       ▁▅█"


def test_default_journal_service() -> None:
    with patch.dict("os.environ", {}, clear=True):
        assert parse_args([]).service == "lemond.service"


if __name__ == "__main__":
    test_smoke()
    test_event_tail()
    test_compact_layout()
    test_zero_readings_are_not_dropped()
    test_sparkline_pads_without_drawing_samples()
    test_default_journal_service()
    print("LemonTop demo smoke test passed")
