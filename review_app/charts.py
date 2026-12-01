"""Server-side geometry for small SVG charts (no client-side chart library).

The templates draw the SVG from these numbers; ``static/chart.js`` adds the
hover crosshair and tooltip. Colors come from CSS custom properties in
``app.css`` (light and dark steps validated against their surfaces).
"""

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Sequence


@dataclass
class Tick:
    """An axis tick: position in SVG units and its label."""

    position: float
    label: str


@dataclass
class LineChart:
    """Everything the template needs to draw one line chart."""

    width: int
    height: int
    left: int
    right: int
    top: int
    bottom: int
    path: str
    points: list[dict] = field(default_factory=list)
    y_ticks: list[Tick] = field(default_factory=list)
    x_ticks: list[Tick] = field(default_factory=list)
    last_label: str = ""


def nice_ticks(low: float, high: float, count: int = 4) -> list[float]:
    """Round tick values covering ``low``..``high`` (1/2/2.5/5 x 10^n steps)."""
    if math.isclose(low, high):
        spread = abs(high) * 0.1 or 1.0
        low, high = low - spread, high + spread
    raw = (high - low) / max(count, 1)
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    start = math.floor(low / step) * step
    ticks = [round(start, 10)]
    # Keep adding steps until the top tick covers the highest value.
    while ticks[-1] < high - 1e-9 and len(ticks) < 12:
        ticks.append(round(ticks[-1] + step, 10))
    return ticks


def axis_label(value: float, top: float) -> str:
    """Clean tick text: compact (25K, 1.5M) on axes reaching 10,000, else 2 decimals."""
    if top >= 10_000:
        for size, suffix in ((1_000_000, "M"), (1_000, "K")):
            if abs(value) >= size or (value == 0 and top >= size):
                return "0" if value == 0 else f"{value / size:g}{suffix}"
    return f"{value:,.2f}"


def money(value: float, currency: Optional[str]) -> str:
    """``BRL 1,234.50`` (or just the number without a currency)."""
    text = f"{value:,.2f}"
    return f"{currency} {text}" if currency else text


def price_history(
    observations: Sequence[tuple[datetime, Optional[float]]],
    currency: Optional[str],
    width: int = 1000,
    height: int = 280,
) -> Optional[LineChart]:
    """Line chart of price over time; ``None`` with fewer than two priced points."""
    points = [(when, float(price)) for when, price in observations if price is not None and price > 0]
    if len(points) < 2:
        return None
    points.sort(key=lambda item: item[0])
    left, right, top, bottom = 72, 88, 16, 32  # right margin holds the end label
    plot_w, plot_h = width - left - right, height - top - bottom

    prices = [price for _, price in points]
    ticks = nice_ticks(min(prices), max(prices))
    y_min, y_max = ticks[0], ticks[-1]
    first, last = points[0][0].timestamp(), points[-1][0].timestamp()
    span = (last - first) or 1.0

    def x(when: datetime) -> float:
        return left + (when.timestamp() - first) / span * plot_w

    def y(price: float) -> float:
        return top + (1 - (price - y_min) / ((y_max - y_min) or 1)) * plot_h

    coordinates = [(round(x(when), 1), round(y(price), 1)) for when, price in points]
    path = "M" + " L".join(f"{cx},{cy}" for cx, cy in coordinates)
    chart = LineChart(
        width=width, height=height, left=left, right=right, top=top, bottom=bottom, path=path,
        y_ticks=[Tick(round(y(t), 1), axis_label(t, y_max)) for t in ticks],
        last_label=money(points[-1][1], currency),
    )
    for (cx, cy), (when, price) in zip(coordinates, points):
        chart.points.append({
            "x": cx, "y": cy,
            "date": when.strftime("%Y-%m-%d %H:%M"),
            "price": money(price, currency),
        })
    # First and last date, plus the middle one when there is room.
    labels = [points[0][0], points[-1][0]]
    if plot_w > 400 and len(points) > 2:
        labels.insert(1, datetime.fromtimestamp(first + span / 2, tz=points[0][0].tzinfo))
    chart.x_ticks = [Tick(round(x(when), 1), when.strftime("%Y-%m-%d")) for when in labels]
    return chart
