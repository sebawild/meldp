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

"""Find out where the hunks of a patch belong in a file

This works on lists of lines and has no side effects. It has two passes:

1. Hunks whose lines are all there, context included, get placed first. This
   looks at all hunks together, and prefers places that keep them in order
   and at a steady distance from where the patch expects them. A hunk whose
   *new* lines are all there has already been applied.
2. What's left gets compared line by line with the text in between, looking
   for similar rather than equal lines. In prose, where a paragraph is often
   a single long line, that finds the right paragraph even if it has been
   edited. Such hunks are for the user to decide on, unless only the
   context differs.

`rebuild()` then creates the changed text from this.
"""

import collections
import difflib
import enum
import re
from dataclasses import dataclass, field
from typing import (
    Any,
    Counter,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)

from meld.patch.parser import Hunk

#: Where the lines of a block are in the file; None for lines without match
Alignment = List[Optional[int]]

#: Most places that are considered for a single hunk
MAX_CANDIDATES = 40
#: How much of a block has to be found for its place to be plausible
MIN_SCORE = 0.4
#: How much the lines that match have to say for a place to be certain, unless
#: it's the expected one. Two long lines that aren't anywhere else say enough.
MIN_EVIDENCE = 1.5
#: Lines that share fewer words than this don't correspond to each other
MIN_SIMILARITY = 0.4
#: Beyond this many comparisons, only look for equal lines
MAX_CELLS = 150_000


class Fit(enum.Enum):
    """How a hunk fits a file, from best to worst"""

    #: Already there, so there's nothing left to do
    APPLIED = "applied"
    #: Everything matches, at the expected line
    EXACT = "exact"
    #: Everything matches, but at another line
    MOVED = "moved"
    #: The lines to be changed match, but some of the context doesn't
    FUZZY = "fuzzy"
    #: There is a likely place, but it takes a human to decide
    REVIEW = "review"
    #: There is nothing similar in the file, so any place is a mere guess
    LOST = "lost"

    @property
    def is_certain(self) -> bool:
        return self not in (Fit.REVIEW, Fit.LOST)


@dataclass
class Piece:
    """A hunk, or the part of a hunk around a single change, with its place"""

    hunk: Hunk
    fit: Fit
    #: Where it starts in the file, counted from 0
    start: int = 0
    #: For each of the hunk's old lines the corresponding line of the file
    aligned: Alignment = field(default_factory=list)

    def find_change(self) -> int:
        """The line at which the first change goes, counted from 0"""
        leading = count_leading_context(self.hunk)
        before = [i for i in self.aligned[:leading] if i is not None]
        after = [i for i in self.aligned[leading:] if i is not None]
        removes_first = (
            [op for op, _ in self.hunk.lines[leading:leading + 1]] == ["-"])
        if removes_first and self.aligned[leading] is not None:
            return self.aligned[leading]
        if before:
            return before[-1] + 1
        return after[0] if after else self.start


@dataclass
class PlacedHunk:
    """What was found out about one hunk of a patch"""

    number: int
    hunk: Hunk
    fit: Fit
    #: The lines that it's about, counted from 0; None if there are none
    start: Optional[int] = None
    end: int = 0
    #: How far lines after this hunk are from where the patch expects them
    drift: int = 0
    reason: str = ""
    pieces: List[Piece] = field(default_factory=list)

    @property
    def shift(self) -> int:
        """How far the hunk is from where the patch expects it"""
        return 0 if self.start is None else self.start - self.hunk.old_index

    @property
    def line(self) -> int:
        """Line number to show to the user

        That's where the first change is, or the first doubtful one.
        """
        doubtful = [p for p in self.pieces if not p.fit.is_certain]
        return (doubtful or self.pieces)[0].find_change() + 1

    def count_changes(self) -> Tuple[int, int]:
        """Count the changes that are there already, and all of them"""
        total = len(split_hunk(self.hunk))
        if self.fit is Fit.APPLIED:
            return total, total
        return sum(1 for p in self.pieces if p.fit is Fit.APPLIED), total


def count_leading_context(hunk: Hunk) -> int:
    return next(
        (i for i, (op, _) in enumerate(hunk.lines) if op != " "),
        len(hunk.lines))


def count_trailing_context(hunk: Hunk) -> int:
    return next(
        (i for i, (op, _) in enumerate(reversed(hunk.lines)) if op != " "),
        len(hunk.lines))


def split_lines(data: bytes) -> List[bytes]:
    """Split into lines that keep their newline"""
    lines = data.split(b"\n")
    last = lines.pop()
    return [line + b"\n" for line in lines] + ([last] if last else [])


class LineIndex:
    """The lines of a file, and where to find them"""

    def __init__(self, lines: Sequence[bytes]):
        self.lines = list(lines)
        self.positions: Dict[bytes, List[int]] = collections.defaultdict(list)
        for i, line in enumerate(self.lines):
            self.positions[line].append(i)
        self._words: Dict[bytes, Counter[str]] = {}

    def find_block(self, block: Sequence[bytes]) -> List[int]:
        """Find all places at which exactly these lines appear"""
        if not block:
            return []
        rarest = min(
            range(len(block)), key=lambda j: len(self.positions.get(block[j], ())))
        block = list(block)
        starts = (i - rarest for i in self.positions.get(block[rarest], ()))
        return [
            start for start in starts
            if start >= 0 and self.lines[start:start + len(block)] == block
        ]

    def words(self, line: bytes) -> Counter[str]:
        words = self._words.get(line)
        if words is None:
            text = line.decode("latin-1")
            words = collections.Counter(re.findall(r"\w+|[^\w\s]", text))
            self._words[line] = words
        return words

    def similarity(self, a: bytes, b: bytes) -> float:
        """How similar two lines are, from 0 (not at all) to 1 (equal)"""
        if a == b:
            return 1.0
        if a.split() == b.split():
            return 0.95
        words_a, words_b = self.words(a), self.words(b)
        total = sum(words_a.values()) + sum(words_b.values())
        if not words_a or not words_b:
            return 0.0
        ratio = 2 * sum((words_a & words_b).values()) / total
        return 0.9 * ratio if ratio >= MIN_SIMILARITY else 0.0


def weight(line: bytes) -> float:
    """How much it means if this line is found: little for blank lines"""
    length = len(line.strip())
    return 0.3 + 0.7 * min(1.0, length / 30) if length else 0.1


def get_evidence(index: LineIndex, found: Sequence[bytes]) -> float:
    """How much it says about a place that these lines of the file are there

    A long line that isn't anywhere else counts as 1. Lines that a file has at
    many places, such as </td> or \\end{proof}, say next to nothing.
    """
    return sum(weight(line) / len(index.positions[line]) for line in found)


def place_hunks(
    lines: Sequence[bytes], hunks: Sequence[Hunk], *,
    is_original: bool = False,
) -> List[PlacedHunk]:
    """Find the place of each hunk in the given lines

    :param is_original: Whether it's certain that this is the very version of
        the file that the patch was made for
    """
    index = LineIndex(lines)
    if is_original:
        placed = _place_as_stated(index, hunks)
        if placed:
            return placed
    placed = _place_complete_hunks(index, hunks)
    _check_doubtful_places(index, placed, is_original)
    for i, hunk in enumerate(placed):
        if hunk.start is None:
            # Its place has to be between those of the neighbouring hunks
            before = next(
                (p for p in reversed(placed[:i]) if p.start is not None), None)
            after = next(
                (p for p in placed[i + 1:] if p.start is not None), None)
            _place_incomplete_hunk(
                index, hunk, is_original,
                low=before.end if before else 0,
                high=after.start if after else len(index.lines),
                drift=before.drift if before else 0)
    _guess_places(placed, len(index.lines))
    if not is_original:
        _check_for_duplicates(index, placed)
    return placed


def _place_as_stated(
    index: LineIndex, hunks: Sequence[Hunk],
) -> List[PlacedHunk]:
    """Place hunks at exactly the lines they say, or return nothing"""
    placed = []
    for number, hunk in enumerate(hunks, start=1):
        start, end = hunk.old_index, hunk.old_index + len(hunk.old)
        if index.lines[start:end] != hunk.old or start > len(index.lines):
            return []
        placed.append(PlacedHunk(
            number, hunk, Fit.EXACT, start, end,
            pieces=[Piece(hunk, Fit.EXACT, start, list(range(start, end)))]))
    return placed


# First pass: hunks of which every line is there


@dataclass
class _Candidate:
    """A possible place for a hunk"""

    start: int
    end: int
    #: Distance from where the patch expects this hunk, and what's after it
    shift: int
    drift: int
    fit: Fit


def _find_candidates(index: LineIndex, hunk: Hunk) -> List[_Candidate]:
    grown = hunk.new_len - hunk.old_len
    candidates = [
        _Candidate(start, start + len(hunk.old), start - hunk.old_index,
                   start - hunk.old_index, Fit.MOVED)
        for start in index.find_block(hunk.old)
    ]
    if _is_evidence(hunk.new) or hunk.new == index.lines:
        candidates += [
            _Candidate(start, start + len(hunk.new), start - hunk.old_index,
                       start - hunk.old_index + grown, Fit.APPLIED)
            for start in index.find_block(hunk.new)
        ]
    candidates.sort(key=lambda c: abs(c.shift))
    return candidates[:MAX_CANDIDATES]


def _is_evidence(block: Sequence[bytes]) -> bool:
    """Whether it means something that these lines are found

    A few blank lines or braces are easy to find in any file.
    """
    return sum(1 for line in block if line.strip()) >= 2


def _place_complete_hunks(
    index: LineIndex, hunks: Sequence[Hunk],
) -> List[PlacedHunk]:
    """Choose a place for each hunk of which all lines are there

    This picks places such that as many hunks as possible get one, in order,
    and such that the distance to the expected line changes as little as
    possible from one hunk to the next.
    """
    all_candidates = [_find_candidates(index, hunk) for hunk in hunks]

    # Each path is a choice of places for the hunks so far: how good it is,
    # the end and the drift of the last place, and the choice as linked list
    paths: List[Tuple[Tuple[int, int], int, int, Any]] = [((0, 0), 0, 0, None)]
    for number, candidates in enumerate(all_candidates):
        extended = list(paths)
        for candidate in candidates:
            options = [
                (missed - 1, cost + abs(candidate.shift - drift), i)
                for i, ((missed, cost), end, drift, _) in enumerate(paths)
                if end <= candidate.start
            ]
            if options:
                missed, cost, i = min(options)
                extended.append((
                    (missed, cost), candidate.end, candidate.drift,
                    (number, candidate, paths[i][3])))
        extended.sort(key=lambda path: path[0])
        paths = extended[:4 * MAX_CANDIDATES]

    chosen: Dict[int, _Candidate] = {}
    link = paths[0][3]
    while link:
        number, candidate, link = link
        chosen[number] = candidate

    placed = []
    for number, hunk in enumerate(hunks):
        result = PlacedHunk(number + 1, hunk, Fit.LOST)
        placed.append(result)
        candidate = chosen.get(number)
        if candidate is None:
            continue
        result.fit = candidate.fit
        result.start, result.end = candidate.start, candidate.end
        result.drift = candidate.drift
        if candidate.fit is Fit.MOVED and candidate.shift == 0:
            result.fit = Fit.EXACT
    return placed


def _check_doubtful_places(
    index: LineIndex, placed: List[PlacedHunk], is_original: bool,
) -> None:
    """Have the user decide if a hunk might as well belong somewhere else"""
    known = [p for p in placed if p.start is not None]
    for i, hunk in enumerate(known):
        assert hunk.start is not None
        aligned: Alignment = list(range(hunk.start, hunk.end))
        if hunk.fit is Fit.APPLIED:
            aligned = _drop_added(hunk.hunk, aligned)
        hunk.pieces = [Piece(hunk.hunk, hunk.fit, hunk.start, aligned)]
        if is_original:
            continue
        # The neighbours tell by how much the text has moved
        before = known[i - 1].drift if i else 0
        is_expected = hunk.shift == before or (
            i + 1 < len(known) and known[i + 1].shift == hunk.drift)
        hunk.reason = _find_doubt(index, hunk, is_expected)
        if hunk.reason and hunk.fit is Fit.APPLIED:
            # Then have a closer look at whether the old lines are there
            hunk.start, hunk.pieces = None, []
        elif hunk.reason:
            hunk.fit = hunk.pieces[0].fit = Fit.REVIEW


def _find_doubt(
    index: LineIndex, placed: PlacedHunk, is_expected: bool,
) -> str:
    """Say why the place of a complete hunk is doubtful, if it is"""
    hunk = placed.hunk
    is_done = placed.fit is Fit.APPLIED
    block, missing = (hunk.new, "-") if is_done else (hunk.old, "+")
    if block == index.lines and (hunk.old or not hunk.old_start):
        return ""
    ops = {op for op, _ in hunk.lines}
    if " " not in ops:
        if not is_expected or not _is_evidence(block) or missing not in ops:
            return "the patch has too little context to be sure"
        if is_done and "-" not in ops:
            return "the patch has too little context to be sure"

    # At the very start or end of the file, there's context on one side only.
    # That says little if there's now something else at the start or the end.
    parts = split_hunk(hunk)
    for part, op, is_at_edge, where in (
        (parts[0], hunk.lines[0][0], placed.start == 0, "start"),
        (parts[-1], hunk.lines[-1][0], placed.end == len(index.lines), "end"),
    ):
        only_missing = {op for op, _ in part.lines} <= {" ", missing}
        if op != " " and only_missing and not is_at_edge:
            return f"your file has other text at the {where}"

    if not is_expected:
        if is_done and any(_is_still_there(index, part) for part in parts):
            return "your file still has the lines to be removed"
        if len(index.find_block(block)) > 1 or not is_done and any(
                _count_similar_places(index, part) > 1 for part in parts):
            return "there are several places like this one"
        # This may still be somewhere else than intended. For example, the
        # only table left may have a row like the one from another table.
        leading = count_leading_context(hunk)
        trailing = count_trailing_context(hunk)
        is_at_edge = (
            leading < trailing and placed.start == 0
            or trailing < leading and placed.end == len(index.lines))
        if get_evidence(index, block) + is_at_edge < MIN_EVIDENCE:
            return "the patch has too little context to be sure"
    return ""


def _is_still_there(index: LineIndex, hunk: Hunk) -> bool:
    """Whether the file has the lines that a hunk with one change removes"""
    removed = [text for op, text in hunk.lines if op == "-"]
    return _is_evidence(removed) and bool(index.find_block(removed)) and (
        # Maybe they only move by a few lines
        not LineIndex(hunk.new).find_block(removed))


def _check_for_duplicates(index: LineIndex, placed: List[PlacedHunk]) -> None:
    """Have the user decide if some of the added lines are there already

    Maybe someone has applied this patch, or a variant of it, before. If so,
    but something else was inserted right after, then all of the context may
    match a second time.
    """
    present = collections.Counter(line.strip() for line in index.lines)
    for hunk in placed:
        present.subtract(
            text.strip() for op, text in hunk.hunk.lines if op != "+")
    for hunk in placed:
        if not hunk.fit.is_certain:
            continue
        added = [
            text.strip() for piece in hunk.pieces if piece.fit is not Fit.APPLIED
            for op, text in piece.hunk.lines if op == "+"]
        # Short lines, such as \end{itemize}, don't mean anything
        added = [text for text in added if len(text) >= 20]
        found = [text for text in added if present[text] > 0]
        evidence = sum(weight(text) / present[text] for text in set(found))
        if found and (3 * len(found) >= len(added) or (
                evidence >= MIN_EVIDENCE and hunk.fit is not Fit.EXACT)):
            hunk.fit = Fit.REVIEW
            hunk.reason = "your file already has some of these lines"


# Second pass: hunks that differ from what's in the file


def _place_incomplete_hunk(
    index: LineIndex, placed: PlacedHunk, is_original: bool, *,
    low: int, high: int, drift: int,
) -> None:
    hunk = placed.hunk
    if not hunk.old:
        # An insertion without any context: all we have is a line number
        start = min(max(hunk.old_index + drift, low), high)
        placed.start = placed.end = start
        placed.drift = start - hunk.old_index
        is_empty = not index.lines and hunk.old_start == 0
        placed.fit = Fit.EXACT if is_original or is_empty else Fit.REVIEW
        if placed.fit is Fit.REVIEW:
            placed.reason = "the patch has no context to check"
        placed.pieces = [Piece(hunk, placed.fit, start)]
        return

    for part in split_hunk(hunk):
        piece = _place_change(index, part, low, high, drift)
        placed.pieces.append(piece)
        found = [i for i in piece.aligned if i is not None]
        if found:
            low = max(low, _first_after_change(piece))
            drift = piece.start - part.old_index
            if placed.start is None:
                inside = part.old_index - hunk.old_index
                placed.start = max(0, piece.start - inside)
            placed.end = max(placed.end, found[-1] + 1)
            placed.drift = drift
    doubt = placed.reason
    fits = {piece.fit for piece in placed.pieces}
    if fits == {Fit.LOST}:
        placed.fit = Fit.LOST
        placed.reason = "there is no similar text in your file"
    elif Fit.LOST in fits or Fit.REVIEW in fits:
        placed.fit = Fit.REVIEW
        placed.reason = "your file has different text here"
        if all(_is_intact(index, p.hunk, p.hunk.old, p.aligned)
               for p in placed.pieces if p.fit is Fit.REVIEW):
            placed.reason = "there are several places like this one"
    elif doubt:
        placed.fit = Fit.REVIEW
    elif fits == {Fit.APPLIED}:
        placed.fit = Fit.APPLIED
    else:
        placed.fit = Fit.FUZZY


def _guess_places(placed: Sequence[PlacedHunk], size: int) -> None:
    """Choose lines at which to show changes that have no place

    This goes by the distance to the neighbouring changes.
    """
    pieces = [piece for hunk in placed for piece in hunk.pieces]
    highs = []
    high = size
    for piece in reversed(pieces):
        highs.append(high)
        if piece.fit is not Fit.LOST:
            found = [i for i in piece.aligned if i is not None]
            high = min(high, found[0] if found else piece.start)
    low = drift = 0
    for piece, high in zip(pieces, reversed(highs)):
        if piece.fit is Fit.LOST:
            old = piece.hunk.old_index + count_leading_context(piece.hunk)
            low = piece.start = max(low, min(old + drift, high))
            continue
        low, drift = piece.start, piece.start - piece.hunk.old_index
        for j, i in enumerate(piece.aligned):
            if i is not None:
                low, drift = i + 1, i - j - piece.hunk.old_index


def _first_after_change(piece: Piece) -> int:
    """The first line that the next change of the same hunk can use

    The context between two changes belongs to both of them.
    """
    last = 0
    aligned = iter(piece.aligned)
    changed = False
    for op, _text in piece.hunk.lines:
        changed = changed or op != " "
        i = next(aligned) if op != "+" else None
        if i is not None and (op == "-" or not changed):
            last = i + 1
    return last


def split_hunk(hunk: Hunk) -> List[Hunk]:
    """Split a hunk into one hunk for each change, with shared context"""
    changes: List[Tuple[int, int]] = []
    for i, (op, _text) in enumerate(hunk.lines):
        if op == " ":
            continue
        if changes and changes[-1][1] == i:
            changes[-1] = (changes[-1][0], i + 1)
        else:
            changes.append((i, i + 1))
    if len(changes) < 2:
        return [hunk]
    parts = []
    for number, (start, end) in enumerate(changes):
        first = changes[number - 1][1] if number else 0
        last = (
            changes[number + 1][0] if number + 1 < len(changes)
            else len(hunk.lines))
        old_before = sum(1 for op, _ in hunk.lines[:first] if op != "+")
        new_before = sum(1 for op, _ in hunk.lines[:first] if op != "-")
        lines = hunk.lines[first:last]
        parts.append(Hunk(
            old_start=hunk.old_start + old_before,
            old_len=sum(1 for op, _ in lines if op != "+"),
            new_start=hunk.new_start + new_before,
            new_len=sum(1 for op, _ in lines if op != "-"),
            lines=lines, heading=hunk.heading, patch_line=hunk.patch_line,
            recounted=hunk.recounted,
        ))
    return parts


def _place_change(
    index: LineIndex, hunk: Hunk, low: int, high: int, drift: int,
) -> Piece:
    """Find the most similar place for a hunk with a single change"""
    expected = hunk.old_index + drift
    old_score, old_aligned = align(index, hunk.old, low, high, expected)
    new_score, new_aligned = align(index, hunk.new, low, high, expected)
    is_open = _is_intact(index, hunk, hunk.old, old_aligned)
    is_done = _is_intact(index, hunk, hunk.new, new_aligned)
    if is_open and is_done:
        # Both of them can be there if the change is a pure deletion
        is_done = old_score < new_score and not _is_still_there(index, hunk)
    if is_done:
        fit, aligned = Fit.APPLIED, _drop_added(hunk, new_aligned)
    elif is_open:
        fit, aligned = Fit.FUZZY, old_aligned
        if _count_similar_places(index, hunk) > 1:
            fit = Fit.REVIEW
    elif old_score >= MIN_SCORE:
        fit, aligned = Fit.REVIEW, old_aligned
    else:
        return Piece(hunk, Fit.LOST, 0, [None] * len(hunk.old))
    start = next(
        (i - j for j, i in enumerate(aligned) if i is not None), expected)
    return Piece(hunk, fit, max(0, start), aligned)


def _count_similar_places(index: LineIndex, hunk: Hunk) -> int:
    """Count places where a change would fit if one ignores the context"""
    leading = count_leading_context(hunk)
    removed = [text for op, text in hunk.lines if op == "-"]
    if _is_evidence(removed) or any(len(t.split()) > 3 for t in removed):
        return len(index.find_block(removed))
    # Otherwise include the lines right next to it
    core = hunk.old[max(0, leading - 1):leading + len(removed) + 1]
    return len(index.find_block(core))


def _drop_added(hunk: Hunk, new_aligned: Alignment) -> Alignment:
    """Translate an alignment of the new lines to one of the old lines"""
    aligned: Alignment = []
    remaining = iter(new_aligned)
    for op, _text in hunk.lines:
        if op == "-":
            aligned.append(None)
        elif op == "+":
            next(remaining)
        else:
            aligned.append(next(remaining))
    return aligned


def _is_intact(
    index: LineIndex, hunk: Hunk, block: List[bytes], aligned: Alignment,
) -> bool:
    """Whether a change and the lines right next to it are unmodified

    Then there's no doubt what the change means for this file, even if other
    context lines differ. `block` is either the old or the new side of the
    hunk, which has to have a single change.
    """
    leading = count_leading_context(hunk)
    trailing = count_trailing_context(hunk)
    first = max(0, leading - 1)
    last = min(len(block), len(block) - trailing + 1)
    core = aligned[first:last]
    if not core or None in core:
        return False
    if [index.lines[i] for i in core] != block[first:last]:
        return False
    if core[-1] - core[0] != len(core) - 1:
        return False
    # Without context on one side, it has to be at that end of the file
    if not leading and core[0] != 0:
        return False
    if not trailing and core[-1] != len(index.lines) - 1:
        return False
    found = [
        line for i, line in zip(aligned, block)
        if i is not None and index.lines[i] == line]
    return get_evidence(index, found) >= MIN_EVIDENCE or found == index.lines


def align(
    index: LineIndex, block: Sequence[bytes], low: int, high: int,
    expected: int,
) -> Tuple[float, Alignment]:
    """Match the lines of a block with the most similar lines, in order

    Returns a score between 0 and 1 for how much of the block was found, and
    for each line where it was found.
    """
    nothing: Alignment = [None] * len(block)
    if not block or low >= high:
        return 0.0, nothing
    low, high = _narrow_down(index, block, low, high, expected)
    weights = [weight(line) for line in block]
    size = high - low
    if len(block) * size > MAX_CELLS:
        return _align_equal_lines(index, block, low, high, weights)

    # Dynamic programming, as for the edit distance: scores[j][i] is the best
    # score for the first j lines of the block and the first i of the file.
    # Lines in between that don't match cost a little.
    gap = 0.03
    scores = [[0.0] * (size + 1)]
    steps: List[List[str]] = [[""] * (size + 1)]
    for j, line in enumerate(block):
        above = scores[-1]
        row = [0.0] * (size + 1)
        step = ["u"] * (size + 1)
        for i in range(size + 1):
            best, how = above[i], "u"
            if i:
                skipped = row[i - 1] - gap
                if skipped > best:
                    best, how = skipped, "s"
                similarity = index.similarity(line, index.lines[low + i - 1])
                if similarity:
                    distance = abs(low + i - 1 - (expected + j))
                    similarity -= min(0.1, distance * 0.0002)
                    matched = above[i - 1] + weights[j] * similarity
                    if matched > best:
                        best, how = matched, "m"
            row[i], step[i] = best, how
        scores.append(row)
        steps.append(step)

    end = max(range(size + 1), key=lambda i: scores[-1][i])
    score = scores[-1][end] / sum(weights)
    aligned = nothing
    j, i = len(block), end
    while j > 0:
        how = steps[j][i]
        if how == "m":
            aligned[j - 1] = low + i - 1
            i -= 1
            j -= 1
        elif how == "s":
            i -= 1
        else:
            j -= 1
    return score, aligned


def _align_equal_lines(
    index: LineIndex, block: Sequence[bytes], low: int, high: int,
    weights: List[float],
) -> Tuple[float, Alignment]:
    """Faster replacement for `align()` that only finds equal lines"""
    aligned: Alignment = [None] * len(block)
    matcher = difflib.SequenceMatcher(
        None, block, index.lines[low:high], autojunk=False)
    for a, b, size in matcher.get_matching_blocks():
        for k in range(size):
            aligned[a + k] = low + b + k
    found = sum(w for w, i in zip(weights, aligned) if i is not None)
    return found / sum(weights), aligned


def _narrow_down(
    index: LineIndex, block: Sequence[bytes], low: int, high: int,
    expected: int,
) -> Tuple[int, int]:
    """Choose the part of the file that's worth a closer look

    Comparing everything with everything takes too long for large files.
    """
    margin = 60
    if high - low <= len(block) + 4 * margin:
        return low, high
    votes: Counter[int] = collections.Counter()

    def vote(j: int, i: int, value: float) -> None:
        bucket = (i - j) // 8
        votes[bucket] += value
        votes[bucket + 1] += value / 2
        votes[bucket - 1] += value / 2

    for j, line in enumerate(block):
        places = [i for i in index.positions.get(line, ()) if low <= i < high]
        for i in places:
            vote(j, i, weight(line) / len(places) ** 0.5)
    by_weight = sorted(range(len(block)), key=lambda j: -len(block[j]))
    for j in by_weight[:4]:
        if len(block[j].split()) < 4:
            continue
        for i in range(low, high):
            similarity = index.similarity(block[j], index.lines[i])
            if similarity:
                vote(j, i, similarity * weight(block[j]))
    if votes:
        start = 8 * min(
            votes, key=lambda b: (-round(votes[b], 3), abs(8 * b - expected)))
    else:
        start = expected
    return (
        max(low, min(start - margin, high - margin)),
        min(high, max(start + len(block) + margin, low + margin)),
    )


# Putting it together


#: A line of the result, with its number in the original file if it's from there
SourcedLine = Tuple[Optional[int], bytes]


def rebuild(
    lines: Sequence[bytes], pieces: Sequence[Piece], *, undo: bool = False,
) -> List[SourcedLine]:
    """Apply some pieces to the given lines, unless they already are

    Lines of the file that the patch knows nothing about always stay.

    :param undo: Instead of the patch's new lines, put its old lines in the
        same places. That's the text that the patch was made for, as far as
        we know it.
    """
    out: List[SourcedLine] = []
    pos = 0

    def copy_to(end: int) -> None:
        nonlocal pos
        if end > pos:
            out.extend((i, lines[i]) for i in range(pos, end))
            pos = end

    for piece in pieces:
        if piece.fit is Fit.APPLIED:
            continue
        aligned = piece.aligned
        if not any(op != " " for op, _ in piece.hunk.lines):
            continue
        anchored = all(i is None for i in aligned)
        if anchored:
            copy_to(piece.start)
        old = 0
        for op, text in piece.hunk.lines:
            if op != "+":
                i = aligned[old]
                old += 1
                if i is not None:
                    anchored = True
                    if op == " ":
                        copy_to(i + 1)
                    elif i >= pos:
                        copy_to(i)
                        pos = i + 1
            if not anchored and op != " ":
                # Nothing before this was found, so go by what follows
                following = [i for i in aligned[old:] if i is not None]
                if following:
                    copy_to(following[0])
                anchored = True
            if op == ("-" if undo else "+"):
                out.append((None, text))
    copy_to(len(lines))
    return out


def join_lines(lines: Sequence[bytes]) -> bytes:
    """Join lines, taking care that only the last one may lack a newline"""
    return b"".join(
        line if line.endswith(b"\n") or i == len(lines) - 1 else line + b"\n"
        for i, line in enumerate(lines))
