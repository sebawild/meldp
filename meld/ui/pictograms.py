# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 2 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Small drawings of files, and of what else a pane can show

They take the colour of the text around them, and so they work with any theme.
"""

import enum
import math
from typing import Callable, Dict, Optional, Tuple

import cairo
from gi.repository import Gdk, Gtk

from meld.conf import _

Colour = Tuple[float, float, float]
Draw = Callable[[cairo.Context], None]

WIDTH, HEIGHT = 46, 56

#: Colours for lines that are only in one of the files. They work on dark and
#: light backgrounds, and aren't red or green, because the same line can be an
#: addition or a removal.
FIRST, SECOND = (0.93, 0.53, 0.11), (0.24, 0.55, 0.93)
STAGED = (0.15, 0.64, 0.41)


class Pictogram(Gtk.DrawingArea):
    """A file, a folder or a patch, with coloured lines for what differs"""

    def __init__(
        self, draw: Draw, scale: float = 1,
    ):
        super().__init__(
            visible=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.set_size_request(round(WIDTH * scale), round(HEIGHT * scale))
        self._scale = scale
        self._draw_shape = draw
        self.connect('draw', self._on_draw)

    def _on_draw(self, widget: Gtk.Widget, context: cairo.Context) -> bool:
        colour = self.get_style_context().get_color(self.get_state_flags())
        Gdk.cairo_set_source_rgba(context, colour)
        context.scale(self._scale, self._scale)
        context.set_line_width(2 if self._scale == 1 else 3)
        # Otherwise, clearing something would also remove the background
        context.push_group()
        context.set_line_join(cairo.LineJoin.ROUND)
        context.set_line_cap(cairo.LineCap.ROUND)
        self._draw_shape(context)
        context.pop_group_to_source()
        context.paint()
        return False


def _draw_page(context: cairo.Context) -> None:
    fold = 13
    context.move_to(4, 2)
    context.line_to(WIDTH - 4 - fold, 2)
    context.line_to(WIDTH - 4, 2 + fold)
    context.line_to(WIDTH - 4, HEIGHT - 2)
    context.line_to(4, HEIGHT - 2)
    context.close_path()
    context.stroke()
    context.move_to(WIDTH - 4 - fold, 2)
    context.line_to(WIDTH - 4 - fold, 2 + fold)
    context.line_to(WIDTH - 4, 2 + fold)
    context.stroke()


def _draw_folder(context: cairo.Context) -> None:
    context.move_to(2, 50)
    context.line_to(2, 10)
    context.line_to(16, 10)
    context.line_to(21, 16)
    context.line_to(WIDTH - 2, 16)
    context.line_to(WIDTH - 2, 50)
    context.close_path()
    context.stroke()


def _draw_line(
    context: cairo.Context, y: float,
    colour: Optional[Colour] = None,
    start: float = 11, end: float = WIDTH - 11,
) -> None:
    context.save()
    context.set_line_width(4)
    if colour:
        context.set_source_rgb(*colour)
    else:
        context.push_group()
    context.move_to(start, y)
    context.line_to(end, y)
    context.stroke()
    if not colour:
        context.pop_group_to_source()
        context.paint_with_alpha(0.35)
    context.restore()


def draw_version(
    is_folder: bool, colour: Colour,
) -> Draw:
    def draw(context: cairo.Context) -> None:
        if is_folder:
            _draw_folder(context)
            lines = (24.5, 33, 41.5)
        else:
            _draw_page(context)
            lines = (24, 33, 42)
        for y, line in zip(lines, (None, colour, None)):
            _draw_line(context, y, line)
    return draw


def draw_patch(
    removed: Colour, added: Colour,
) -> Draw:
    def draw(context: cairo.Context) -> None:
        _draw_page(context)
        for y, colour, is_added in ((25, removed, False), (39, added, True)):
            _draw_line(context, y, colour, start=22, end=WIDTH - 11)
            context.move_to(10, y)
            context.line_to(16, y)
            if is_added:
                context.move_to(13, y - 3)
                context.line_to(13, y + 3)
            context.stroke()
    return draw


def _draw_badge(context: cairo.Context, colour: Colour, sign: str) -> None:
    """Put a sign on the lower right corner of a page"""
    x, y, radius = WIDTH - 12, HEIGHT - 12, 12
    context.save()
    context.set_operator(cairo.Operator.CLEAR)
    context.arc(x, y, radius + 3, 0, 2 * math.pi)
    context.fill()
    context.restore()
    context.save()
    context.set_source_rgb(*colour)
    context.arc(x, y, radius, 0, 2 * math.pi)
    context.fill()
    context.set_source_rgb(1, 1, 1)
    context.set_line_width(4)
    for points in {
        "check": [[(-6, 0), (-2, 5), (6, -5)]],
        "plus": [[(-6, 0), (6, 0)], [(0, -6), (0, 6)]],
        "minus": [[(-6, 0), (6, 0)]],
        "dots": [[(-6, 0), (-6, 0)], [(0, 0), (0, 0)], [(6, 0), (6, 0)]],
    }[sign]:
        context.move_to(x + points[0][0], y + points[0][1])
        for dx, dy in points[1:]:
            context.line_to(x + dx, y + dy)
        context.stroke()
    context.restore()


def _draw_text(context: cairo.Context) -> None:
    for y in (24, 33, 42):
        _draw_line(context, y)


def _draw_file(context: cairo.Context) -> None:
    _draw_page(context)
    _draw_text(context)


def _draw_with_badge(colour: Colour, sign: str) -> Draw:
    def draw(context: cairo.Context) -> None:
        _draw_file(context)
        _draw_badge(context, colour, sign)
    return draw


def _draw_loose_text(context: cairo.Context) -> None:
    """Something that isn't a file, or not yet"""
    context.save()
    context.set_dash([5, 6])
    context.rectangle(4, 4, WIDTH - 8, HEIGHT - 8)
    context.stroke()
    context.restore()
    for y in (19, 28, 37):
        _draw_line(context, y)


def _draw_dot(context: cairo.Context, x: float, y: float, size: float) -> None:
    context.new_sub_path()
    context.arc(x, y, size, 0, 2 * math.pi)
    context.stroke()


def _draw_commit(context: cairo.Context) -> None:
    """A point in the history, as on many web pages for Git"""
    context.save()
    context.set_line_width(5)
    _draw_dot(context, WIDTH / 2, HEIGHT / 2, 10)
    for start, end in ((0, 13), (WIDTH - 13, WIDTH)):
        context.move_to(start, HEIGHT / 2)
        context.line_to(end, HEIGHT / 2)
        context.stroke()
    context.restore()


def _draw_branch(context: cairo.Context) -> None:
    context.save()
    context.set_line_width(4.5)
    for x, y in ((11, 10), (11, 46), (35, 16)):
        _draw_dot(context, x, y, 6)
    context.move_to(11, 16)
    context.line_to(11, 40)
    context.move_to(35, 22)
    context.curve_to(35, 34, 11, 26, 11, 38)
    context.stroke()
    context.restore()


def _draw_merge(context: cairo.Context) -> None:
    context.save()
    context.set_line_width(4.5)
    for x, y in ((10, 10), (36, 10), (23, 46)):
        _draw_dot(context, x, y, 6)
    for x in (10, 36):
        context.move_to(x, 16)
        context.curve_to(x, 30, 23, 24, 23, 40)
    context.stroke()
    context.restore()


class Origin(enum.Enum):
    """What the text in a pane is"""

    File = "file"
    #: The version in the last commit, or from somewhere else in the history
    Commit = "commit"
    #: What the next commit gets
    Staged = "staged"
    Patched = "patched"
    Unpatched = "unpatched"
    #: What a patch is based on
    Expected = "expected"
    #: One of the versions of a merge
    Side = "side"
    Result = "result"
    #: It's not in any file
    Text = "text"

    @property
    def draw(self) -> Draw:
        drawings: Dict[Origin, Draw] = {
            Origin.File: _draw_file,
            Origin.Commit: _draw_commit,
            Origin.Staged: _draw_with_badge(STAGED, "check"),
            Origin.Patched: _draw_with_badge(SECOND, "plus"),
            Origin.Unpatched: _draw_with_badge(FIRST, "minus"),
            Origin.Expected: _draw_with_badge((0.5, 0.5, 0.5), "dots"),
            Origin.Side: _draw_branch,
            Origin.Result: _draw_merge,
            Origin.Text: _draw_loose_text,
        }
        return drawings[self]

    @property
    def description(self) -> str:
        return {
            Origin.File: _("This is a file."),
            Origin.Commit: _(
                "This is a version from the repository. It can’t change."),
            Origin.Staged: _(
                "This is the staging area: what the next commit gets. Saving "
                "it doesn’t change your file."),
            Origin.Patched: _("This is what the patch makes of your file."),
            Origin.Unpatched: _("This is your file from before the patch."),
            Origin.Expected: _("This is what the patch expects to find."),
            Origin.Side: _("This is one of the two versions to merge."),
            Origin.Result: _("This is the result of the merge."),
            Origin.Text: _("This text isn’t in any file."),
        }[self]


class OriginIcon(Pictogram):
    """Shows what the text in a pane is"""

    def __init__(self, origin: Origin, scale: float = 0.34) -> None:
        super().__init__(origin.draw, scale)
        accessible = self.get_accessible()
        if accessible:
            accessible.set_name(origin.description)
