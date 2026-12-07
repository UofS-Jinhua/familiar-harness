"""Chart renders declarative data as SVG; model-supplied Python is never executed."""

import json
import math
import re
from html import escape
from pathlib import Path
from typing import Any

from familiar.tools.base import Tool, ToolError, ToolOutput
from familiar.tools.workspace import Workspace
from familiar.tools.fs import _writable

CHART_DIR = "charts"
KINDS = ("bar", "barh", "line", "area", "scatter", "pie")
MAX_POINTS = 5000

# Tableau 10: tells series apart for most colour-blind readers too, on the white card the chart is drawn on.
PALETTE = ("#4e79a7", "#f28e2b", "#e15759", "#76b7b2", "#59a14f", "#edc948", "#b07aa1", "#ff9da7", "#9c755f",
           "#bab0ac")
FONT = "'Segoe UI', 'PingFang SC', 'Microsoft YaHei', 'Noto Sans CJK SC', 'Helvetica Neue', Arial, sans-serif"
WIDTH, HEIGHT = 760, 460

def _number(value: Any, what: str) -> float:
    if isinstance(value, bool):
        raise ToolError(f"{what} must be a number, got {value!r}")
    try:
        number = float(str(value).replace(",", "").strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{what} must be a number, got {value!r}") from None
    if not math.isfinite(number):
        raise ToolError(f"{what} must be a finite number, got {value!r}")
    return number


def _fmt(value: float) -> str:
    """A tick or value label: thousands separators, no needless decimals, k/M/B for big numbers."""
    size = abs(value)
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e4, "k")):
        if size >= limit:
            return f"{value / limit:.3g}{suffix}"
    if value == int(value):
        return f"{int(value):,}"
    return f"{value:.3g}" if size < 1 else f"{value:,.2f}".rstrip("0").rstrip(".")


def _ticks(low: float, high: float, count: int = 5) -> list[float]:
    """Round tick values (1, 2, 2.5, 5 times a power of ten) covering ``[low, high]``."""
    if high == low:
        high, low = (high + 1, low - 1) if high == 0 else (high + abs(high) * 0.1, low - abs(low) * 0.1)
    raw = (high - low) / count
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)
    start = math.floor(low / step) * step
    ticks = []
    value = start
    while value < high + step * 0.999:
        ticks.append(round(value, 10))
        value += step
    return ticks


def _padded(low: float, high: float) -> tuple[float, float]:
    pad = (high - low) * 0.04
    return low - pad, high + pad


def _text(x: float, y: float, text: str, size: int = 12, anchor: str = "middle", weight: str = "normal",
          color: str = "#444", rotate: float = 0) -> str:
    transform = f' transform="rotate({rotate} {x:.1f} {y:.1f})"' if rotate else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" text-anchor="{anchor}" font-weight="{weight}" '
            f'fill="{color}"{transform}>{escape(text)}</text>')


def _series(spec: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    raw = spec.get("series")
    if raw is None and "values" in spec:  # one series given flat
        raw = [{"name": spec.get("name", ""), "values": spec["values"]}]
    if isinstance(raw, dict):  # {"2024": [...], "2025": [...]}
        raw = [{"name": name, "values": values} for name, values in raw.items()]
    if not isinstance(raw, list) or not raw:
        raise ToolError('spec needs "series": a list of {"name": ..., "values": [numbers]} '
                        '(for scatter: {"name": ..., "points": [[x, y], ...]})')
    series = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ToolError(f"series {index + 1} must be an object with a name and values")
        name = str(item.get("name") or (f"series {index + 1}" if len(raw) > 1 else ""))
        if kind == "scatter":
            points = item.get("points")
            if not isinstance(points, list) or not points:
                raise ToolError(f'scatter series {name or index + 1} needs "points": [[x, y], ...]')
            pairs = []
            for p in points:
                if not isinstance(p, (list, tuple)) or len(p) < 2:
                    raise ToolError(f"each scatter point must be [x, y], got {p!r}")
                pairs.append((_number(p[0], "a point's x"), _number(p[1], "a point's y")))
            series.append({"name": name, "points": pairs})
        else:
            values = item.get("values")
            if not isinstance(values, list) or not values:
                raise ToolError(f'series {name or index + 1} needs "values": a list of numbers')
            series.append({"name": name, "values": [None if v is None else _number(v, f"a value of {name or 'the series'}")
                                                    for v in values]})
    total = sum(len(s.get("points") or s.get("values")) for s in series)
    if total > MAX_POINTS:
        raise ToolError(f"{total} values are more than a chart can show ({MAX_POINTS}); summarise them first, "
                        f"or split the data into several charts")
    return series


def render_svg(spec: dict[str, Any]) -> str:
    """Draw *spec* (see ``SPEC_HELP``) as a standalone SVG on a white card."""
    if not isinstance(spec, dict):
        raise ToolError("spec must be a JSON object")
    kind = str(spec.get("type") or spec.get("kind") or "bar").lower()
    if kind not in KINDS:
        raise ToolError(f"chart type must be one of {', '.join(KINDS)}, not {kind!r}")
    series = _series(spec, kind)
    title = str(spec.get("title") or "")
    labels = [str(label) for label in spec.get("labels") or spec.get("categories") or []]
    if kind != "scatter":
        longest = max(len(s["values"]) for s in series)
        if labels and len(labels) < longest:
            raise ToolError(f"{len(labels)} labels for {longest} values: give one label per value")
        labels = labels or [str(i + 1) for i in range(longest)]
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" '
             f'height="{HEIGHT}" font-family="{escape(FONT)}">',
             f'<rect width="{WIDTH}" height="{HEIGHT}" rx="8" fill="#ffffff"/>']
    top = 24
    if title:
        parts.append(_text(24, 34, title, 17, "start", "600", "#222"))
        top = 52
    named = [s for s in series if s["name"]]
    if kind != "pie" and len(series) > 1 and named:
        x = 24.0
        for index, s in enumerate(series):
            color = PALETTE[index % len(PALETTE)]
            parts.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="12" height="12" rx="2" fill="{color}"/>')
            parts.append(_text(x + 17, top + 10.5, s["name"], 12, "start"))
            x += 17 + 7.5 * len(s["name"]) + 22
        top += 26
    if kind == "pie":
        parts += _pie(series[0], labels, top)
    else:
        parts += _axes_chart(kind, series, labels, spec, top)
    parts.append("</svg>")
    return "\n".join(parts)


def _pie(series: dict[str, Any], labels: list[str], top: float) -> list[str]:
    values = [max(0.0, v or 0.0) for v in series["values"]]
    total = sum(values)
    if total <= 0:
        raise ToolError("a pie needs positive values")
    cx, cy = 250.0, top + (HEIGHT - top) / 2
    radius = min(190.0, (HEIGHT - top) / 2 - 16)
    parts, angle = [], -math.pi / 2
    for index, value in enumerate(values):
        color = PALETTE[index % len(PALETTE)]
        sweep = value / total * 2 * math.pi
        if value == total:
            parts.append(f'<circle cx="{cx}" cy="{cy:.1f}" r="{radius:.1f}" fill="{color}"/>')
        elif value > 0:
            x1, y1 = cx + radius * math.cos(angle), cy + radius * math.sin(angle)
            x2, y2 = cx + radius * math.cos(angle + sweep), cy + radius * math.sin(angle + sweep)
            large = 1 if sweep > math.pi else 0
            parts.append(f'<path d="M{cx:.1f},{cy:.1f} L{x1:.1f},{y1:.1f} A{radius:.1f},{radius:.1f} 0 {large} 1 '
                         f'{x2:.1f},{y2:.1f} Z" fill="{color}" stroke="#fff" stroke-width="2"/>')
        if value / total >= 0.05:
            middle = angle + sweep / 2
            parts.append(_text(cx + radius * 0.62 * math.cos(middle), cy + radius * 0.62 * math.sin(middle) + 4,
                               f"{value / total:.0%}", 12, "middle", "600", "#fff"))
        angle += sweep
    y = top + 14
    for index, (label, value) in enumerate(zip(labels, values)):
        color = PALETTE[index % len(PALETTE)]
        parts.append(f'<rect x="480" y="{y - 10:.1f}" width="12" height="12" rx="2" fill="{color}"/>')
        parts.append(_text(498, y, f"{label}  {_fmt(value)}", 12, "start"))
        y += 22
        if y > HEIGHT - 10:
            break
    return parts


def _axes_chart(kind: str, series: list[dict[str, Any]], labels: list[str], spec: dict[str, Any],
                top: float) -> list[str]:
    stacked = bool(spec.get("stacked")) and kind in ("bar", "barh", "area")
    x_title, y_title = str(spec.get("x_label") or ""), str(spec.get("y_label") or "")
    horizontal = kind == "barh"
    if kind == "scatter":
        xs = [x for s in series for x, _ in s["points"]]
        ys = [y for s in series for _, y in s["points"]]
    else:
        xs = []
        if stacked:
            ys = [sum(max(0.0, s["values"][i] or 0) for s in series if i < len(s["values"])) for i in range(len(labels))]
            ys += [sum(min(0.0, s["values"][i] or 0) for s in series if i < len(s["values"])) for i in range(len(labels))]
        else:
            ys = [v for s in series for v in s["values"] if v is not None]
    if not ys:
        raise ToolError("the chart has no values")
    low, high = min(ys), max(ys)
    if kind == "scatter":  # points on the frame's edge read as clipped
        low, high = _padded(low, high)
    if kind in ("bar", "barh", "area") or (low >= 0 and kind == "line" and low < high * 0.5):
        low = min(low, 0.0)  # bars and areas start at zero
    value_ticks = _ticks(low, high)
    v_lo, v_hi = value_ticks[0], value_ticks[-1]
    long_label = max((len(label) for label in labels), default=0)
    rotate = not horizontal and kind != "scatter" and (long_label * 7 * len(labels) > 600)
    left = 64 + (min(long_label, 18) * 7 if horizontal else 0) + (18 if y_title else 0)
    bottom = HEIGHT - 44 - (14 if x_title else 0) - (min(long_label, 18) * 4 if rotate else 0)
    right = WIDTH - 24
    plot_w, plot_h = right - left, bottom - top - 8
    top += 8
    parts = []

    def vy(value: float) -> float:  # value -> pixel along the value axis
        share = (value - v_lo) / (v_hi - v_lo)
        return left + share * plot_w if horizontal else bottom - share * plot_h

    for tick in value_ticks:
        p = vy(tick)
        if horizontal:
            parts.append(f'<line x1="{p:.1f}" y1="{top}" x2="{p:.1f}" y2="{bottom}" stroke="#e5e5e5"/>')
            parts.append(_text(p, bottom + 18, _fmt(tick), 11, "middle", color="#666"))
        else:
            parts.append(f'<line x1="{left}" y1="{p:.1f}" x2="{right}" y2="{p:.1f}" stroke="#e5e5e5"/>')
            parts.append(_text(left - 8, p + 4, _fmt(tick), 11, "end", color="#666"))
    zero = vy(0.0) if v_lo < 0 < v_hi else vy(v_lo)
    if horizontal:
        parts.append(f'<line x1="{zero:.1f}" y1="{top}" x2="{zero:.1f}" y2="{bottom}" stroke="#999"/>')
    else:
        parts.append(f'<line x1="{left}" y1="{zero:.1f}" x2="{right}" y2="{zero:.1f}" stroke="#999"/>')

    if kind == "scatter":
        x_ticks = _ticks(*_padded(min(xs), max(xs)))
        x_lo, x_hi = x_ticks[0], x_ticks[-1]

        def px(value: float) -> float:
            return left + (value - x_lo) / (x_hi - x_lo) * plot_w

        for tick in x_ticks:
            parts.append(_text(px(tick), bottom + 18, _fmt(tick), 11, "middle", color="#666"))
        for index, s in enumerate(series):
            color = PALETTE[index % len(PALETTE)]
            parts += [f'<circle cx="{px(x):.1f}" cy="{vy(y):.1f}" r="4" fill="{color}" fill-opacity="0.8"/>'
                      for x, y in s["points"]]
    else:
        count = len(labels)
        band = (plot_h if horizontal else plot_w) / count
        step = max(1, math.ceil(count / (plot_h / 18 if horizontal else plot_w / 28)))  # labels that fit
        for i, label in enumerate(labels):
            if i % step:
                continue
            shown = label if len(label) <= 18 else label[:17] + "…"
            middle = (top if horizontal else left) + band * (i + 0.5)
            if horizontal:
                parts.append(_text(left - 8, middle + 4, shown, 11, "end", color="#444"))
            elif rotate:
                parts.append(_text(middle, bottom + 14, shown, 11, "end", color="#444", rotate=-35))
            else:
                parts.append(_text(middle, bottom + 18, shown, 11, "middle", color="#444"))
        if kind in ("bar", "barh"):
            parts += _bars(series, count, band, top if horizontal else left, vy, stacked, horizontal)
        else:
            parts += _lines(kind, series, band, left, vy, stacked, zero)
    if x_title:
        parts.append(_text(left + plot_w / 2, HEIGHT - 12, x_title, 12, "middle", color="#555"))
    if y_title:
        parts.append(_text(18, top + plot_h / 2, y_title, 12, "middle", color="#555", rotate=-90))
    return parts


def _bars(series: list[dict[str, Any]], count: int, band: float, start: float, vy: Any, stacked: bool,
          horizontal: bool) -> list[str]:
    parts = []
    groups = 1 if stacked else len(series)
    width = band * 0.72 / groups
    for i in range(count):
        up = down = 0.0
        for index, s in enumerate(series):
            value = s["values"][i] if i < len(s["values"]) else None
            if value is None:
                continue
            if stacked:
                base = up if value >= 0 else down
                a, b = vy(base), vy(base + value)
                if value >= 0:
                    up += value
                else:
                    down += value
                offset = start + band * i + band * 0.14
            else:
                a, b = vy(0.0), vy(value)  # bars start at zero, which the value axis always includes
                offset = start + band * i + band * 0.14 + width * index
            color = PALETTE[index % len(PALETTE)]
            lo, hi = min(a, b), max(a, b)
            if horizontal:
                parts.append(f'<rect x="{lo:.1f}" y="{offset:.1f}" width="{max(hi - lo, 0.5):.1f}" '
                             f'height="{width:.1f}" fill="{color}"><title>{escape(_fmt(value))}</title></rect>')
            else:
                parts.append(f'<rect x="{offset:.1f}" y="{lo:.1f}" width="{width:.1f}" '
                             f'height="{max(hi - lo, 0.5):.1f}" fill="{color}"><title>{escape(_fmt(value))}</title></rect>')
            if not stacked and count * groups <= 24:  # room for the number itself
                if horizontal:
                    parts.append(_text(hi + 4 if value >= 0 else lo - 4, offset + width / 2 + 4, _fmt(value), 10,
                                       "start" if value >= 0 else "end", color="#555"))
                else:
                    parts.append(_text(offset + width / 2, (lo - 4) if value >= 0 else (hi + 12), _fmt(value), 10,
                                       color="#555"))
    return parts


def _lines(kind: str, series: list[dict[str, Any]], band: float, left: float, vy: Any, stacked: bool,
           zero: float) -> list[str]:
    parts = []
    totals = [0.0] * max(len(s["values"]) for s in series)
    for index, s in enumerate(series):
        color = PALETTE[index % len(PALETTE)]
        points = []
        below = []
        for i, value in enumerate(s["values"]):
            if value is None:
                continue
            base = totals[i] if stacked else 0.0
            x = left + band * (i + 0.5)
            points.append((x, vy(base + value)))
            below.append((x, vy(base) if stacked else zero))
            if stacked:
                totals[i] += value
        if not points:
            continue
        line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
        if kind == "area":
            back = " ".join(f"{x:.1f},{y:.1f}" for x, y in reversed(below))
            parts.append(f'<polygon points="{line} {back}" fill="{color}" fill-opacity="0.35"/>')
        parts.append(f'<polyline points="{line}" fill="none" stroke="{color}" stroke-width="2.2" '
                     f'stroke-linejoin="round"/>')
        if len(points) <= 40:
            parts += [f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="{color}"/>' for x, y in points]
    return parts


def _slug(text: str) -> str:
    """A file name from a title; Chinese and other letters stay, the rest becomes dashes."""
    slug = re.sub(r"[^\w]+", "-", text.strip().lower(), flags=re.UNICODE).strip("-_")
    return slug[:48] or "chart"


def free_path(ws: Workspace, directory: str, stem: str, suffix: str, *, path: str = "",
              writable_dirs: tuple[str, ...] = ()) -> Path:
    """``<directory>/<stem><suffix>`` in the workspace, numbered when that name is taken."""
    target = _writable(ws, path or f"{directory}/{stem}{suffix}", writable_dirs)
    if target.suffix.lower() != suffix:
        raise ToolError(f"path must end with {suffix}")
    folder, stem = target.parent, target.stem
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{stem}{suffix}"
    number = 2
    while path.exists():
        path = _writable(ws, str(folder / f"{stem}-{number}{suffix}"), writable_dirs)
        number += 1
    return path


SPEC_HELP = (
    'spec: {"type": "bar"|"barh"|"line"|"area"|"scatter"|"pie", "title": "...", "labels": ["Jan", "Feb", ...], '
    '"series": [{"name": "2025", "values": [3, 5, ...]}, ...], "x_label": "...", "y_label": "...", '
    '"stacked": false}. One label per value; a pie takes the first series. Scatter series give '
    '"points": [[x, y], ...] instead of values.'
)


def make_chart_tool(ws: Workspace, *, writable_dirs: tuple[str, ...] = ()) -> Tool:
    """A declarative chart saved inside the workspace, with no arbitrary-code back door."""
    directory = "report/charts" if writable_dirs else CHART_DIR

    def chart(spec: Any = None, code: str = "", name: str = "", path: str = "") -> ToolOutput:
        if code.strip():
            raise ToolError("Chart uses spec only: executable Python is disabled because it can read or write "
                            "outside the workspace. Give spec data instead.")
        if isinstance(spec, str) and spec.strip():
            try:
                spec = json.loads(spec)
            except json.JSONDecodeError as e:
                raise ToolError(f"spec is not valid JSON ({e}). {SPEC_HELP}") from None
        if not spec:
            raise ToolError(f"give spec (data). {SPEC_HELP}")
        stem = _slug(name or (spec.get("title", "") if isinstance(spec, dict) else "") or "chart")
        svg = render_svg(spec)
        target = free_path(ws, directory, stem, ".svg", path=path, writable_dirs=writable_dirs)
        target.write_text(svg, encoding="utf-8")
        shown = ws.display(target)
        return ToolOutput(f"Saved the chart as {shown}; the user sees it under this call, so do not describe "
                          f"it again or paste its file path as an image. Read {shown} if you want to look at it.",
                          files=[target.relative_to(ws.root).as_posix()])

    return Tool(
        name="Chart",
        description=f"Draw a chart as SVG from spec only (default {directory}/). " + SPEC_HELP,
        parameters={
            "type": "object",
            "properties": {
                "spec": {"type": "object", "description": "The chart as data (see above)."},
                "name": {"type": "string", "description": "A short file name, e.g. sales-2025."},
                "path": {"type": "string", "description": "Optional .svg output inside the workspace. Existing names are numbered."},
            },
        },
        fn=chart,
    )
