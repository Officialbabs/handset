"""How Handset looks: one stylesheet for every window, in the desktop's light or dark and in the
accent that follows the wallpaper.

The colours are computed here (the accent roles and the tint the surfaces take from it, ported
from the design language's build script, with nothing but the standard library) and written as
CSS variables in front of look.css, which does the shapes. The stylesheet is made again when the
system's light/dark changes and when the accent changes (the accent file below, or the system's
own accent colour); amber is the default.

The page helper at the bottom gives a window's page its large title: the title and one line of
words under it start on the page, and the bar only shows the title once it has scrolled away.
"""

from __future__ import annotations

import math
import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import system  # noqa: E402

# Where the desktop leaves the wallpaper's accent: a first line "#rrggbb", or "amber".
ACCENT_FILE = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"),
                           "ada-liquid-glass", "accent")

# ---- Colour maths (sRGB, OKLab and OKLCH; contrast ratios) ----------------------------------------


def rgba(text: str) -> tuple[float, float, float, float]:
    text = text.strip()
    if text.startswith("#"):
        return (int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16), 1.0)
    inner = text[text.index("(") + 1:text.index(")")].split(",")
    return (float(inner[0]), float(inner[1]), float(inner[2]), float(inner[3]) if len(inner) > 3 else 1.0)


def with_alpha(colour: str, alpha: float) -> str:
    r, g, b, _ = rgba(colour)
    return f"rgba({int(r)},{int(g)},{int(b)},{alpha})"


def over(top, bottom):
    r1, g1, b1, a = rgba(top) if isinstance(top, str) else top
    r2, g2, b2, _ = rgba(bottom) if isinstance(bottom, str) else bottom
    return (r1 * a + r2 * (1 - a), g1 * a + g2 * (1 - a), b1 * a + b2 * (1 - a), 1.0)


def lum(colour) -> float:
    r, g, b, _ = rgba(colour) if isinstance(colour, str) else colour
    channels = []
    for value in (r, g, b):
        value /= 255
        channels.append(value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def ratio(fg, bg) -> float:
    high, low = sorted([lum(fg), lum(bg)], reverse=True)
    return (high + 0.05) / (low + 0.05)


def _lin(value: float) -> float:
    value /= 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _gam(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def _oklab(r: float, g: float, b: float) -> tuple[float, float, float]:
    cube = lambda x: math.copysign(abs(x) ** (1 / 3), x)  # noqa: E731
    l = cube(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m = cube(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s = cube(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
            1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
            0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s)


def lch(colour: str) -> tuple[float, float, float]:
    """sRGB to OKLCH: lightness 0-1, chroma, hue in degrees."""
    r, g, b, _ = rgba(colour)
    L, A, B = _oklab(_lin(r), _lin(g), _lin(b))
    return L, math.hypot(A, B), math.degrees(math.atan2(B, A)) % 360


def _lin_rgb(L: float, C: float, h: float) -> tuple[float, float, float]:
    A, B = C * math.cos(math.radians(h)), C * math.sin(math.radians(h))
    l = (L + 0.3963377774 * A + 0.2158037573 * B) ** 3
    m = (L - 0.1055613458 * A - 0.0638541728 * B) ** 3
    s = (L - 0.0894841775 * A - 1.2914855480 * B) ** 3
    return (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
            -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
            -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)


def oklch_hex(L: float, C: float, h: float) -> str:
    """OKLCH to hex, lowering chroma (never hue or lightness) until it fits sRGB."""
    fits = lambda c: all(-1e-7 <= x <= 1 + 1e-7 for x in _lin_rgb(L, c, h))  # noqa: E731
    if not fits(C):
        lo, hi = 0.0, C
        for _ in range(30):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if fits(mid) else (lo, mid)
        C = lo
    return "#%02X%02X%02X" % tuple(round(_gam(x) * 255) for x in _lin_rgb(L, C, h))


def angle(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


def mix_oklab(a: str, b: str, t: float) -> str:
    """t of colour a mixed into b, in OKLab (the hue holds as it fades)."""
    la, lb = lch(a), lch(b)
    parts = []
    for L, C, h in (la, lb):
        parts.append((L, C * math.cos(math.radians(h)), C * math.sin(math.radians(h))))
    L, x, y = (parts[1][i] + (parts[0][i] - parts[1][i]) * t for i in range(3))
    return oklch_hex(L, math.hypot(x, y), math.degrees(math.atan2(y, x)) % 360)


# Machado, Oliveira and Fernandes (2009) colour-vision transforms, linear RGB.
MACHADO = {"protan": ((0.152286, 1.052583, -0.204868), (0.114503, 0.786281, 0.099216), (-0.003882, -0.048116, 1.051998)),
           "deutan": ((0.367322, 0.860646, -0.227968), (0.280085, 0.672501, 0.047413), (-0.011820, 0.042940, 0.968881))}


def _lab_under(colour: str, kind: str | None):
    r, g, b, _ = rgba(colour)
    linear = (_lin(r), _lin(g), _lin(b))
    if kind:
        linear = tuple(max(0.0, min(1.0, sum(row[i] * linear[i] for i in range(3)))) for row in MACHADO[kind])
    return _oklab(*linear)


def cvd_dE(a: str, b: str) -> float:
    """The smallest OKLab distance (x100) between two colours in normal vision, protanopia and deuteranopia."""
    return min(100 * math.dist(_lab_under(a, kind), _lab_under(b, kind)) for kind in (None, "protan", "deutan"))


# ---- The language's numbers (its tokens) --------------------------------------------------------

PARAMS = {"greyChroma": 0.025, "chroma": (0.10, 0.17), "snapToAmber": 10, "warmHues": (50, 130),
          "darkFillL": (0.772, 0.86), "textContrast": 4.6, "askWithin": 40, "graphics": 3.0,
          "vivid": {"maxTurn": 15, "apart": 24, "perDegree": 0.001, "fillTurn": 20},
          "darkInkHues": (85, 130), "yellowFill": {"apartFromCaution": 8, "standOff": 1.5},
          "onColour": {"darkInkL": 0.25, "chromaFactor": 0.6, "chromaCap": 0.08}}
TINT = {"mix": {"dark": 0.1, "light": 0.1}, "maxChroma": {"dark": 0.012, "light": 0.010},
        "warmMaxChroma": {"dark": 0.008, "light": 0.007}, "warmHues": (30, 95)}
SURFACES = ("canvas", "base", "well", "container", "raised")
THEMES = {
    "dark": {"canvas": "#0F1012", "base": "#17181B", "well": "#17181B", "container": "#1F2023", "raised": "#27292C",
             "good": "#5FD39A", "warn": "#FAE353", "bad": "#F77A84", "calm": "#7FC8D9", "ask": "#B9A2FF",
             "tintAlpha": 0.13, "warnFill": "#FAE353",
             "accent": "#F2A04A", "accentText": "#F2A04A", "onAccent": "#341B00", "accentMark": "#F2A04A",
             "state": "#F2A04A", "onState": "#341B00"},
    "light": {"canvas": "#F0F0F2", "base": "#F8F8F9", "well": "#F0F0F2", "container": "#FFFFFF", "raised": "#F2F2F4",
              "good": "#0A7244", "warn": "#4A4400", "bad": "#BB2737", "calm": "#0B6D81", "ask": "#674CD3",
              "tintAlpha": 0.10, "warnFill": "#FFD43B",
              "accent": "#C35300", "accentText": "#A74500", "onAccent": "#FFFFFF", "accentMark": "#C35300",
              "state": "#C35300", "onState": "#FFFFFF"}}
ROLES = ("accent", "accentText", "onAccent", "accentMark", "state", "onState")


# ---- The accent from a wallpaper colour ---------------------------------------------------------


def surface_tint(colour: str, accent: str, theme: str) -> str:
    """An app surface with the accent's hue and chroma, keeping its own lightness (The Tonal Surface Rule)."""
    L0 = lch(colour)[0]
    _, C, h = lch(mix_oklab(accent, colour, TINT["mix"][theme]))
    return oklch_hex(L0, min(C, tint_cap(accent, theme)), h)


def tint_cap(accent: str, theme: str) -> float:
    """The most chroma a tinted surface may take: less for warm hues, which turn brown or peach sooner."""
    lo, hi = TINT["warmHues"]
    warm = lo <= lch(accent)[2] < hi
    return TINT["warmMaxChroma" if warm else "maxChroma"][theme]


def _lightest(C: float, h: float, ok) -> str:
    """The lightest lightness at hue h whose colour still passes ok (ok holds for dark colours)."""
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ok(oklch_hex(mid, C, h)) else (lo, mid)
    return oklch_hex(lo, C, h)


def on_shade(fill: str, need: float | None = None) -> str:
    """Ink on a coloured fill in Dark: the fill's own deep shade, never neutral black."""
    R = PARAMS["onColour"]
    _, chroma, hue = lch(fill)
    L = R["darkInkL"]
    ink = oklch_hex(L, min(chroma * R["chromaFactor"], R["chromaCap"]), hue)
    while need and ratio(ink, fill) < need and L > 0.05:
        L -= 0.01
        ink = oklch_hex(L, min(chroma * R["chromaFactor"], R["chromaCap"]), hue)
    return ink


def _vivid(C: float, h: float, ok, theme: str, turn: int | None = None) -> str:
    """A deep tone that keeps its colour: the lightest passing tone, with the hue turned a little toward
    where sRGB holds more chroma at that depth, and apart from the meaning tones."""
    V = PARAMS["vivid"]
    colours = THEMES[theme]
    own = [lch(colours[t])[2] for t in ("good", "warn", "bad", "calm")]
    ask_hue = lch(colours["ask"])[2]
    best = None
    for t in range(-(turn or V["maxTurn"]), (turn or V["maxTurn"]) + 1):
        hue = (h + t) % 360
        if t and (any(angle(hue, o) < V["apart"] for o in own) or angle(hue, ask_hue) < max(V["apart"], 40 - 10)):
            continue
        hx = _lightest(C, hue, ok)
        score = lch(hx)[1] - V["perDegree"] * abs(t)
        if best is None or score > best[0]:
            best = (score, hx)
    return best[1]


def accent_set(seed: str) -> tuple[str, dict[str, dict[str, str]]]:
    """The accent roles for a wallpaper colour, in both themes: (how it was made, {theme: {role: hex}}).
    Roles: accent (fill), accentText, onAccent (words on the fill), accentMark, state, onState."""
    P = PARAMS
    amber = {name: {role: THEMES[name][role] for role in ROLES} for name in THEMES}
    L0, C0, h = lch(seed)
    if C0 < P["greyChroma"]:
        return "amber-grey", amber
    if angle(h, lch(THEMES["dark"]["accent"])[2]) <= P["snapToAmber"]:
        return "amber-near", amber
    need = P["textContrast"]
    C = min(max(C0, P["chroma"][0]), P["chroma"][1])
    warm = P["warmHues"][0] <= h < P["warmHues"][1]
    yellow = P["darkInkHues"][0] <= h < P["darkInkHues"][1]
    out = {}
    for name in ("dark", "light"):
        c = THEMES[name]

        def text_ok(hx, fill):
            # Text on its tint passes over every surface, and over their slight accent tint.
            tinted = lambda s: over(with_alpha(fill, c["tintAlpha"]), surface_tint(c[s], fill, name))  # noqa: E731
            return (all(ratio(hx, c[s]) >= need for s in SURFACES)
                    and all(ratio(hx, tinted(s)) >= need + 0.05 for s in SURFACES))

        def mark_ok(hx):
            return (all(ratio(hx, c[s]) >= P["graphics"] for s in SURFACES)
                    and all(ratio(hx, surface_tint(c[s], hx, name)) >= P["graphics"] for s in SURFACES))

        if name == "dark":
            L = min(max(L0, P["darkFillL"][0]), P["darkFillL"][1])
            while L < 1 and not (text_ok(oklch_hex(L, C, h), oklch_hex(L, C, h))
                                 and ratio(on_shade(oklch_hex(L, C, h), need), oklch_hex(L, C, h)) >= need):
                L += 0.002
            fill = text = oklch_hex(L, C, h)
            on = on_shade(fill, need)
        elif warm and not yellow:   # white on colour: the brightest vivid tone that carries white words
            on = "#FFFFFF"
            fill = _vivid(max(C, P["chroma"][1]), h,
                          lambda hx: ratio(on, hx) >= need and mark_ok(hx), name, turn=P["vivid"]["fillTurn"])
            text = _vivid(C, h, lambda hx: text_ok(hx, fill), name)
        elif warm:   # yellow and lime: a bright fill with its own deep shade as ink
            deep = _vivid(C, h, mark_ok, name)
            Y = P["yellowFill"]
            level, fill = 0.95, deep
            while level > lch(deep)[0]:
                candidate = oklch_hex(level, P["chroma"][1], h)
                if (cvd_dE(candidate, c["warnFill"]) >= Y["apartFromCaution"] and ratio(candidate, c["container"]) >= Y["standOff"]
                        and ratio(on_shade(candidate, need), candidate) >= need):
                    fill = candidate
                    break
                level -= 0.005
            text = _vivid(C, h, lambda hx: text_ok(hx, deep), name)
            on = on_shade(fill, need)
        else:
            on = "#FFFFFF"
            fill = text = _vivid(C, h, lambda hx: text_ok(hx, hx) and ratio(on, hx) >= need, name)
        mark = fill if (name == "dark" or (warm and not yellow)) else _vivid(
            C, h, lambda hx: all(ratio(hx, c[s]) >= P["graphics"] for s in SURFACES), name)
        state = deep if (name == "light" and warm and yellow) else (mark if name == "dark" else fill)
        out[name] = {"accent": fill, "accentText": text, "onAccent": on, "accentMark": mark, "state": state,
                     "onState": on if state == fill else on_shade(state, need)}
    return "made", out


# ---- The seed: where the accent comes from ------------------------------------------------------


def parse_seed(text: str) -> str | None:
    """A seed colour from the accent file's first line: "#rrggbb", or "amber" (no seed: the default)."""
    words = text.strip().splitlines()[0].strip() if text.strip() else ""
    if words.startswith("#") and len(words) == 7:
        try:
            int(words[1:], 16)
            return words
        except ValueError:
            return None
    return None


def hex_of(colour: Gdk.RGBA) -> str:
    return "#%02X%02X%02X" % tuple(round(max(0.0, min(1.0, x)) * 255) for x in (colour.red, colour.green, colour.blue))


def seed() -> str:
    """The wallpaper's accent, in order: the accent file, the system's accent colour, amber."""
    amber = THEMES["dark"]["accent"]
    try:
        with open(ACCENT_FILE, encoding="utf-8") as file:
            text = file.read()
    except OSError:
        text = None
    if text is not None:
        return parse_seed(text) or amber  # "amber" or anything unreadable: the default
    manager = Adw.StyleManager.get_default()
    if getattr(manager, "get_system_supports_accent_colors", lambda: False)():
        return hex_of(manager.get_accent_color_rgba())
    return amber


# ---- The palette and the stylesheet -------------------------------------------------------------

INK = {"dark": "#EEEFF1", "light": "#17181B"}
SUB = {"dark": "#A7AAB0", "light": "#575A61"}
SUB_HIGH = {"dark": "#C6C8CD", "light": "#404349"}
CONTROL = {"dark": "#77787B", "light": "#848486"}  # the off switch's track, scroll thumbs, slider tracks
STRONG = {"dark": 560, "light": 600}
SHADOWS = {
    "dark": ("0 1px 2px rgba(0,0,0,.32), 0 2px 6px rgba(0,0,0,.18)",
             "0 2px 6px rgba(0,0,0,.26), 0 12px 32px rgba(0,0,0,.30)",
             "0 4px 12px rgba(0,0,0,.30), 0 24px 56px rgba(0,0,0,.50)"),
    "light": ("0 1px 2px rgba(23,24,27,.10), 0 2px 6px rgba(23,24,27,.06)",
              "0 2px 6px rgba(23,24,27,.08), 0 12px 32px rgba(23,24,27,.14)",
              "0 4px 12px rgba(23,24,27,.10), 0 24px 56px rgba(23,24,27,.18)")}


def palette(theme: str, seed_colour: str) -> dict[str, str]:
    """Every colour a window uses, for one theme and one wallpaper colour: the neutral ladder tinted
    with the accent, the accent's roles, the tones and the layers on ink."""
    colours = THEMES[theme]
    roles = accent_set(seed_colour)[1][theme]
    surfaces = {s: surface_tint(colours[s], roles["accent"], theme) if colours[s] != "#FFFFFF" else "#FFFFFF"
                for s in SURFACES}
    ink = INK[theme]
    r, g, b, _ = rgba(ink)
    layer = lambda a: f"rgba({int(r)},{int(g)},{int(b)},{a})"  # noqa: E731
    dark = theme == "dark"
    tint = with_alpha(roles["accent"], colours["tintAlpha"])
    bad, good = colours["bad"], colours["good"]
    # Ground under the groups and tile for the rows: the tile is always the brighter.
    ground, tile = (surfaces["base"], surfaces["raised"]) if dark else (surfaces["canvas"], surfaces["container"])
    return {
        "canvas": surfaces["canvas"], "base": surfaces["base"], "well": surfaces["well"], "container": surfaces["container"],
        "raised": surfaces["raised"] if dark else surfaces["container"],  # menus, dialogs, toasts: white in Light
        "ground": ground, "tile": tile,
        "ink": ink, "sub": SUB[theme], "sub-high": SUB_HIGH[theme],
        "field": layer(0.06 if dark else 0.10), "control-fill": layer(0.08), "strong-fill": layer(0.12),
        "track-fill": layer(0.14), "placeholder": layer(0.07), "hover": layer(0.05), "press": layer(0.10),
        "accent": roles["accent"], "on-accent": roles["onAccent"], "accent-text": roles["accentText"],
        "accent-mark": roles["accentMark"], "accent-tint": tint,
        "state": roles["state"], "on-state": roles["onState"], "control": CONTROL[theme],
        "bad": bad, "bad-tint": with_alpha(bad, colours["tintAlpha"]), "good": good,
        "good-tint": with_alpha(good, colours["tintAlpha"]),
        "warn": colours["warn"], "warn-tint": colours["warnFill"] if not dark else with_alpha(colours["warn"], 0.13),
        "on-warn": "#2A2000", "ring": ink, "dim": "rgba(0,0,0,0.40)" if dark else "rgba(0,0,0,0.20)",
        "e1": SHADOWS[theme][0], "e2": SHADOWS[theme][1], "e3": SHADOWS[theme][2],
        "strong-weight": str(STRONG[theme]),
    }


def variables(theme: str, seed_colour: str) -> str:
    """The `:root` block: libadwaita's own variables turned to the language's, and ours (--ada-*)."""
    p = palette(theme, seed_colour)
    clear = "transparent"
    adw = {
        "window-bg-color": p["base"], "window-fg-color": p["ink"], "view-bg-color": p["base"], "view-fg-color": p["ink"],
        "card-bg-color": p["tile"], "card-fg-color": p["ink"], "card-shade-color": clear,
        "headerbar-bg-color": p["ground"], "headerbar-fg-color": p["ink"], "headerbar-backdrop-color": p["ground"],
        "headerbar-border-color": clear, "headerbar-shade-color": clear, "headerbar-darker-shade-color": clear,
        "sidebar-bg-color": p["canvas"], "sidebar-fg-color": p["ink"], "sidebar-backdrop-color": p["canvas"],
        "sidebar-border-color": clear, "sidebar-shade-color": clear,
        "dialog-bg-color": p["raised"], "dialog-fg-color": p["ink"],
        "popover-bg-color": p["raised"], "popover-fg-color": p["ink"], "popover-shade-color": clear,
        "accent-bg-color": p["accent"], "accent-fg-color": p["on-accent"], "accent-color": p["accent-text"],
        "destructive-bg-color": p["bad-tint"], "destructive-fg-color": p["bad"], "destructive-color": p["bad"],
        "error-bg-color": p["bad-tint"], "error-fg-color": p["bad"], "error-color": p["bad"],
        "success-bg-color": p["good-tint"], "success-fg-color": p["good"], "success-color": p["good"],
        "warning-bg-color": p["warn-tint"], "warning-fg-color": p["warn"] if theme == "dark" else p["on-warn"],
        "warning-color": p["warn"],
        "border-color": clear, "border-opacity": "0", "shade-color": clear, "scrollbar-outline-color": clear,
        "dim-opacity": "1", "disabled-opacity": "0.4", "window-radius": "16px",
        "active-toggle-bg-color": p["tile"], "active-toggle-fg-color": p["ink"],
    }
    lines = [f"  --{name}: {value};" for name, value in adw.items()]
    lines += [f"  --ada-{name}: {value};" for name, value in p.items()]
    return ":root {\n" + "\n".join(lines) + "\n}\n"


def stylesheet(theme: str, seed_colour: str) -> str:
    with open(os.path.join(os.path.dirname(__file__), "look.css"), encoding="utf-8") as file:
        css = file.read()
    return variables(theme, seed_colour) + css.replace("%STRONG%", str(STRONG[theme])).replace("%SANS%", system.SANS)


def whole_pixel_text(automatic: bool, scales: list[float]) -> bool:
    """Whether text goes on whole pixels: when the desktop leaves the choice to GTK (`automatic`)
    and every screen shows one pixel per point. GTK's own choice there places each letter at a
    fraction of a pixel and leaves its strokes unhinted across, so on such a screen the same letter
    comes out sharp in one place and soft in the next and the gaps between letters wander. On a
    denser screen (scale 2 and up, or a fractional scale) its own choice is the better one."""
    return automatic and bool(scales) and max(scales) <= 1


def crisp_text(display: Gdk.Display) -> bool:
    """Set this app's text on whole pixels where `whole_pixel_text` says so: the hinting style the
    desktop asks for (slight where it asks for none) with the letters' advances rounded to whole
    pixels. A desktop that chose its own text settings keeps them."""
    settings = Gtk.Settings.get_for_display(display)
    monitors = display.get_monitors()
    scales = []
    for i in range(monitors.get_n_items()):
        monitor = monitors.get_item(i)
        scales.append(monitor.get_scale() if hasattr(monitor, "get_scale") else monitor.get_scale_factor())
    if not whole_pixel_text(settings.props.gtk_font_rendering == Gtk.FontRendering.AUTOMATIC, scales):
        return False
    style = settings.props.gtk_xft_hintstyle
    settings.props.gtk_font_rendering = Gtk.FontRendering.MANUAL
    settings.props.gtk_xft_antialias = 1
    settings.props.gtk_xft_hinting = 1
    settings.props.gtk_xft_hintstyle = style if style in ("hintslight", "hintmedium", "hintfull") else "hintslight"
    settings.props.gtk_hint_font_metrics = True
    return True


class Look:
    """The installed stylesheet, made again when the theme or the accent changes."""

    def __init__(self):
        self.provider = Gtk.CssProvider()
        self.monitor = None
        self.manager = Adw.StyleManager.get_default()
        self.manager.connect("notify::dark", lambda *_a: self.refresh())
        self.manager.connect("notify::accent-color-rgba", lambda *_a: self.refresh())
        file = Gio.File.new_for_path(ACCENT_FILE)
        try:
            self.monitor = file.monitor_file(Gio.FileMonitorFlags.NONE, None)
            self.monitor.connect("changed", lambda *_a: GLib.idle_add(self.refresh))
        except GLib.Error:
            pass
        display = Gdk.Display.get_default()
        if display:
            Gtk.StyleContext.add_provider_for_display(display, self.provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            crisp_text(display)
        self.refresh()

    def refresh(self):
        theme = "dark" if self.manager.get_dark() else "light"
        self.provider.load_from_string(stylesheet(theme, seed()))
        return GLib.SOURCE_REMOVE


LOOK: Look | None = None


def load() -> Look:
    """Install the stylesheet on the default display, once, for every window."""
    global LOOK
    if LOOK is None:
        LOOK = Look()
    return LOOK


# ---- A page with its large title ---------------------------------------------------------------


class Page:
    """A page: the bar (back and tools at the top, its title fading in once the large title has
    scrolled under it), then the large title with a line of words under it, then `body` for the groups."""

    def __init__(self, title: str, subtext: str = ""):
        self.header = Adw.HeaderBar()
        self.bar_title = Gtk.Label(label=title, css_classes=["ada-bar-title"])
        self.header.set_title_widget(self.bar_title)
        self.title = Gtk.Label(label=title, xalign=0, wrap=True, css_classes=["ada-title"])
        self.subtext = Gtk.Label(label=subtext, xalign=0, wrap=True, visible=bool(subtext), css_classes=["ada-subtext"])
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_start=32, margin_end=32, margin_top=24,
                         margin_bottom=32)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_bottom=12)
        words.append(self.title)
        words.append(self.subtext)
        column.append(words)
        column.append(self.body)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, css_classes=["ada-page"])
        self.scroller.set_child(Adw.Clamp(child=column, maximum_size=680, tightening_threshold=560))
        self.scroller.get_vadjustment().connect("value-changed", self._scrolled)
        self.view = Adw.ToolbarView(content=self.scroller)
        self.view.add_top_bar(self.header)

    def set_title(self, title: str):
        self.title.set_label(title)
        self.bar_title.set_label(title)

    def set_subtext(self, words: str):
        self.subtext.set_label(words)
        self.subtext.set_visible(bool(words))

    def _scrolled(self, adjustment):
        gone = adjustment.get_value() > 24 + self.title.get_height() / 2
        if gone != self.bar_title.has_css_class("shown"):
            (self.bar_title.add_css_class if gone else self.bar_title.remove_css_class)("shown")

    def foot(self, *buttons: Gtk.Widget) -> Gtk.Box:
        """The page's actions as its last row, at the foot: the primary last, at the end corner."""
        row = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_start=32, margin_end=32, margin_top=12, margin_bottom=20)
        for button in buttons:
            row.append(button)
        self.view.add_bottom_bar(row)
        return row
