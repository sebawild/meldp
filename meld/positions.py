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

"""Find positions again after a file has been reloaded

Someone else may have added or removed lines, so that the line numbers don't
say much. What counts is which lines of the old text are still there.
"""

import os
from dataclasses import dataclass
from typing import List, Sequence, Tuple

from gi.repository import Gtk

from meld.matchers.myers import MyersSequenceMatcher
from meld.refine import map_line

#: A line, and a character in it
Position = Tuple[int, int]


class PositionMap:
    """Leads from positions in one version of a text to another version"""

    def __init__(self, old: Sequence[str], new: Sequence[str]) -> None:
        self._old = list(old)
        self._new = list(new)
        self._blocks = (
            [(0, 0, len(self._old))] if self._old == self._new else
            MyersSequenceMatcher(None, self._old, self._new)
            .get_matching_blocks())

    def find_line(self, line: int) -> int:
        """Find a line. Two lines never change their order."""
        old_start = new_start = 0
        for old_end, new_end, size in self._blocks:
            if old_end <= line < old_end + size:
                return new_end + line - old_end
            if line < old_end:
                # It's among lines that have changed
                found = new_start + map_line(
                    self._old[old_start:old_end], self._new[new_start:new_end],
                    line - old_start)
                break
            old_start, new_start = old_end + size, new_end + size
        else:
            found = len(self._new)
        return max(0, min(found, len(self._new) - 1))

    def find(self, position: Position) -> Position:
        """Find a character, even if its line is somewhere else now"""
        line, column = position
        new_line = self.find_line(line)
        if not (line < len(self._old) and new_line < len(self._new)):
            return new_line, 0
        text = self._old[line]
        if text.strip() and text != self._new[new_line] and (
                self._old.count(text) == self._new.count(text) == 1):
            new_line = self._new.index(text)
        old, new = self._old[line], self._new[new_line]
        if old == new or column <= len(os.path.commonprefix([old, new])):
            return new_line, column
        rest = old[column:]
        if rest and new.endswith(rest):
            return new_line, len(new) - len(rest)
        return new_line, min(column, len(new))


@dataclass
class ViewState:
    """What the user is looking at, before a file gets reloaded"""

    #: The pane with the cursor
    pane: int
    #: The texts of all panes
    lines: List[List[str]]
    #: The cursor in each pane, and the other end of the selection
    cursors: List[Tuple[Position, Position]]
    #: Other positions, with the pane and the line of each of them
    marks: List[Tuple[Gtk.TextMark, int, int]]
    #: Some line on the screen in the pane with the cursor
    line: int
    #: Its distance from the top, in pixels
    top: int
    #: How far the text is scrolled to the right
    left: float
