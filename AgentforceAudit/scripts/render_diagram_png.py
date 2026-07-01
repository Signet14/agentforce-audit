#!/usr/bin/env python3
"""Render the signal-source map as a PNG using Pillow.

The geometry mirrors assets/signal-source-map.svg exactly, drawn at 2x scale for
a crisp raster suitable for Google Docs / Slides. Run with the project venv:

    .venv-png/bin/python scripts/render_diagram_png.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SCALE = 2
W, H = 1180 * SCALE, 720 * SCALE
OUT = Path("assets/signal-source-map.png")

FONT_CANDIDATES_REGULAR = [
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]
FONT_CANDIDATES_BOLD = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]


def load_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont:
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def f(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return load_font(FONT_CANDIDATES_BOLD if bold else FONT_CANDIDATES_REGULAR, size * SCALE)


def s(v: int) -> int:
    return v * SCALE


# (signal lines, current lines, ideal lines, ideal_tone)
ROWS = [
    (112, ["Platform & model config", "Agentforce on/off, model providers"],
          ["Metadata API (settings)"],
          ["Metadata API", "Authoritative - no change needed"], "green"),
    (190, ["AI asset inventory", "Prompts, agents, planners, evaluations"],
          ["Metadata API (file retrieve)", "Counts & presence from XML"],
          ["Tooling API (queryable)", "GenAiPromptTemplate, richer fields"], "amber"),
    (268, ["Testing Center usage", "Test definitions & whether they run"],
          ["Metadata API + Testing probe", "Existence + one live run attempt"],
          ["Testing Center API", "Historical run history & scores"], "amber"),
    (346, ["Observability & trust signals", "Toxicity, content categories, feedback"],
          ["Data Cloud Query API", "GenAIContentQuality__dlm, etc."],
          ["Data Cloud Query API", "Right source - needs cdp_query_api"], "green"),
    (424, ["AI audit trail (last 50)", "Prompt/response gateway records"],
          ["REST SOQL on *_dlm", "Works only if DLM is SOQL-exposed"],
          ["Data Cloud Query API", "Native home of the audit lake"], "amber"),
    (502, ["Setup audit (config changes)", "Who toggled which AI setting, when"],
          ["Tooling API (SetupAuditTrail)"],
          ["Tooling API", "Authoritative - approx 6mo retention"], "green"),
    (580, ["Licensing & provisioning", "Seats, capacity, users per feature"],
          ["REST SOQL", "PSL, PSA, PSG, TenantUsageEntitlement"],
          ["REST SOQL", "Authoritative - name-proof joins"], "green"),
]

SIG_FILL, SIG_LINE = "#eef2ff", "#c7d2fe"
CUR_FILL, CUR_LINE = "#eff6ff", "#93c5fd"
GREEN_FILL, GREEN_LINE = "#ecfdf5", "#86efac"
AMBER_FILL, AMBER_LINE = "#fffbeb", "#fcd34d"
SIG_LABEL, SIG_SUB = "#1e293b", "#475569"
CUR_LABEL, CUR_SUB = "#1e3a8a", "#475569"
GREEN_LABEL, GREEN_SUB = "#166534", "#15803d"
AMBER_LABEL, AMBER_SUB = "#92400e", "#b45309"
ARROW_GRAY, ARROW_AMBER = "#475569", "#d97706"


def box(draw: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, fill: str, line: str) -> None:
    draw.rounded_rectangle([s(x), s(y), s(x + w), s(y + h)], radius=s(10), fill=fill, outline=line, width=SCALE)


def text_block(draw: ImageDraw.ImageDraw, x: int, box_y: int, lines: list[str], label_color: str, sub_color: str) -> None:
    if len(lines) == 1:
        draw.text((s(x), s(box_y + 33)), lines[0], font=f(14, bold=True), fill=label_color, anchor="ls")
        return
    draw.text((s(x), s(box_y + 25)), lines[0], font=f(14, bold=True), fill=label_color, anchor="ls")
    draw.text((s(x), s(box_y + 44)), lines[1], font=f(12), fill=sub_color, anchor="ls")


def arrowhead(draw: ImageDraw.ImageDraw, x_end: int, yc: int, color: str) -> None:
    draw.polygon(
        [(s(x_end), s(yc)), (s(x_end - 8), s(yc - 4)), (s(x_end - 8), s(yc + 4))],
        fill=color,
    )


def solid_arrow(draw: ImageDraw.ImageDraw, x1: int, x2: int, yc: int, color: str) -> None:
    draw.line([(s(x1), s(yc)), (s(x2), s(yc))], fill=color, width=SCALE * 2)
    arrowhead(draw, x2, yc, color)


def dashed_arrow(draw: ImageDraw.ImageDraw, x1: int, x2: int, yc: int, color: str) -> None:
    dash, gap, pos = 6, 4, x1
    while pos < x2 - 2:
        end = min(pos + dash, x2 - 2)
        draw.line([(s(pos), s(yc)), (s(end), s(yc))], fill=color, width=SCALE * 2)
        pos = end + gap
    arrowhead(draw, x2, yc, color)


def main() -> None:
    img = Image.new("RGB", (W, H), "#f8fafc")
    draw = ImageDraw.Draw(img)

    draw.text((s(40), s(38)), "Salesforce AI Audit - Signals, Current Source, Ideal Source",
              font=f(24, bold=True), fill="#0f172a", anchor="ls")
    draw.text((s(40), s(62)),
              "Solid arrow = current source already ideal. Amber dashed arrow = an upgrade opportunity.",
              font=f(13), fill="#64748b", anchor="ls")

    draw.text((s(195), s(96)), "SIGNAL GROUP", font=f(15, bold=True), fill="#334155", anchor="ms")
    draw.text((s(580), s(96)), "CURRENT SOURCE", font=f(15, bold=True), fill="#334155", anchor="ms")
    draw.text((s(990), s(96)), "IDEAL SOURCE", font=f(15, bold=True), fill="#334155", anchor="ms")

    for y, sig, cur, ideal, tone in ROWS:
        yc = y + 28
        box(draw, 40, y, 310, 56, SIG_FILL, SIG_LINE)
        text_block(draw, 56, y, sig, SIG_LABEL, SIG_SUB)

        solid_arrow(draw, 350, 423, yc, ARROW_GRAY)

        box(draw, 425, y, 310, 56, CUR_FILL, CUR_LINE)
        text_block(draw, 441, y, cur, CUR_LABEL, CUR_SUB)

        if tone == "amber":
            dashed_arrow(draw, 735, 833, yc, ARROW_AMBER)
            box(draw, 835, y, 310, 56, AMBER_FILL, AMBER_LINE)
            text_block(draw, 851, y, ideal, AMBER_LABEL, AMBER_SUB)
        else:
            solid_arrow(draw, 735, 833, yc, ARROW_GRAY)
            box(draw, 835, y, 310, 56, GREEN_FILL, GREEN_LINE)
            text_block(draw, 851, y, ideal, GREEN_LABEL, GREEN_SUB)

    draw.rounded_rectangle([s(40), s(664), s(58), s(682)], radius=s(4), fill=GREEN_FILL, outline=GREEN_LINE, width=SCALE)
    draw.text((s(66), s(678)), "Current source already ideal", font=f(12), fill="#475569", anchor="ls")
    draw.rounded_rectangle([s(290), s(664), s(308), s(682)], radius=s(4), fill=AMBER_FILL, outline=AMBER_LINE, width=SCALE)
    draw.text((s(316), s(678)), "Upgrade opportunity (amber dashed)", font=f(12), fill="#475569", anchor="ls")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT, "PNG")
    print(f"PNG written: {OUT} ({img.width}x{img.height})")


if __name__ == "__main__":
    main()
