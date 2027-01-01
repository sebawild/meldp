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

"""Keep track of where the user has split changes

Positions are marks in the two texts, so that they move along with edits. When
text gets exchanged, it isn't clear from the edit itself on which side of the
new text a mark at the same place should be. Here we do know that, and we also
remember it for when this gets undone.
"""

import enum
import itertools
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from gi.repository import Gtk

from meld.matchers.myers import DiffChunk
from meld.meldbuffer import MeldBuffer
from meld.refine import (
    Cut,
    Piece,
    apply_cuts,
    find_text_cut,
    find_words,
    group_words,
)
from meld.undo import UndoSequence

#: The same position in two texts
MarkPair = Tuple[Gtk.TextMark, Gtk.TextMark]
#: The start and the end of something
Area = Tuple[MarkPair, MarkPair]
#: If a text can't change, the number of a character is enough
Position = Union[Gtk.TextMark, int]


class Anchor(enum.Enum):
    """What a position stands for"""

    Character = "character"
    #: The line that it's in
    Line = "line"
    #: The end of a line, before the line break
    LineEnd = "line-end"


def make_chunk(start_a: int, end_a: int, start_b: int, end_b: int) -> DiffChunk:
    tag = (
        "insert" if start_a == end_a else
        "delete" if start_b == end_b else "replace")
    return DiffChunk(tag, start_a, end_a, start_b, end_b)


def get_lines(chunk: DiffChunk) -> Piece:
    """Get the lines of a change from the comparison, from left to right"""
    return Piece(chunk.start_b, chunk.end_b, chunk.start_a, chunk.end_a)


def remove_last_newline(text: str) -> str:
    return text.removesuffix("\n").removesuffix("\r")


class ChangeSplitter:
    """Split changes between two files where the user wants it"""

    def __init__(
        self, buffers: Sequence[MeldBuffer], undosequence: UndoSequence,
        get_other_positions: Callable[
            [], Iterable[Tuple[Sequence[Position], Anchor]]],
    ):
        """
        :param get_other_positions: Gives others that have to be kept in the
            same way, each of them with one position for every text
        """
        self.buffers = buffers
        self._undosequence = undosequence
        self._get_other_positions = get_other_positions
        self._line_cuts: List[MarkPair] = []
        self._word_cuts: List[MarkPair] = []
        #: Start and end of the lines that are split into blocks of words
        self._word_areas: List[Area] = []
        #: Start and end of the blocks that are split into single words
        self._single_areas: List[Area] = []
        self._history: Dict[int, Tuple[Any, List[Tuple[Gtk.TextMark, int]]]] = {}

    def clear(self) -> None:
        for marks in self._get_own_marks():
            for mark in marks:
                if not mark.get_deleted():
                    mark.get_buffer().delete_mark(mark)
        self._line_cuts, self._word_cuts = [], []
        self._word_areas, self._single_areas = [], []
        self._history = {}

    @property
    def is_active(self) -> bool:
        return bool(self._line_cuts or self._word_areas)

    # Positions

    def _get_offset(self, mark: Position, is_line: bool = False) -> int:
        """
        :param is_line: Whether the mark stands for the line that it's in
        """
        if isinstance(mark, int):
            return mark
        it = mark.get_buffer().get_iter_at_mark(mark)
        if is_line:
            it.set_line_offset(0)
        return it.get_offset()

    def _get_offsets(self, marks: MarkPair) -> Cut:
        return self._get_offset(marks[0]), self._get_offset(marks[1])

    def _mark(self, a: int, b: int) -> MarkPair:
        buf_a, buf_b = self.buffers[:2]
        return (
            buf_a.create_mark(None, buf_a.get_iter_at_offset(a), False),
            buf_b.create_mark(None, buf_b.get_iter_at_offset(b), False))

    def _mark_area(self, piece: Piece) -> Area:
        return (
            self._mark(piece.start_a, piece.start_b),
            self._mark(piece.end_a, piece.end_b))

    def _get_area(self, area: Area) -> Piece:
        (start_a, start_b), (end_a, end_b) = map(self._get_offsets, area)
        return Piece(start_a, end_a, start_b, end_b)

    def get_offsets(self, lines: Piece, pair: int = 0) -> Piece:
        """Turn lines into characters

        :param pair: The first one of the two texts
        """
        return Piece(*(
            self.buffers[pair + i // 2].get_iter_at_line_or_eof(
                line).get_offset()
            for i, line in enumerate(lines)))

    def get_text(self, side: int, piece: Piece, pair: int = 0) -> str:
        buf = self.buffers[pair + side]
        start, end = piece.get_range(side)
        return buf.get_text(
            buf.get_iter_at_offset(start), buf.get_iter_at_offset(end), False)

    def _get_line_options(self, mark: Gtk.TextMark) -> List[int]:
        """Get the lines that a mark is in front of"""
        buf = mark.get_buffer()
        it = buf.get_iter_at_mark(mark)
        lines = [it.get_line()] if it.starts_line() else []
        if it.is_end():
            lines.append(buf.get_line_count())
        return lines

    # Splitting

    def split_chunks(self, chunks: Sequence[DiffChunk]) -> Sequence[DiffChunk]:
        """Split changes into groups of lines"""
        if not self._line_cuts:
            return chunks
        cuts = [
            [(a, b) for a in self._get_line_options(marks[0])
             for b in self._get_line_options(marks[1])]
            for marks in sorted(self._line_cuts, key=self._get_offsets)]
        result = []
        for chunk in chunks:
            rest = get_lines(chunk)
            for options in cuts:
                cut = next((
                    (a, b) for a, b in options
                    if rest.start_a <= a <= rest.end_a
                    and rest.start_b <= b <= rest.end_b), None)
                if cut:
                    *pieces, rest = apply_cuts(rest, [cut])
                    result += (make_chunk(*p[2:], *p[:2]) for p in pieces)
            is_whole = rest == get_lines(chunk)
            result.append(
                chunk if is_whole else make_chunk(*rest[2:], *rest[:2]))
        return result

    def cut_lines(self, a: int, b: int) -> None:
        offsets = self.get_offsets(Piece(a, a, b, b))
        self._line_cuts.append(self._mark(offsets.start_a, offsets.start_b))

    def has_words(self, chunk: DiffChunk) -> bool:
        """Whether a change is split into words"""
        return self._find_word_area(chunk) is not None

    def _find_word_area(self, chunk: DiffChunk) -> Optional[Area]:
        if not self._word_areas:
            return None
        piece = self.get_offsets(get_lines(chunk))
        if piece.is_one_sided and not any(
                remove_last_newline(self.get_text(pane, piece))
                for pane in range(2)):
            # This is just an empty line
            return None
        for area in self._word_areas:
            other = self._get_area(area)
            for pane in range(2):
                start, end = piece.get_range(pane)
                area_start, area_end = other.get_range(pane)
                if max(start, area_start) < min(end, area_end):
                    return area
        return None

    def get_words(self, chunk: DiffChunk) -> List[Piece]:
        """Get the smaller changes in a change, as ranges of characters

        That's a word, or a block of several ones that belong together.
        """
        cuts = [self._get_offsets(marks) for marks in self._word_cuts]
        return [
            part for piece in self._get_uncut_words(chunk)
            for part in (apply_cuts(piece, cuts) if cuts else [piece])]

    def _get_uncut_words(self, chunk: DiffChunk) -> List[Piece]:
        piece = self.get_offsets(get_lines(chunk))
        texts = [self.get_text(pane, piece) for pane in range(2)]
        if piece.is_one_sided:
            # The line itself stays one. See FileDiff.replace_words()
            lengths = [len(remove_last_newline(text)) for text in texts]
            pieces = [Piece(0, lengths[0], 0, lengths[1])]
        else:
            shift = -piece.start_a, -piece.start_b
            areas = [
                self._get_area(area).shift(*shift)
                for area in self._single_areas]
            pieces = []
            for is_single, words in itertools.groupby(
                    find_words(*texts),
                    lambda word: any(word.is_in(area) for area in areas)):
                pieces += words if is_single else (
                    group_words(*texts, tuple(words)))
        return [p.shift(piece.start_a, piece.start_b) for p in pieces]

    def _is_everything(self, chunk: DiffChunk, piece: Piece) -> bool:
        """Whether a part is the same as the lines, except for line breaks"""
        lines = self.get_offsets(get_lines(chunk))
        return all(
            piece.get_range(pane)[0] == lines.get_range(pane)[0]
            and piece.get_range(pane)[1] >= lines.get_range(pane)[0] + len(
                remove_last_newline(self.get_text(pane, lines)))
            for pane in range(2))

    def split_into_words(self, chunk: DiffChunk) -> bool:
        """Split a change into blocks of words

        If that's the same as the lines, this goes on with single words.
        """
        pieces = self.get_words(chunk)
        if not pieces or self._is_everything(chunk, pieces[0]) and not (
                self.split_words(chunk, pieces[0])):
            return False
        self._word_areas.append(
            self._mark_area(self.get_offsets(get_lines(chunk))))
        return True

    def split_words(self, chunk: DiffChunk, piece: Piece) -> bool:
        """Split a block into its words, or cut text that's only on one side

        :param piece: One of those from `get_words()`
        :returns: Whether that's possible. A single word remains one.
        """
        if not piece.is_one_sided:
            lines = self.get_offsets(get_lines(chunk))
            words = [
                word.shift(lines.start_a, lines.start_b) for word in find_words(
                    *(self.get_text(pane, lines) for pane in range(2)))]
            if sum(word.is_in(piece) for word in words) < 2:
                return False
            self._single_areas.append(self._mark_area(piece))
            return True
        pane = 0 if piece.start_a < piece.end_a else 1
        cut = find_text_cut(self.get_text(pane, piece))
        if cut is None:
            return False
        self._word_cuts.append(self._mark(
            piece.start_a + (cut if pane == 0 else 0),
            piece.start_b + (cut if pane == 1 else 0)))
        return True

    def join_words(self, chunk: DiffChunk, piece: Piece) -> Optional[Piece]:
        """Put a word together again with others, as they were before

        :param piece: One of those from `get_words()`
        :returns: What it's a part of now, unless there's nothing between that
            and the lines
        """
        if get_lines(chunk).is_one_sided:
            return None
        uncut = next(p for p in self._get_uncut_words(chunk) if piece.is_in(p))
        if uncut != piece:
            self._word_cuts = self._remove_cuts(self._word_cuts, uncut)
            return uncut
        areas = [
            area for area in self._single_areas
            if piece.is_in(self._get_area(area))]
        if not areas:
            return None
        for area in areas:
            self._single_areas.remove(area)
        block = next(
            p for p in self._get_uncut_words(chunk) if piece.is_in(p))
        return None if self._is_everything(chunk, block) else block

    def join(self, chunk: DiffChunk, whole: DiffChunk) -> bool:
        """Put a change together again: first its words, and then its lines

        :param whole: The change as it was before it was split
        """
        area = self._find_word_area(chunk)
        if area:
            while area:
                self._word_areas.remove(area)
                area = self._find_word_area(chunk)
            offsets = self.get_offsets(get_lines(chunk))
            self._word_cuts = self._remove_cuts(self._word_cuts, offsets)
            self._single_areas = self._remove_areas(
                self._single_areas, offsets)
            return True
        count = len(self._line_cuts)
        offsets = self.get_offsets(get_lines(whole))
        self._line_cuts = self._remove_cuts(self._line_cuts, offsets)
        self._word_cuts = self._remove_cuts(self._word_cuts, offsets)
        self._word_areas = self._remove_areas(self._word_areas, offsets)
        self._single_areas = self._remove_areas(self._single_areas, offsets)
        return len(self._line_cuts) < count

    def _remove_areas(self, areas: List[Area], piece: Piece) -> List[Area]:
        return [
            area for area in areas if not self._get_area(area).is_in(piece)]

    def _remove_cuts(
        self, cuts: List[MarkPair], piece: Piece,
    ) -> List[MarkPair]:
        kept = []
        for marks in cuts:
            a, b = self._get_offsets(marks)
            if not (piece.start_a <= a <= piece.end_a
                    and piece.start_b <= b <= piece.end_b):
                kept.append(marks)
        return kept

    # Keeping positions

    def _get_own_marks(self) -> List[MarkPair]:
        return [
            *self._line_cuts, *self._word_cuts,
            *(marks for area in (*self._word_areas, *self._single_areas)
              for marks in area)]

    def before_exchange(
        self, src: int, dst: int, src_range: Cut, dst_range: Cut,
    ) -> Callable[[int, int], None]:
        """Take note of all positions before text gets exchanged

        :param src_range: Where the text comes from, in characters
        :param dst_range: What it replaces
        :returns: Something to call after that, with the start and the end of
            the new text. That's without any line breaks that were added to put
            it there.
        """
        buf = self.buffers[dst]
        count = buf.get_char_count()
        positions = []
        for marks, anchor in (
                *((marks, Anchor.Character) for marks in self._get_own_marks()),
                *self._get_other_positions()):
            if max(src, dst) >= len(marks) or isinstance(marks[dst], int):
                continue
            source, target = (
                self._get_offset(marks[pane], anchor is Anchor.Line)
                for pane in (src, dst))
            base, offset = "", 0
            if source <= src_range[0] and target <= dst_range[0]:
                if target == dst_range[0] and not (
                        anchor is Anchor.LineEnd and source < src_range[0]):
                    base = "start"
                else:
                    offset = target
            elif source >= src_range[1] and target >= dst_range[1]:
                if target == dst_range[1] and not self._has_newline(
                        self.buffers[src], src_range[1], source):
                    base = "end"
                else:
                    base, offset = "shifted", target
            elif src_range[0] <= source <= src_range[1] and (
                    dst_range[0] <= target <= dst_range[1]):
                # It's the same text now, so this is easy to find again
                base, offset = "start", source - src_range[0]
            else:
                continue
            positions.append((marks[dst], base, offset))

        def after_exchange(start: int, end: int) -> None:
            bases = {
                "": 0, "start": start, "end": end,
                "shifted": buf.get_char_count() - count}
            for mark, base, offset in positions:
                buf.move_mark(
                    mark, buf.get_iter_at_offset(bases[base] + offset))
        return after_exchange

    @staticmethod
    def _has_newline(buf: MeldBuffer, start: int, end: int) -> bool:
        lines = [buf.get_iter_at_offset(x).get_line() for x in (start, end)]
        return lines[0] != lines[1]

    def _get_last_action(self) -> Any:
        index = self._undosequence.next_redo
        return self._undosequence.actions[index - 1] if index else None

    def remember(self, context: Any = None) -> None:
        """Remember all positions for this state of the texts

        :param context: Something else to remember for this state
        """
        all_marks = [
            *self._get_own_marks(),
            *(marks for marks, _anchor in self._get_other_positions())]
        self._history[self._undosequence.next_redo] = (
            self._get_last_action(), [
                (mark, self._get_offset(mark))
                for marks in all_marks for mark in marks
                if not isinstance(mark, int)], context)

    def restore(self) -> Any:
        """Go back to the positions that we had for this state of the texts

        :returns: What else has been remembered
        """
        action, positions, context = self._history.get(
            self._undosequence.next_redo, (None, [], None))
        if action is not self._get_last_action():
            # Something else has happened in the meantime
            return None
        for mark, offset in positions:
            if not mark.get_deleted():
                buf = mark.get_buffer()
                buf.move_mark(mark, buf.get_iter_at_offset(offset))
        return context
