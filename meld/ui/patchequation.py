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

"""A picture of what a patch does, such as “left + patch = right”

A patch has a direction, and words such as “reverse” don't say which one. In an
equation, there's no doubt: both files stay where they are in the comparison,
and the patch is on the side of the file that you need it for.
"""

from typing import Callable, List, Optional, Sequence, Tuple, Union

import cairo
from gi.repository import Gdk, Gtk, Pango

from meld.conf import _

WIDTH, HEIGHT = 46, 56

#: A sign, or a picture with its title
Part = Union[str, Tuple[Callable[[cairo.Context], None], str]]

#: Colours for lines that are only in one of the files. They work on dark and
#: light backgrounds, and aren't red or green, because the same line can be an
#: addition or a removal.
FIRST, SECOND = (0.93, 0.53, 0.11), (0.24, 0.55, 0.93)


class Pictogram(Gtk.DrawingArea):
    """A file, a folder or a patch, with coloured lines for what differs"""

    def __init__(
        self, draw: Callable[[cairo.Context], None], scale: float = 1,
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
        context.set_line_join(cairo.LineJoin.ROUND)
        context.set_line_cap(cairo.LineCap.ROUND)
        self._draw_shape(context)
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
    colour: Optional[Tuple[float, float, float]] = None,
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
    is_folder: bool, colour: Tuple[float, float, float],
) -> Callable[[cairo.Context], None]:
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
    removed: Tuple[float, float, float], added: Tuple[float, float, float],
) -> Callable[[cairo.Context], None]:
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


class PatchEquation(Gtk.RadioButton):
    """A button that shows, and stands for, one of the two directions"""

    __gtype_name__ = "PatchEquation"

    def __init__(
        self, group: Optional[Gtk.RadioButton], titles: Tuple[str, str],
        *, are_folders: bool, is_forward: bool, caption: str,
        is_compact: bool = False,
    ):
        """
        :param titles: What's on the left, and what's on the right
        :param is_forward: Whether the patch turns left into right
        :param is_compact: Put everything into a single line
        """
        super().__init__(visible=True, draw_indicator=False, group=group)
        self.get_style_context().add_class('patch-equation')

        versions: List[Tuple[Callable[[cairo.Context], None], str]] = [
            (draw_version(are_folders, colour), title)
            for colour, title in zip((FIRST, SECOND), titles)]
        lines = (FIRST, SECOND) if is_forward else (SECOND, FIRST)
        patch = (draw_patch(*lines), _("patch"))
        if is_forward:
            parts = [versions[0], "+", patch, "=", versions[1]]
        else:
            parts = [versions[0], "=", versions[1], "+", patch]

        if is_compact:
            self.get_style_context().add_class('compact')
            self.add(self._make_line(parts))
            self.set_tooltip_text(caption)
            self._describe(parts, caption)
            return

        grid = Gtk.Grid(
            visible=True, column_spacing=12, row_spacing=6,
            halign=Gtk.Align.CENTER)
        for column, part in enumerate(parts):
            if isinstance(part, str):
                sign = Gtk.Label(visible=True, label=part)
                attributes = Pango.AttrList()
                attributes.insert(Pango.attr_scale_new(2.2))
                sign.set_attributes(attributes)
                grid.attach(sign, column, 0, 1, 1)
                continue
            draw, title = part
            grid.attach(Pictogram(draw), column, 0, 1, 1)
            grid.attach(Gtk.Label(
                visible=True, label=title, max_width_chars=17,
                ellipsize=Pango.EllipsizeMode.MIDDLE, tooltip_text=title,
            ), column, 1, 1, 1)
        text = Gtk.Label(
            visible=True, label=caption, wrap=True, max_width_chars=40,
            justify=Gtk.Justification.CENTER, margin_top=4)
        text.get_style_context().add_class('dim-label')
        grid.attach(text, 0, 2, len(parts), 1)
        self.add(grid)
        self._describe(parts, caption)

    @staticmethod
    def _make_line(parts: Sequence[Part]) -> Gtk.Box:
        line = Gtk.Box(visible=True, spacing=8, halign=Gtk.Align.CENTER)
        for part in parts:
            if isinstance(part, str):
                line.add(Gtk.Label(visible=True, label=part))
                continue
            draw, title = part
            pair = Gtk.Box(visible=True, spacing=5)
            pair.add(Pictogram(draw, scale=0.4))
            pair.add(Gtk.Label(
                visible=True, label=title, max_width_chars=24,
                ellipsize=Pango.EllipsizeMode.MIDDLE))
            line.add(pair)
        return line

    def _describe(self, parts: Sequence[Part], caption: str) -> None:
        """Tell screen readers what this is"""
        accessible = self.get_accessible()
        if accessible:
            accessible.set_name(" ".join(
                part if isinstance(part, str) else part[1] for part in parts))
            accessible.set_description(caption)
