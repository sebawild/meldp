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

from typing import List, Optional, Sequence, Tuple, Union

from gi.repository import Gtk, Pango

from meld.conf import _
from meld.ui.pictograms import (
    FIRST,
    SECOND,
    Draw,
    Pictogram,
    draw_patch,
    draw_version,
)

#: A sign, or a picture with its title
Part = Union[str, Tuple[Draw, str]]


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

        versions: List[Tuple[Draw, str]] = [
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
