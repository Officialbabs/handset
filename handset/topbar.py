"""The window's one bar, over the phone or the app: at its start what the window is (an app's
window: the phone's Back and the app's icon) and its name, then its tools, and at its end More and
the window's own buttons. It sits in a window handle, so held anywhere but a button it moves the
window.

Where the window is too narrow for all of it, the name goes first (an app's icon still says which
app it is, and the phone's own screen is under it), then the tools, which More's menu holds too;
More and the window buttons always stay. The tools sit in the bar's middle where there's room for
that, else straight after the name."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Pango", "1.0")

from gi.repository import Graphene, Gsk, Gtk, Pango  # noqa: E402

HEIGHT = 44  # the compact bar: slim over a phone or an app, which is what the window is for
START, END = 10, 16  # in from its edges (the window buttons 16 in from the end)
GAP = 12  # the least between its parts
NAME_GAP = 8  # between the app's icon and its name
SHORTEST_NAME = 72  # a name cut shorter than this goes altogether (a stub says nothing)


def fit(width: float, lead: float, name: float, tools: float, end: float) -> tuple[float, bool, float]:
    """Where the parts go in a bar `width` wide, from each one's own width (0: it has none):
    (the name's width, 0 where it goes; whether the tools stay; where they start)."""
    room = width - START - END - end - GAP  # for the start, the name and the tools
    tools_kept = bool(tools) and lead + (GAP if lead else 0) + tools <= room
    if not tools_kept:
        tools = 0
    left = room - lead - (NAME_GAP if lead else 0) - (GAP + tools if tools else 0)
    shown = min(name, left) if name and left >= min(name, SHORTEST_NAME) else 0
    left_end = START + lead + ((NAME_GAP if lead else 0) + shown if shown else 0)
    middle = (width - tools) / 2
    if middle >= left_end + GAP and middle + tools <= width - END - end - GAP:
        at = middle
    else:
        at = left_end + (GAP if left_end > START else 0)
    return shown, tools_kept, at


class TopBar(Gtk.Widget):
    __gtype_name__ = "HandsetTopBar"

    def __init__(self):
        super().__init__()
        self.add_css_class("handset-bar")
        self.lead = Gtk.Box(spacing=6)  # an app's window: the phone's Back, the app's icon
        self.name = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, xalign=0)
        self.name.add_css_class("handset-bar-name")
        self.tools = Gtk.Box(spacing=4)
        self.end = Gtk.Box(spacing=12)  # More, then the window buttons
        for part in self.parts():
            part.set_parent(self)

    def parts(self) -> list[Gtk.Widget]:
        return [part for part in (getattr(self, "lead", None), getattr(self, "name", None),
                                  getattr(self, "tools", None), getattr(self, "end", None)) if part]

    def do_dispose(self):
        for part in self.parts():
            part.unparent()
        self.lead = self.name = self.tools = self.end = None
        super().do_dispose()

    @staticmethod
    def _wide(part: Gtk.Widget) -> int:
        """Its own width, 0 if it's hidden or holds nothing to show."""
        if not part.get_visible():
            return 0
        if isinstance(part, Gtk.Box) and not any(child.get_visible() for child in _children(part)):
            return 0
        return part.measure(Gtk.Orientation.HORIZONTAL, -1)[1]

    def tools_shown(self) -> bool:
        return self.tools.get_child_visible()

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.VERTICAL:
            tallest = max([part.measure(orientation, -1)[1] for part in self.parts()] + [HEIGHT])
            return tallest, tallest, -1, -1
        lead, name, tools, end = (self._wide(part) for part in self.parts())
        least = START + lead + (GAP if lead else 0) + end + END
        natural = (START + lead + (NAME_GAP + name if lead and name else name) + (GAP + tools if tools else 0)
                   + GAP + end + END)
        return least, max(least, natural), -1, -1

    def do_size_allocate(self, width: int, height: int, _baseline: int):
        lead, name, tools, end = (self._wide(part) for part in self.parts())
        shown, tools_kept, at = fit(width, lead, name, tools, end)
        self.name.set_child_visible(bool(shown))
        self.tools.set_child_visible(tools_kept)
        self._place(self.lead, START, lead, height)
        if shown:
            self._place(self.name, START + lead + (NAME_GAP if lead else 0), shown, height)
        if tools_kept:
            self._place(self.tools, at, tools, height)
        self._place(self.end, width - END - end, end, height)

    @staticmethod
    def _place(part: Gtk.Widget, x: float, width: float, height: int):
        if not part.get_visible():
            return
        tall = min(height, part.measure(Gtk.Orientation.VERTICAL, max(0, int(width)))[1])
        part.allocate(max(0, int(width)), tall, -1,
                      Gsk.Transform().translate(Graphene.Point().init(round(x), (height - tall) // 2)))


def _children(box: Gtk.Widget):
    child = box.get_first_child()
    while child:
        yield child
        child = child.get_next_sibling()
