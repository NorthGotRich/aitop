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
BG = -1  # terminal default; themes may set a solid background
FORCE_BG = False  # light themes always paint their background (dark terminal text would be unreadable)
GRAPH_SYMBOL = "braille"  # "braille" | "block" | "tty"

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


ROLES = ("BORDER", "TITLE", "HOTKEY", "MAIN", "DIM", "FAINT", "CYAN", "GREEN", "AMBER", "RED", "SELECT_BG", "BG")
_BASE_ROLES = {k: globals()[k] for k in ROLES}
_BASE_GRADIENTS = dict(GRADIENTS)

# Full themes: semantic roles plus graph ramps (xterm-256 indices). "BG" is used when Theme background is on.
THEMES = {
    "Default": {},
    "Nord": {"BG": 236, "BORDER": 60, "TITLE": 255, "HOTKEY": 174, "MAIN": 253, "DIM": 246, "FAINT": 239,
             "CYAN": 110, "GREEN": 108, "AMBER": 179, "RED": 131, "SELECT_BG": 238,
             "gradients": {"cpu": (66, 67, 68, 74, 110, 109, 108, 144, 180, 179, 173, 131),
                           "gpu": (60, 61, 67, 103, 139, 140, 176, 175), "mem": (65, 66, 108, 144, 179, 173),
                           "down": (24, 67, 68, 110, 116, 153), "up": (96, 132, 138, 174, 175, 181),
                           "tok": (137, 173, 179, 180, 186, 187), "temp": (66, 108, 144, 179, 173, 131)}},
    "Gruvbox": {"BG": 235, "BORDER": 239, "TITLE": 229, "HOTKEY": 208, "MAIN": 223, "DIM": 246, "FAINT": 237,
                "CYAN": 109, "GREEN": 142, "AMBER": 214, "RED": 167, "SELECT_BG": 237,
                "gradients": {"cpu": (100, 106, 142, 148, 184, 214, 208, 166, 167),
                              "gpu": (96, 132, 175, 176, 211), "mem": (64, 106, 142, 172, 208),
                              "down": (66, 109, 108, 72), "up": (132, 168, 175, 211),
                              "tok": (130, 166, 172, 208, 214, 220), "temp": (106, 142, 214, 208, 166, 167)}},
    "Dracula": {"BG": 236, "BORDER": 61, "TITLE": 231, "HOTKEY": 212, "MAIN": 255, "DIM": 103, "FAINT": 239,
                "CYAN": 117, "GREEN": 84, "AMBER": 228, "RED": 203, "SELECT_BG": 239,
                "gradients": {"cpu": (61, 62, 98, 134, 141, 176, 212, 211, 210, 203),
                              "gpu": (60, 97, 133, 169, 205, 212), "mem": (29, 35, 84, 120, 228, 215),
                              "down": (25, 32, 38, 117, 159), "up": (90, 126, 162, 212, 218),
                              "tok": (136, 178, 220, 228, 229), "temp": (84, 120, 228, 215, 209, 203)}},
    "Tokyo Night": {"BG": 234, "BORDER": 60, "TITLE": 189, "HOTKEY": 204, "MAIN": 189, "DIM": 103, "FAINT": 236,
                    "CYAN": 111, "GREEN": 150, "AMBER": 179, "RED": 204, "SELECT_BG": 237,
                    "gradients": {"cpu": (61, 62, 68, 74, 111, 147, 183, 218, 211, 204),
                                  "gpu": (97, 134, 141, 176, 183), "mem": (66, 72, 108, 150, 186, 179),
                                  "down": (24, 31, 74, 117, 153), "up": (96, 133, 169, 205, 211),
                                  "tok": (137, 173, 179, 215, 222), "temp": (72, 108, 150, 179, 209, 204)}},
    "Catppuccin Mocha": {"BG": 235, "BORDER": 60, "TITLE": 189, "HOTKEY": 211, "MAIN": 189, "DIM": 103, "FAINT": 237,
                         "CYAN": 117, "GREEN": 150, "AMBER": 216, "RED": 211, "SELECT_BG": 238,
                         "gradients": {"cpu": (60, 61, 104, 111, 117, 152, 151, 186, 216, 211),
                                       "gpu": (97, 140, 183, 219), "mem": (65, 108, 150, 186, 216, 211),
                                       "down": (61, 104, 111, 117, 153), "up": (96, 139, 176, 183, 218),
                                       "tok": (180, 216, 223, 229), "temp": (151, 186, 216, 210, 211)}},
    "One Dark": {"BG": 235, "BORDER": 59, "TITLE": 255, "HOTKEY": 204, "MAIN": 249, "DIM": 243, "FAINT": 237,
                 "CYAN": 74, "GREEN": 114, "AMBER": 180, "RED": 204, "SELECT_BG": 237,
                 "gradients": {"cpu": (23, 30, 37, 74, 114, 150, 180, 173, 204), "gpu": (61, 98, 134, 170, 176),
                               "mem": (29, 65, 114, 150, 180, 173), "down": (24, 31, 74, 75, 117),
                               "up": (97, 133, 170, 176, 212), "tok": (137, 173, 180, 215, 222),
                               "temp": (114, 150, 180, 173, 204)}},
    "Solarized Dark": {"BG": 234, "BORDER": 240, "TITLE": 230, "HOTKEY": 166, "MAIN": 248, "DIM": 244, "FAINT": 236,
                       "CYAN": 37, "GREEN": 106, "AMBER": 136, "RED": 160, "SELECT_BG": 235,
                       "gradients": {"cpu": (24, 31, 37, 36, 106, 142, 136, 166, 160), "gpu": (61, 62, 99, 125, 162),
                                     "mem": (29, 36, 106, 136, 166), "down": (24, 25, 33, 37, 73),
                                     "up": (90, 125, 162, 168, 169), "tok": (94, 130, 136, 172, 178),
                                     "temp": (37, 106, 136, 166, 160)}},
    "Everforest": {"BG": 236, "BORDER": 243, "TITLE": 223, "HOTKEY": 174, "MAIN": 187, "DIM": 245, "FAINT": 238,
                   "CYAN": 109, "GREEN": 144, "AMBER": 179, "RED": 167, "SELECT_BG": 238,
                   "gradients": {"cpu": (65, 108, 144, 150, 186, 179, 173, 167), "gpu": (96, 132, 139, 175),
                                 "mem": (65, 108, 144, 186, 179), "down": (66, 73, 109, 110, 152),
                                 "up": (96, 132, 138, 175, 181), "tok": (137, 173, 179, 180, 186),
                                 "temp": (108, 144, 179, 173, 167)}},
    "Rosé Pine": {"BG": 234, "BORDER": 60, "TITLE": 189, "HOTKEY": 211, "MAIN": 188, "DIM": 103, "FAINT": 236,
                  "CYAN": 152, "GREEN": 109, "AMBER": 222, "RED": 204, "SELECT_BG": 237,
                  "gradients": {"cpu": (24, 31, 67, 109, 152, 183, 217, 222, 204), "gpu": (97, 140, 183, 219),
                                "mem": (31, 73, 109, 152, 222), "down": (24, 31, 73, 152, 153),
                                "up": (96, 139, 183, 217, 218), "tok": (180, 216, 222, 223),
                                "temp": (109, 152, 222, 217, 204)}},
    "Kanagawa": {"BG": 235, "BORDER": 59, "TITLE": 230, "HOTKEY": 167, "MAIN": 187, "DIM": 243, "FAINT": 237,
                 "CYAN": 110, "GREEN": 107, "AMBER": 179, "RED": 167, "SELECT_BG": 238,
                 "gradients": {"cpu": (24, 60, 67, 110, 107, 143, 179, 173, 167), "gpu": (60, 97, 140, 176),
                               "mem": (65, 107, 143, 179, 173), "down": (24, 60, 67, 110, 152),
                               "up": (96, 139, 140, 176, 211), "tok": (137, 179, 180, 186, 223),
                               "temp": (107, 143, 179, 173, 167)}},
    "Matrix": {"BG": 232, "BORDER": 22, "TITLE": 46, "HOTKEY": 118, "MAIN": 40, "DIM": 28, "FAINT": 234,
               "CYAN": 46, "GREEN": 46, "AMBER": 154, "RED": 196, "SELECT_BG": 22,
               "gradients": {k: (22, 28, 34, 40, 46, 82, 118, 154, 190) for k in _BASE_GRADIENTS}},
    # GitHub's dark (Primer) palette in xterm-256: canvas #0d1117, fg #e6edf3, muted #7d8590, border #30363d,
    # accent #58a6ff, success #3fb950, attention #d29922, danger #f85149, done #a371f7; CPU and memory use the
    # contribution-graph greens.
    "GitHub Dark": {"BG": 233, "BORDER": 238, "TITLE": 255, "HOTKEY": 75, "MAIN": 254, "DIM": 245, "FAINT": 238,
                    "CYAN": 75, "GREEN": 71, "AMBER": 178, "RED": 203, "SELECT_BG": 236,
                    "gradients": {"cpu": (28, 34, 35, 71, 77, 178, 172, 203),
                                  "gpu": (61, 98, 141, 183), "mem": (28, 34, 35, 71, 77, 114),
                                  "down": (25, 32, 33, 75, 117), "up": (98, 141, 177, 183),
                                  "tok": (130, 172, 178, 214, 221), "temp": (71, 77, 178, 172, 203)}},
    "Graphite": {"BG": 234, "BORDER": 241, "TITLE": 255, "HOTKEY": 152, "MAIN": 251, "DIM": 246, "FAINT": 238,
                 "CYAN": 152, "GREEN": 108, "AMBER": 180, "RED": 174, "SELECT_BG": 238,
                 "gradients": {"cpu": (240, 243, 246, 249, 252, 255), "mem": (240, 243, 246, 108, 151),
                               "down": (240, 244, 248, 152), "up": (240, 243, 246, 250),
                               "tok": (241, 245, 249, 180, 223), "temp": (243, 248, 108, 180, 174)}},
    "Slate": {"BG": 235, "BORDER": 60, "TITLE": 253, "HOTKEY": 153, "MAIN": 250, "DIM": 246, "FAINT": 238,
              "CYAN": 110, "GREEN": 109, "AMBER": 180, "RED": 175, "SELECT_BG": 238,
              "gradients": {"cpu": (60, 67, 103, 110, 152, 153), "mem": (60, 66, 109, 152),
                            "down": (60, 67, 110, 153), "up": (60, 103, 146, 189),
                            "tok": (60, 103, 146, 152, 189), "temp": (66, 109, 152, 180, 175)}},
    # Grays chosen for contrast on dark terminals (≥4.5:1 text, ≥3:1 rules, tracks and graph dots).
    "Monochrome": {"BG": 233, "BORDER": 244, "TITLE": 255, "HOTKEY": 255, "MAIN": 252, "DIM": 249, "FAINT": 243,
                   "CYAN": 253, "GREEN": 251, "AMBER": 255, "RED": 255, "SELECT_BG": 238,
                   "gradients": {k: (245, 247, 249, 251, 253, 255) for k in _BASE_GRADIENTS}},
    "Paper": {"light": True, "BG": 254, "BORDER": 246, "TITLE": 233, "HOTKEY": 24, "MAIN": 236,
              "DIM": 241, "FAINT": 250, "CYAN": 24, "GREEN": 22, "AMBER": 94, "RED": 124, "SELECT_BG": 250,
              "gradients": {"cpu": (245, 243, 241, 239, 237, 235), "mem": (245, 243, 241, 239, 22),
                            "down": (245, 242, 239, 24), "up": (245, 242, 239, 235),
                            "tok": (245, 242, 239, 94), "temp": (243, 240, 22, 94, 124)}},
    "Solarized Light": {"light": True, "BG": 230, "BORDER": 244, "TITLE": 235, "HOTKEY": 166, "MAIN": 240,
                        "DIM": 245, "FAINT": 187, "CYAN": 31, "GREEN": 64, "AMBER": 136, "RED": 160,
                        "SELECT_BG": 187,
                        "gradients": {"cpu": (31, 37, 36, 64, 100, 136, 130, 166, 160), "gpu": (61, 62, 98, 125, 162),
                                      "mem": (29, 64, 100, 136, 166), "down": (25, 31, 32, 37, 30),
                                      "up": (89, 125, 126, 162, 161), "tok": (94, 130, 136, 172, 166),
                                      "temp": (31, 64, 136, 166, 160)}},
    "Catppuccin Latte": {"light": True, "BG": 255, "BORDER": 248, "TITLE": 236, "HOTKEY": 161, "MAIN": 238,
                         "DIM": 245, "FAINT": 253, "CYAN": 32, "GREEN": 70, "AMBER": 172, "RED": 161,
                         "SELECT_BG": 253,
                         "gradients": {"cpu": (25, 32, 31, 70, 106, 172, 166, 161), "gpu": (61, 98, 134, 170),
                                       "mem": (29, 70, 106, 172, 166), "down": (25, 26, 32, 31, 37),
                                       "up": (91, 127, 163, 161, 162), "tok": (130, 166, 172, 208),
                                       "temp": (32, 70, 172, 166, 161)}},
    "GitHub Light": {"light": True, "BG": 231, "BORDER": 250, "TITLE": 234, "HOTKEY": 25, "MAIN": 236,
                     "DIM": 243, "FAINT": 254, "CYAN": 25, "GREEN": 28, "AMBER": 130, "RED": 160, "SELECT_BG": 254,
                     "gradients": {"cpu": (25, 26, 32, 28, 64, 130, 166, 160), "gpu": (54, 55, 92, 128),
                                   "mem": (22, 28, 64, 130, 166), "down": (17, 18, 25, 26, 32),
                                   "up": (53, 89, 125, 126, 161), "tok": (94, 130, 166, 172),
                                   "temp": (28, 64, 130, 166, 160)}},
}


_DEFAULT_PROVIDERS = {"claude": 209, "codex": 75, "cursor": 141, "copilot": 114, "openrouter": 99}
PROVIDERS = _DEFAULT_PROVIDERS.copy()


def apply_theme(name: str) -> None:
    """Swap the semantic roles and graph ramps in place; drawing code reads them at call time."""
    theme = THEMES.get(name, THEMES["Default"])
    g = globals()
    for role in ROLES:
        g[role] = theme.get(role, _BASE_ROLES[role])
    g["FORCE_BG"] = bool(theme.get("light"))
    GRADIENTS.clear()
    GRADIENTS.update(_BASE_GRADIENTS)
    for key, ramp in theme.get("gradients", {}).items():
        GRADIENTS[key] = ramp
    for key in ("gpu", "swap", "disk"):  # metrics a theme may leave to a related ramp
        if key not in theme.get("gradients", {}) and theme.get("gradients"):
            GRADIENTS[key] = theme["gradients"].get({"gpu": "up", "swap": "temp", "disk": "mem"}[key], GRADIENTS[key])
    BASIC.clear()
    if name == "Monochrome":
        # Providers are the only accents; everything else stays gray, also in 8-color terminals.
        PROVIDERS.update(_DEFAULT_PROVIDERS)
        BASIC.update((i, 7) for i in range(232, 256))
        return
    if theme:
        PROVIDERS.update(claude=g["AMBER"], codex=g["CYAN"], cursor=grad("gpu", 0.8),
                         copilot=g["GREEN"], openrouter=grad("up", 0.8))
    else:
        PROVIDERS.update(_DEFAULT_PROVIDERS)
    BASIC.update({g["BORDER"]: 7, g["TITLE"]: 7, g["HOTKEY"]: 1, g["MAIN"]: 7, g["DIM"]: 7, g["FAINT"]: 0,
                  g["CYAN"]: 6, g["GREEN"]: 2, g["AMBER"]: 3, g["RED"]: 1})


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

    def put(self, y: int, x: int, s: str, fg: int | None = None, bold: bool = False, maxw: int | None = None,
            bg: int = -1) -> int:
        """Write text clipped to the canvas (and `maxw` cells). Returns cells written."""
        if not 0 <= y < self.h or x >= self.w:
            return 0
        if fg is None:
            fg = MAIN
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
    "—": "-", "−": "-", "–": "-", "×": "x", "Σ": "T",
}


def box(cv: Canvas, y: int, x: int, w: int, h: int, title: str = "", key: str = "", right: str = "",
        color: int | None = None, title_color: int | None = None) -> None:
    """Keep the title and optional status separated by a visible rule."""
    if w < 2 or h < 2:
        return
    color = BORDER if color is None else color
    title_color = TITLE if title_color is None else title_color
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


def tag(cv: Canvas, y: int, x: int, text: str, fg: int | None = None, bold: bool = False) -> int:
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
            if cv.unicode and GRAPH_SYMBOL == "braille":
                bits = (_dots(na, DOWN_L) | _dots(nb, DOWN_R)) if mirror else (_dots(na, UP_L) | _dots(nb, UP_R))
                ch = chr(0x2800 + bits)
            elif cv.unicode and GRAPH_SYMBOL == "block":  # one solid column per cell, half-cell steps
                n = max(na, nb)
                ch = "█" if n >= 3 else ("▀" if mirror else "▄")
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
