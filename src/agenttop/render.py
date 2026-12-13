"""Cell canvas, theme, braille graphs, meters and formatting shared by the TUI and --once output."""
from __future__ import annotations

import math
import unicodedata

from wcwidth import wcwidth

# ------------------------------------------------------------------ theme (xterm-256 indices)
BORDER = 244
TITLE = 255
HOTKEY = 210
MAIN = 252
DIM = 245
FAINT = 238
CYAN = 44
GREEN = 78
AMBER = 214
RED = 203
SELECT_BG = 236

GRADIENTS = {
    "cpu": (30, 36, 37, 43, 44, 80, 116, 151, 186, 221, 215, 209, 203),
    "gpu": (60, 61, 62, 63, 69, 105, 141, 177, 213, 212, 211),
    "mem": (29, 35, 71, 77, 113, 149, 185, 221, 215, 209),
    "swap": (95, 131, 167, 173, 209, 203, 197),
    "down": (24, 25, 26, 32, 33, 39, 45, 81, 117),
    "up": (53, 89, 90, 126, 127, 163, 169, 205, 211),
    "disk": (58, 64, 70, 106, 142, 178, 214),
    "tok": (94, 130, 136, 172, 178, 208, 214, 220, 227),
    "temp": (37, 43, 79, 115, 186, 221, 215, 209, 203, 196),
}


# Map semantic accents and graph ramps together, retaining status colors.
THEMES = {
    "Default": {},
    "Glacier": {**dict.fromkeys((30, 36, 37), 31), 43: 38, CYAN: 81, 80: 117, 116: 153,
                151: 159, 186: 195, HOTKEY: 147, BORDER: 67, SELECT_BG: 24, FAINT: 60},
    "Ember": {30: 94, 36: 130, 37: 166, 43: 172, CYAN: 214, 80: 215, 116: 216,
              151: 222, 186: 223, HOTKEY: 209, BORDER: 137, SELECT_BG: 52, FAINT: 95},
    "Orchid": {30: 54, 36: 91, 37: 97, 43: 134, CYAN: 177, 80: 183, 116: 189,
               151: 225, 186: 224, HOTKEY: 219, BORDER: 103, SELECT_BG: 53, FAINT: 60},
}


def grad(name: str, frac: float) -> int:
    g = GRADIENTS[name]
    if not math.isfinite(frac):
        frac = 0.0
    return g[min(len(g) - 1, max(0, int(frac * len(g))))]


BASIC = {  # 8-color fallback for selected palette indices
    BORDER: 7, TITLE: 7, HOTKEY: 1, MAIN: 7, DIM: 7, FAINT: 0, CYAN: 6, GREEN: 2, AMBER: 3, RED: 1,
}


def basic_color(c: int) -> int:
    if c in BASIC:
        return BASIC[c]
    if c < 16:
        return c % 8
    if c >= 232:
        return 7 if c > 243 else 0
    c -= 16
    r, g, b = c // 36, (c // 6) % 6, c % 6
    return (1 if r >= 3 else 0) | (2 if g >= 3 else 0) | (4 if b >= 3 else 0) or 7


# ------------------------------------------------------------------ text safety


def sanitize(s: str) -> str:
    """Drop control/format characters (terminal escapes, bidi overrides) from external text."""
    return "".join(ch for ch in s if unicodedata.category(ch)[0] != "C" or ch == " ")


def cells(s: str) -> int:
    return sum(max(wcwidth(ch), 0) for ch in s)


def clip(s: str, width: int, ellipsis: bool = True) -> str:
    if width <= 0:
        return ""
    if cells(s) <= width:
        return s
    out, used = [], 0
    limit = width - 1 if ellipsis else width
    for ch in s:
        w = max(wcwidth(ch), 0)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + ("…" if ellipsis else "")


def rjust(s: str, width: int) -> str:
    s = clip(s, width)
    return " " * (width - cells(s)) + s


def ljust(s: str, width: int) -> str:
    s = clip(s, width)
    return s + " " * (width - cells(s))


# ------------------------------------------------------------------ canvas


class Canvas:
    """Grid of (char, fg, bold, bg) cells. Wide characters occupy their cell plus an empty follower."""

    def __init__(self, w: int, h: int, unicode: bool = True):
        self.w, self.h, self.unicode = w, h, unicode
        self.ch = [[" "] * w for _ in range(h)]
        self.st = [[(MAIN, False, -1)] * w for _ in range(h)]

    def put(self, y: int, x: int, s: str, fg: int = MAIN, bold: bool = False, maxw: int | None = None, bg: int = -1) -> int:
        """Write text clipped to the canvas (and `maxw` cells). Returns cells written."""
        if not 0 <= y < self.h or x >= self.w:
            return 0
        end = self.w if maxw is None else min(self.w, x + max(0, maxw))
        col = x
        row_c, row_s = self.ch[y], self.st[y]
        for c in s:
            if not self.unicode and ord(c) > 126:
                c = ASCII_MAP.get(c, "?")
            w = wcwidth(c)
            if w < 0:
                continue
            if w == 0:
                continue
            if col + w > end:
                break
            if col >= 0:
                row_c[col], row_s[col] = c, (fg, bold, bg)
                if w == 2 and col + 1 < self.w:
                    row_c[col + 1], row_s[col + 1] = "", (fg, bold, bg)
            col += w
        return col - x

    def fill_bg(self, y: int, x: int, w: int, bg: int) -> None:
        if not 0 <= y < self.h:
            return
        for c in range(max(0, x), min(self.w, x + w)):
            fg, bold, _ = self.st[y][c]
            self.st[y][c] = (fg, bold, bg)

    def text(self) -> str:
        return "\n".join("".join(r).rstrip() for r in self.ch)

    def runs(self, y: int):
        """[(x, text, style)] for one row, merging equal styles."""
        out = []
        row_c, row_s = self.ch[y], self.st[y]
        start, cur, buf = 0, row_s[0] if self.w else None, []
        for x in range(self.w):
            if row_s[x] != cur:
                out.append((start, "".join(buf), cur))
                start, cur, buf = x, row_s[x], []
            buf.append(row_c[x])
        if buf:
            out.append((start, "".join(buf), cur))
        return out


ASCII_MAP = {
    "─": "-", "│": "|", "┌": "+", "┐": "+", "└": "+", "┘": "+", "├": "+", "┤": "+", "┬": "+", "┴": "+",
    "■": "#", "▲": "^", "▼": "v", "…": "~", "·": ".", "°": "o", "↑": "^", "↓": "v", "█": "#", "▏": "|",
    "—": "-", "−": "-", "×": "x", "Σ": "T",
}


def box(cv: Canvas, y: int, x: int, w: int, h: int, title: str = "", key: str = "", right: str = "",
        color: int = BORDER, title_color: int = TITLE) -> None:
    """Keep the title and optional status separated by a visible rule."""
    if w < 2 or h < 2:
        return
    cv.put(y, x, "┌" + "─" * (w - 2) + "┐", color)
    for r in range(1, h - 1):
        cv.put(y + r, x, "│", color)
        cv.put(y + r, x + w - 1, "│", color)
    cv.put(y + h - 1, x, "└" + "─" * (w - 2) + "┘", color)
    start = x + 2
    if title:
        if key:
            start += cv.put(y, start, f" {key}", HOTKEY, True)
        start += cv.put(y, start, f" {title} ", title_color, True, x + w - 2 - start)
    if right and x + w - cells(right) - 4 > start:
        tag(cv, y, x + w - 4 - cells(right), right)


def tag(cv: Canvas, y: int, x: int, text: str, fg: int = MAIN, bold: bool = False) -> int:
    return cv.put(y, x, f" {text} ", fg, bold)


# ------------------------------------------------------------------ graphs

UP_L = (0x40, 0x04, 0x02, 0x01)  # bottom -> top
UP_R = (0x80, 0x20, 0x10, 0x08)
DOWN_L = (0x01, 0x02, 0x04, 0x40)  # top -> bottom
DOWN_R = (0x08, 0x10, 0x20, 0x80)
ASCII_LEVELS = " .:|"


def _dots(n: int, order) -> int:
    v = 0
    for i in range(max(0, min(4, n))):
        v |= order[i]
    return v


def time_axis(cv: Canvas, y: int, x: int, w: int, span: int, times=None) -> None:
    """Label sample positions using real timestamps, even across cadence changes."""
    if span <= 0 or w < 9:
        return
    cv.put(y, x, ("─" if times else " ") * w, BORDER)
    cv.put(y, x + w - 3, "now", MAIN)
    divisions = 4 if w >= 36 else 2 if w >= 18 else 1
    for i in range(divisions):
        offset = span - i * span // divisions
        if times:
            first = times[-offset]
            if first is None or offset == 1:
                continue
            seconds = times[-1] - first
            label = f"−{seconds:.1f}s" if seconds < 10 else f"−{seconds:.0f}s"
        else:
            label = f"−{offset}m"
        if i and span < divisions:
            break
        col = max(0, i * w // divisions - len(label) // 2)
        if col + len(label) < w - 3:
            cv.put(y, x + col, label, DIM)


def graph(cv: Canvas, y: int, x: int, w: int, h: int, values, top: float, gradient: str, mirror: bool = False,
          floor_dot: bool = True) -> None:
    """Fit up to two samples per column, newest at the right. Gaps remain blank."""
    if w <= 0 or h <= 0:
        return
    need = w * 2
    vals = values[-need:]
    if not vals:
        return
    # Fit the observed window to the plot, without inventing a zero history.
    if len(vals) < need:
        vals = [vals[i * len(vals) // need] for i in range(need)]
    dots_h = h * 4
    hs = []
    for v in vals:
        if v is None:
            hs.append(-1)
            continue
        frac = 0.0 if top <= 0 else max(0.0, min(1.0, v / top))
        d = int(round(frac * dots_h))
        if d == 0 and floor_dot and v > 0:
            d = 1
        hs.append(d)
    for col in range(w):
        a, b = hs[col * 2], hs[col * 2 + 1]
        for row in range(h):  # row counted from the baseline
            na = a - row * 4 if a >= 0 else 0
            nb = b - row * 4 if b >= 0 else 0
            if na <= 0 and nb <= 0:
                break
            if cv.unicode:
                bits = (_dots(na, DOWN_L) | _dots(nb, DOWN_R)) if mirror else (_dots(na, UP_L) | _dots(nb, UP_R))
                ch = chr(0x2800 + bits)
            else:
                ch = ASCII_LEVELS[min(3, max(na, nb, 0))] if max(na, nb) < 4 else "#"
            yy = y + row if mirror else y + h - 1 - row
            level = (row + 0.5) / h
            if h >= 4 and max(na, nb) <= 4:
                level = min(1, level + 0.18)  # distinguish the leading edge from the fill
            cv.put(yy, x + col, ch, grad(gradient, level))


def recolor(cv: Canvas, y: int, x: int, w: int, h: int, values, top: float, color: int) -> None:
    """Tint the fully filled cells below `values` (a component of an already drawn area graph)."""
    if w <= 0 or h <= 0 or top <= 0:
        return
    vals = values[-w * 2:]
    if not vals:
        return
    if len(vals) < w * 2:
        vals = [vals[i * len(vals) // (w * 2)] for i in range(w * 2)]
    for col in range(w):
        pair = [v for v in vals[col * 2:col * 2 + 2] if v is not None]
        if len(pair) < 2:
            continue
        full = int(min(pair) / top * h * 4) // 4  # whole cells only; partial cells keep the total's color
        for row in range(min(full, h)):
            yy, xx = y + h - 1 - row, x + col
            if cv.ch[yy][xx] != " ":
                cv.st[yy][xx] = (color, False, cv.st[yy][xx][2])


def spark(cv: Canvas, y: int, x: int, w: int, values, top: float, gradient: str) -> None:
    """One-row braille sparkline colored by the latest value."""
    vals = [v for v in values if v is not None]
    if not vals:
        return
    last = vals[-1]
    color = grad(gradient, last / top if top else 0)
    need = w * 2
    vals = vals[-need:]
    if len(vals) % 2:
        vals.insert(0, vals[0])
    x += w - len(vals) // 2
    w = len(vals) // 2
    out = []
    for i in range(w):
        a, b = vals[2 * i], vals[2 * i + 1]
        na = max(1, min(4, round(a / top * 4))) if top else 1
        nb = max(1, min(4, round(b / top * 4))) if top else 1
        out.append(chr(0x2800 + (_dots(na, UP_L) | _dots(nb, UP_R))) if cv.unicode else ASCII_LEVELS[min(3, max(na, nb) - 1)])
    cv.put(y, x, "".join(out), color)


def meter(cv: Canvas, y: int, x: int, w: int, frac: float | None, gradient: str) -> None:
    """Gradient fill with a distinct empty track, even without color."""
    if w <= 0:
        return
    filled = 0 if frac is None or not math.isfinite(frac) else int(round(max(0.0, min(1.0, frac)) * w))
    for i in range(w):
        if i < filled:
            cv.put(y, x + i, "■", grad(gradient, i / max(1, w - 1)))
        else:
            cv.put(y, x + i, "·", DIM)


# ------------------------------------------------------------------ formatting

DASH = "—"


def fmt_bytes(n: float | None, digits: int = 1) -> str:
    if n is None:
        return DASH
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.{digits}f} {unit}"
        n /= 1024
    return DASH


def fmt_mem(n: int | None) -> str:
    """Compact process memory: 393M, 1.2G."""
    if n is None:
        return DASH
    for unit, div in (("G", 1 << 30), ("M", 1 << 20), ("K", 1 << 10)):
        if n >= div:
            v = n / div
            return f"{v:.1f}{unit}" if v < 10 else f"{v:.0f}{unit}"
    return f"{n}B"


def fmt_rate(n: float | None) -> str:
    return DASH if n is None else fmt_bytes(n) + "/s"


def fmt_rate_short(n: float | None) -> str:
    return DASH if n is None else fmt_mem(int(n)) + "/s"


def fmt_tok(n: float | None) -> str:
    if n is None:
        return DASH
    n = float(n)
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.2f}{unit}" if n / div < 10 else f"{n / div:.1f}{unit}"
    return f"{n:.0f}"


def fmt_usd(v: float | None) -> str:
    if v is None:
        return DASH
    if v < 1:
        return f"${v:.4f}"
    if v < 100:
        return f"${v:.2f}"
    return f"${v:,.0f}"


def fmt_age(sec: float | None) -> str:
    if sec is None:
        return DASH
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}"
    return f"{sec // 86400}d{(sec % 86400) // 3600}h"


def fmt_pct(v: float | None, width: int = 0) -> str:
    s = DASH if v is None else f"{v:.0f}%"
    return s.rjust(width) if width else s
