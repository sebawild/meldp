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

"""What gets lost if a file is turned into text, so that it can be put back

GtkSourceView loads files as text with uniform line endings. If it writes the
text back, then all lines get the same kind of line ending, and there's always
a newline at the end. That changes lines that the user hasn't touched, or even
seen a difference in.

With the help of this module, a line that hasn't changed on the screen doesn't
change in the file either.
"""

import collections
import re
from typing import List

from gi.repository import GLib

from meld.matchers.myers import MyersSequenceMatcher

LINE_ENDING = re.compile("\r\n|\r|\n")


def convert(data: bytes, to_charset: str, from_charset: str) -> bytes:
    """Convert between character sets, or raise a GLib.Error"""
    result, bytes_read = GLib.convert(data, to_charset, from_charset)
    if bytes_read != len(data):
        raise GLib.Error.new_literal(
            GLib.convert_error_quark(), "Incomplete character at the end",
            GLib.ConvertError.PARTIAL_INPUT)
    return result


class TextFormat:
    """How to turn the text on the screen into the contents of a file"""

    def __init__(
        self, content: bytes = b"", charset: str = "UTF-8",
        newline: str = "\n",
    ):
        """Look at the contents of a file, or describe a new file

        :param newline: What to use if the contents have no line endings
        :raises GLib.Error: if the file isn't encoded like this
        """
        self.charset = charset
        self.content = content
        decoded = convert(content, "UTF-8", charset).decode()
        self._lines: List[str] = LINE_ENDING.split(decoded)
        self._endings: List[str] = LINE_ENDING.findall(decoded)
        if self._endings and not self._lines[-1]:
            # The last line ends here, rather than there being another one
            self._lines.pop()

        #: The text on the screen, unless the user has changed it. All line
        #: endings are the same here.
        self.text = "\n".join(self._lines)
        #: All kinds of line endings, starting with the most common one
        self.newlines: List[str] = [
            ending for ending, _
            in collections.Counter(self._endings).most_common()]
        #: What new lines end with
        self.usual_newline = (self.newlines or [newline])[0]
        #: Whether the last line has a line ending like all the others
        self.has_final_newline = (
            len(self._endings) == len(self._lines) or not decoded)

    def has_text(self, text: str) -> bool:
        """Whether this is the text, apart from the kinds of line endings"""
        return LINE_ENDING.sub("\n", text) == self.text

    def with_text(self, text: str) -> "TextFormat":
        """Change the text, and otherwise as little of the file as possible

        :raises GLib.Error: if the text has characters that can't be encoded
        """
        text = LINE_ENDING.sub("\n", text)
        if text == self.text:
            return self
        if not text:
            return TextFormat(b"", self.charset, self.usual_newline)
        lines = text.split("\n")
        has_final_newline = self.has_final_newline
        if not lines[-1] and not (has_final_newline and self.content):
            # There was no newline at the end so far, and that's how to add
            # one. In a new file, there's one anyway.
            lines.pop()
            has_final_newline = True
        endings = self._choose_endings(lines)
        if not has_final_newline:
            endings[-1] = ""
        decoded = "".join(part for pair in zip(lines, endings) for part in pair)
        content = convert(decoded.encode(), self.charset, "UTF-8")
        result = TextFormat(content, self.charset, self.usual_newline)
        if result._lines != lines:
            # This never happens, but it's too important not to check it
            raise GLib.Error.new_literal(
                GLib.convert_error_quark(), "The result differs from the text",
                GLib.ConvertError.FAILED)
        return result

    def _choose_endings(self, lines: List[str]) -> List[str]:
        if len(self.newlines) < 2:
            return [self.usual_newline] * len(lines)
        # There are different line endings in this file. All lines that are
        # still there keep theirs, and new ones do it like the line above.
        endings = [""] * len(lines)
        matcher = MyersSequenceMatcher(None, self._lines, lines)
        for old, new, size in matcher.get_matching_blocks():
            kept = self._endings[old:old + size]
            endings[new:new + len(kept)] = kept
        above = self.usual_newline
        for i, ending in enumerate(endings):
            if above == "\r" and ending == "\n" and not lines[i] and i:
                # Together, these two would count as a single line ending
                ending = above
            above = endings[i] = ending or above
        return endings
