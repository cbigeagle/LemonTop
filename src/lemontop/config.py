from __future__ import annotations

import argparse
import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Config:
    server_url: str
    refresh: float
    timeout: float
    demo: bool
    service: str
    no_logs: bool


def parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(
        prog="lemontop",
        description="Live terminal monitor for Lemonade Server.",
    )
    parser.add_argument(
        "--server",
        default=os.getenv("LEMONTOP_SERVER", "http://localhost:13305"),
        help="Lemonade Server root URL (default: %(default)s)",
    )
    parser.add_argument(
        "--refresh",
        type=float,
        default=float(os.getenv("LEMONTOP_REFRESH", "1.0")),
        help="Refresh interval in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.getenv("LEMONTOP_TIMEOUT", "0.8")),
        help="HTTP/subprocess timeout in seconds (default: %(default)s)",
    )
    parser.add_argument(
        "--service",
        default=os.getenv("LEMONTOP_SERVICE", "lemonade-server"),
        help="systemd unit used for logs (default: %(default)s)",
    )
    parser.add_argument("--demo", action="store_true", help="Use simulated metrics")
    parser.add_argument("--no-logs", action="store_true", help="Do not read journalctl")
    args = parser.parse_args(argv)
    if args.refresh < 0.25:
        parser.error("--refresh must be at least 0.25 seconds")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    return Config(
        server_url=args.server.rstrip("/"),
        refresh=args.refresh,
        timeout=args.timeout,
        demo=args.demo,
        service=args.service,
        no_logs=args.no_logs,
    )

