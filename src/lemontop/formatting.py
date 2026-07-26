from __future__ import annotations

from collections.abc import Iterable


def number(value: float | int | None, suffix: str = "", decimals: int = 1) -> str:
    if value is None:
        return "—"
    if isinstance(value, int):
        return f"{value:,}{suffix}"
    return f"{value:,.{decimals}f}{suffix}"


def ratio(used: float | int | None, total: float | int | None, unit: str = "") -> str:
    if used is None and total is None:
        return "—"
    return f"{number(used, unit)} / {number(total, unit)}"


def percent(value: float | None) -> str:
    return number(value, "%", 0)


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 1:
        return f"{seconds * 1000:.0f} ms"
    return f"{seconds:.2f} s"


def sparkline(values: Iterable[float | None], width: int = 36) -> str:
    valid = [float(v) for v in values if v is not None]
    if not valid:
        return "─" * width
    values_list = list(values)[-width:]
    low, high = min(valid), max(valid)
    blocks = "▁▂▃▄▅▆▇█"
    spread = high - low
    output = []
    for value in values_list:
        if value is None:
            output.append(" ")
        elif spread <= 0:
            output.append(blocks[3])
        else:
            index = round((float(value) - low) / spread * (len(blocks) - 1))
            output.append(blocks[max(0, min(index, len(blocks) - 1))])
    # Pad with blanks, not "─": a mid-height rule reads as a ~50% sample.
    return "".join(output).rjust(width, " ")


def progress(value: float | int | None, total: float | int | None, width: int = 20) -> str:
    if value is None or total in (None, 0):
        return "░" * width
    filled = round(max(0.0, min(1.0, float(value) / float(total))) * width)
    return "█" * filled + "░" * (width - filled)

