"""Tiny server-side SVG charts (no JavaScript, no CDN, print-friendly)."""

from __future__ import annotations

import math
from html import escape

PALETTE = {
    "redeploy": "#0f766e",
    "reuse": "#22a06b",
    "recycle": "#e0a526",
    "destroy": "#c9372c",
    "A": "#22a06b",
    "B": "#e0a526",
    "C": "#c9372c",
}


def donut(segments: list[tuple[str, float, str]], center_value: str, center_label: str, size: int = 150) -> str:
    total = sum(v for _, v, _ in segments) or 1.0
    r, stroke = size / 2 - 14, 22
    c = 2 * math.pi * r
    cx = cy = size / 2
    offset = 0.0
    arcs = []
    for label, value, color in segments:
        if value <= 0:
            continue
        frac = value / total
        dash = max(frac * c - 2, 0.5)
        arcs.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r:.2f}" fill="none" stroke="{color}" stroke-width="{stroke}" '
            f'stroke-dasharray="{dash:.2f} {c - dash:.2f}" stroke-dashoffset="{-offset * c:.2f}" '
            f'transform="rotate(-90 {cx} {cy})"><title>{escape(label)}: {value:g} ({frac:.0%})</title></circle>'
        )
        offset += frac
    return (
        f'<svg class="donut" viewBox="0 0 {size} {size}" width="{size}" height="{size}" role="img" '
        f'aria-label="{escape(center_label)}">'
        f'<circle cx="{cx}" cy="{cy}" r="{r:.2f}" fill="none" stroke="var(--track)" stroke-width="{stroke}"/>'
        + "".join(arcs)
        + f'<text x="{cx}" y="{cy - 2}" text-anchor="middle" class="donut-value">{escape(center_value)}</text>'
        f'<text x="{cx}" y="{cy + 18}" text-anchor="middle" class="donut-label">{escape(center_label)}</text></svg>'
    )


def compare_bars(rows: list[tuple[str, float, str]], unit: str) -> str:
    """Horizontal bars sharing one scale (HTML, so text stays crisp at any width)."""
    vmax = max((v for _, v, _ in rows), default=1.0) or 1.0
    out = ['<div class="hbars">']
    for label, v, color in rows:
        pct = max(100 * v / vmax, 1.5)
        out.append(
            f'<div class="hbar"><div class="hbar-label">{escape(label)}</div>'
            f'<div class="hbar-track"><div class="hbar-fill" style="width:{pct:.1f}%;background:{color}"></div></div>'
            f'<div class="hbar-value">{v:,.0f} {escape(unit)}</div></div>'
        )
    out.append("</div>")
    return "".join(out)


def contributions(items: list[tuple[str, float]], width: int = 460) -> str:
    """Diverging bars of log-odds contributions (positive = raises failure risk)."""
    if not items:
        return ""
    vmax = max(abs(v) for _, v in items) or 1.0
    row_h, label_w = 24, 210
    half = (width - label_w) / 2
    mid = label_w + half
    h = len(items) * row_h + 6
    out = [f'<svg class="contrib" viewBox="0 0 {width} {h}" width="100%" role="img" aria-label="risk factors">']
    out.append(f'<line x1="{mid}" x2="{mid}" y1="0" y2="{h}" stroke="var(--muted)" stroke-width="1"/>')
    for i, (label, v) in enumerate(items):
        y = i * row_h + 3
        w = (half - 6) * abs(v) / vmax
        x = mid if v >= 0 else mid - w
        color = PALETTE["C"] if v > 0 else PALETTE["A"]
        out.append(
            f'<text x="0" y="{y + 15}" class="bar-label">{escape(label)}</text>'
            f'<rect x="{x:.1f}" y="{y + 3}" width="{max(w, 1):.1f}" height="{row_h - 8}" rx="3" fill="{color}">'
            f"<title>{v:+.2f} log-odds</title></rect>"
        )
    out.append("</svg>")
    return "".join(out)
