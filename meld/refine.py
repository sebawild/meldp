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

"""Take changes apart: into groups of lines, lines, blocks, and words

A change is two pieces of text, one on each side, that are exchanged for each
other. Any cut that goes through both of them makes two smaller changes, and
doing both of these is always the same as doing the whole one. So wherever we
decide to cut, nothing can go wrong; it's just more useful in some places.
"""

import bisect
import collections
import functools
import itertools
import re
from typing import List, NamedTuple, Optional, Sequence, Tuple

from meld.matchers.myers import WordMyersSequenceMatcher

#: Compare each line with all others, up to this number of pairs
MAX_PAIRS = 60_000
#: Two lines belong together if they have this much in common
MIN_SIMILARITY = 0.5
#: How many words may lose their counterpart when cutting between lines
MAX_TORN_WORDS = 2
#: Compare words in texts of up to this size. For more than that, find lines
#: that belong together first.
MAX_TEXT_AT_ONCE = 8_000
#: Don't compare words in more than this at all
MAX_TEXT = 100_000

#: Changed words form a block if there isn't more than this between them
MAX_GAP = 10
#: Look for the other one of two brackets in this many of the next changes
MAX_DISTANCE = 20

LINE = re.compile(r"[^\n]*\n|[^\n]+")
CHARACTER = re.compile(r"\r\n|.|\n|\r")
WORD = re.compile(r"\\?[^\W_]+|[^\w\s]|_")
#: A new section or something like that
STRUCTURE = re.compile(
    r"\s*(?:\\(?:begin|item|(?:sub)*section|chapter|paragraph|label)\b|#+ |[-*] )")
#: What comes in pairs in TeX and Markdown, and anything else that has these
#: characters in it
MARKUP = re.compile(
    r"\\\\|\\[{}()\[\]]|\\(?:[a-zA-Z]+\*?|.)|[{}()\[\]]|``|''|\$\$?|`|\*\*"
    r"|(?<![\w^*{])\*(?=\w)|(?<=[\w.,!?)])\*(?![\w*{])")
CLOSING = {
    ")": "(", "]": "[", "}": "{", "\\)": "\\(", "\\]": "\\[", "\\}": "\\{",
    "''": "``"}
#: These are the same at the start and at the end
TOGGLES = {"$", "$$", "`", "**", "*"}
PAIRED = {*CLOSING, *CLOSING.values(), *TOGGLES}
#: Good places for cutting text, the best ones first
TEXT_BREAKS = (
    re.compile(r"(?<=[.!?:;])[\"')}\]]*(?=\s)"),
    re.compile(r"(?<=,)(?=\s)|(?=\s+--)|(?<=\))(?=\s)"),
    re.compile(r"(?<=\S)(?=\s)"),
    re.compile(r"(?<=\w)(?=[^\w\s])|(?<=[^\w\s])(?=\w)"),
)


class Piece(NamedTuple):
    """A change, as ranges in the left and in the right text

    The unit is either lines or characters.
    """

    start_a: int
    end_a: int
    start_b: int
    end_b: int

    def get_range(self, pane: int) -> Tuple[int, int]:
        return self[2 * pane], self[2 * pane + 1]

    def shift(self, a: int, b: int) -> "Piece":
        return Piece(
            self.start_a + a, self.end_a + a, self.start_b + b, self.end_b + b)

    @property
    def is_one_sided(self) -> bool:
        return self.start_a == self.end_a or self.start_b == self.end_b

    def is_in(self, other: "Piece") -> bool:
        return (
            other.start_a <= self.start_a and self.end_a <= other.end_a
            and other.start_b <= self.start_b and self.end_b <= other.end_b)


Cut = Tuple[int, int]


def apply_cuts(piece: Piece, cuts: Sequence[Cut]) -> List[Piece]:
    """Cut a piece in several places, and ignore cuts that don't go through"""
    pieces = []
    for a, b in sorted(cuts):
        if (
            piece.start_a <= a <= piece.end_a
            and piece.start_b <= b <= piece.end_b
            and (a, b) != (piece.start_a, piece.start_b)
            and (a, b) != (piece.end_a, piece.end_b)
        ):
            pieces.append(Piece(piece.start_a, a, piece.start_b, b))
            piece = Piece(a, piece.end_a, b, piece.end_b)
    return [*pieces, piece]


# Lines


def _get_similarity(a: collections.Counter, b: collections.Counter) -> float:
    size = sum(a.values()) + sum(b.values())
    if not size:
        # Two empty lines
        return 1.0
    return 2 * sum((a & b).values()) / size


def _count_words(line: str) -> collections.Counter:
    return collections.Counter(WORD.findall(line))


@functools.lru_cache(maxsize=8)
def match_lines(a: Tuple[str, ...], b: Tuple[str, ...]) -> List[Cut]:
    """Find lines that are versions of each other, without changing the order

    Gives the best selection if there aren't too many lines, and otherwise
    nothing at all.
    """
    if len(a) * len(b) > MAX_PAIRS:
        return []
    words_a, words_b = [[_count_words(x) for x in lines] for lines in (a, b)]
    similarity = [[_get_similarity(x, y) for y in words_b] for x in words_a]
    best = [[0.0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in reversed(range(len(a))):
        for j in reversed(range(len(b))):
            best[i][j] = max(best[i + 1][j], best[i][j + 1])
            if similarity[i][j] >= MIN_SIMILARITY:
                best[i][j] = max(
                    best[i][j], best[i + 1][j + 1] + similarity[i][j])
    pairs = []
    i = j = 0
    while i < len(a) and j < len(b):
        if similarity[i][j] >= MIN_SIMILARITY and (
                best[i][j] == best[i + 1][j + 1] + similarity[i][j]):
            pairs.append((i, j))
            i, j = i + 1, j + 1
        elif best[i][j] == best[i + 1][j]:
            i += 1
        else:
            j += 1
    return pairs


def _is_good_start(lines: Sequence[str], i: int) -> bool:
    """Whether something new starts here"""
    return 0 < i < len(lines) and bool(lines[i].strip()) and (
        not lines[i - 1].strip() or bool(STRUCTURE.match(lines[i])))


def _choose_middle(
    a: Sequence[str], b: Sequence[str], cuts: Sequence[Cut],
) -> Optional[Cut]:
    """Choose the cut that's closest to the middle, or a better one nearby"""
    size = len(a) + len(b)
    cuts = [c for c in cuts if c not in ((0, 0), (len(a), len(b)))]

    def rate(cut: Cut) -> Tuple[float, Cut]:
        distance = abs(sum(cut) / size - 0.5)
        is_good = _is_good_start(a, cut[0]) or _is_good_start(b, cut[1])
        return distance - (0.2 if is_good else 0), cut
    return min(cuts, key=rate, default=None)


def find_line_cut(a: Sequence[str], b: Sequence[str]) -> Optional[Cut]:
    """Find the best place for cutting a change into two groups of lines

    Gives nothing if there is just one line, or if comparing words makes more
    sense, such as for a paragraph with other line breaks.
    """
    if not a or not b:
        return _choose_middle(a, b, [
            (i if a else 0, i if b else 0)
            for i in range(1, max(len(a), len(b)))])
    if len(a) == len(b) == 1:
        return None
    if len(a) * len(b) <= MAX_PAIRS:
        pairs = match_lines(tuple(a), tuple(b))
        cuts = [*pairs, *((i + 1, j + 1) for i, j in pairs)]
        cut = _choose_middle(a, b, _find_clean_cuts(a, b, cuts))
        if cut:
            return cut
        if _have_same_words(a, b):
            return None
    # There's nothing to go by, so this is just about the size
    i = max(1, len(a) // 2)
    j = _find_counterpart(a, b, i)
    return _choose_middle(a, b, [(i, j)]) or _choose_middle(a, b, [(1, 1)])


def _find_clean_cuts(
    a: Sequence[str], b: Sequence[str], cuts: Sequence[Cut],
) -> List[Cut]:
    """Leave out cuts that separate words from their counterpart

    A few of them don't matter, as there's always some word that just happens
    to be in both texts.
    """
    texts = ["\n".join(lines) for lines in (a, b)]
    if sum(map(len, texts)) > MAX_TEXT:
        return list(cuts)
    equal = [
        (piece, len(WORD.findall(texts[0][piece.start_a:piece.end_a])))
        for is_equal, piece in _compare_words(*texts) if is_equal]
    starts_a, starts_b = [
        [0, *itertools.accumulate(len(line) + 1 for line in lines)]
        for lines in (a, b)]

    def count_torn(cut: Cut) -> float:
        x, y = starts_a[cut[0]], starts_b[cut[1]]
        torn = 0.0
        for piece, count in equal:
            # How much of this is before the cut on one side, but not on the
            # other one?
            size = piece.end_a - piece.start_a
            before = [
                min(max(place - start, 0), size)
                for place, start in ((x, piece.start_a), (y, piece.start_b))]
            torn += abs(before[0] - before[1]) / size * count
        return torn
    return [cut for cut in cuts if count_torn(cut) <= MAX_TORN_WORDS]


def _have_same_words(a: Sequence[str], b: Sequence[str]) -> bool:
    return _get_similarity(
        _count_words("\n".join(a)), _count_words("\n".join(b))
    ) >= MIN_SIMILARITY


def _find_counterpart(a: Sequence[str], b: Sequence[str], i: int) -> int:
    """Find the line that fits best, at the same relative place otherwise"""
    guess = round(i / len(a) * len(b))
    if i < len(a) and a[i].strip():
        words = _count_words(a[i])
        similarity, _distance, j = max(
            (_get_similarity(words, _count_words(line)), -abs(j - guess), j)
            for j, line in enumerate(b))
        if similarity > 0.7:
            return j
    return guess


def map_line(a: Sequence[str], b: Sequence[str], i: int) -> int:
    """Find the line in `b` to cut at if `a` is cut at line `i`"""
    if not b or i <= 0:
        return 0
    if i >= len(a):
        return len(b)
    pairs = match_lines(tuple(a), tuple(b))
    if not pairs:
        return _find_counterpart(a, b, i)
    before = max((p for p in pairs if p[0] < i), default=(-1, -1))
    after = min((p for p in pairs if p[0] >= i), default=(len(a), len(b)))
    if after[0] == i:
        return after[1]
    if before[0] == i - 1:
        return before[1] + 1
    # Somewhere in lines that have no counterpart
    share = (i - before[0] - 1) / (after[0] - before[0] - 1)
    return before[1] + 1 + round(share * (after[1] - before[1] - 1))


def map_lines(
    a: Sequence[str], b: Sequence[str], start: int, end: int,
) -> Tuple[int, int]:
    """Find the lines in `b` that some lines in `a` are another version of

    Where there are no similar lines, it's line by line if both sides have
    equally many of them. Otherwise, these lines only count as versions of each
    other if all of them are selected. So nothing gets replaced that the
    selection may have nothing to do with.
    """
    if len(a) * len(b) > MAX_PAIRS:
        first = map_line(a, b, start)
        return first, max(first, map_line(a, b, end))
    pairs = [(-1, -1), *match_lines(tuple(a), tuple(b)), (len(a), len(b))]
    segments = []
    for (i, j), (next_i, next_j) in zip(pairs, pairs[1:]):
        if i >= 0:
            segments.append(Piece(i, i + 1, j, j + 1))
        if next_i - i == next_j - j:
            segments += (
                Piece(x, x + 1, x, x + 1).shift(0, j - i)
                for x in range(i + 1, next_i))
        else:
            segments.append(Piece(i + 1, next_i, j + 1, next_j))
    return _map_range(segments, start, end)


def _map_range(
    segments: Sequence[Piece], start: int, end: int,
) -> Tuple[int, int]:
    """Map a range from left to right

    :param segments: What belongs together. This has to cover everything.
    """
    targets = []
    nearest = 0
    for segment in segments:
        is_covered = start <= segment.start_a and segment.end_a <= end and (
            segment.start_a < segment.end_a)
        if is_covered:
            targets.append((segment.start_b, segment.end_b))
        elif segment.start_a <= start:
            # That's where new text goes if there's nothing to replace
            nearest = (
                segment.start_b if start == segment.start_a
                and segment.start_a < segment.end_a else segment.end_b)
    if targets:
        return targets[0][0], targets[-1][1]
    return nearest, nearest


# Words


@functools.lru_cache(maxsize=16)
def _compare_words(a: str, b: str) -> List[Tuple[bool, Piece]]:
    """Compare two texts; gives pieces and whether these are equal

    Line breaks of different kinds are equal, too, and pieces of their own if
    they don't have the same length.
    """
    whole = Piece(0, len(a), 0, len(b))
    if not any(whole):
        return []
    if a == b or len(a) + len(b) > MAX_TEXT:
        return [(a == b, whole)]
    if len(a) + len(b) <= MAX_TEXT_AT_ONCE:
        return _compare_characters(a, b)
    lines_a, lines_b = (LINE.findall(text) for text in (a, b))
    starts_a, starts_b = (
        [0, *itertools.accumulate(map(len, lines))]
        for lines in (lines_a, lines_b))
    parts = apply_cuts(whole, [
        (starts_a[i + k], starts_b[j + k])
        for i, j in match_lines(tuple(lines_a), tuple(lines_b))
        for k in (0, 1)])
    result = []
    for part in parts:
        texts = a[part.start_a:part.end_a], b[part.start_b:part.end_b]
        if sum(map(len, texts)) > MAX_TEXT_AT_ONCE:
            result.append((texts[0] == texts[1], part))
            continue
        result += (
            (is_equal, piece.shift(part.start_a, part.start_b))
            for is_equal, piece in _compare_characters(*texts))
    return result


def _compare_characters(a: str, b: str) -> List[Tuple[bool, Piece]]:
    characters_a, characters_b = (CHARACTER.findall(x) for x in (a, b))
    offsets_a, offsets_b = (
        [0, *itertools.accumulate(map(len, characters))]
        for characters in (characters_a, characters_b))
    texts = [text.replace("\r\n", "\n") for text in (a, b)]
    has_same_breaks = ("\r\n" in a) == ("\r\n" in b)
    result = []
    for chunk in WordMyersSequenceMatcher(None, *texts).get_opcodes():
        is_equal, whole = chunk.tag == "equal", Piece(*chunk[1:])
        cuts = [
            (i + shift, whole.start_b - whole.start_a + i + shift)
            for i in range(whole.start_a, whole.end_a)
            if texts[0][i] == "\n"
            for shift in (0, 1)] if is_equal and not has_same_breaks else []
        for piece in dict.fromkeys(apply_cuts(whole, cuts)):
            result.append((is_equal, Piece(
                offsets_a[piece.start_a], offsets_a[piece.end_a],
                offsets_b[piece.start_b], offsets_b[piece.end_b])))
    return result


def find_words(a: str, b: str) -> List[Piece]:
    """Find all words that have changed"""
    return [piece for is_equal, piece in _compare_words(a, b) if not is_equal]


class _Pairs:
    """Find out which brackets in a range have no counterpart there"""

    def __init__(self, text: str) -> None:
        self._marks = [
            (match.start(), match.group()) for match in MARKUP.finditer(text)
            if match.group() in PAIRED]

    def extend(self, open_marks: List[str], start: int, end: int) -> None:
        """Go on with the next range, and update the list of open marks"""
        first, last = (
            bisect.bisect_left(self._marks, (x, "")) for x in (start, end))
        for _position, mark in self._marks[first:last]:
            previous = open_marks[-1] if open_marks else None
            if previous and previous == (
                    mark if mark in TOGGLES else CLOSING.get(mark)):
                open_marks.pop()
            else:
                open_marks.append(mark)


@functools.lru_cache(maxsize=32)
def group_words(a: str, b: str, words: Tuple[Piece, ...]) -> List[Piece]:
    """Put changed words together that are best changed at the same time

    That's the case if there's just a bit of text between them, compared to
    their own size. Also, one half of a pair of brackets is no use without the
    other one, so these stay together within a line.
    """
    def join(p: Piece, q: Piece) -> Piece:
        return Piece(p.start_a, q.end_a, p.start_b, q.end_b)

    def count(text: str) -> int:
        return sum(not character.isspace() for character in text)

    def get_size(p: Piece) -> int:
        return max(count(a[p.start_a:p.end_a]), count(b[p.start_b:p.end_b]))

    def is_same_line(p: Piece, q: Piece) -> bool:
        gap = a[p.end_a:q.start_a]
        # Without any gap, these have been separated because of the lines
        return bool(gap) and "\n" not in gap

    def is_close(p: Piece, q: Piece) -> bool:
        gap = a[p.end_a:q.start_a]
        return is_same_line(p, q) and (
            len(gap) < 3
            or count(gap) <= min(MAX_GAP, get_size(p), get_size(q)))

    def join_close_ones(pieces: Sequence[Piece]) -> List[Piece]:
        result: List[Piece] = []
        for piece in pieces:
            while result and is_close(result[-1], piece):
                piece = join(result.pop(), piece)
            result.append(piece)
        return result

    pairs_a, pairs_b = _Pairs(a), _Pairs(b)

    def find_other_half(pieces: Sequence[Piece], i: int) -> int:
        """Get the last piece that the one at `i` needs for its brackets"""
        open_a: List[str] = []
        open_b: List[str] = []
        end_a, end_b = pieces[i].start_a, pieces[i].start_b
        for j in range(i, min(i + 1 + MAX_DISTANCE, len(pieces))):
            if j > i and not is_same_line(pieces[j - 1], pieces[j]):
                break
            pairs_a.extend(open_a, end_a, pieces[j].end_a)
            pairs_b.extend(open_b, end_b, pieces[j].end_b)
            end_a, end_b = pieces[j].end_a, pieces[j].end_b
            if open_a == open_b:
                return j
        # There is none. That's wrong in the text itself, or an interval.
        return i

    groups = join_close_ones(words)
    while True:
        result = []
        i = 0
        while i < len(groups):
            last = find_other_half(groups, i)
            result.append(join(groups[i], groups[last]))
            i = last + 1
        result = join_close_ones(result)
        if len(result) == len(groups):
            return result
        groups = result


def map_words(
    a: str, b: str, start: int, end: int,
) -> Piece:
    """Find the counterpart of some text, and include complete words"""
    segments: List[Piece] = []
    for is_equal, piece in _compare_words(a, b):
        # Just line breaks of different kinds are equal without being the same
        if is_equal and (
                piece.end_a - piece.start_a == piece.end_b - piece.start_b):
            # Each character has a counterpart of its own. That's too many
            # pieces to list, but we only need to know those at both ends.
            marks = sorted({
                0, piece.end_a - piece.start_a,
                *(x - piece.start_a for x in (start, end)
                  if piece.start_a < x < piece.end_a)})
            segments += (
                Piece(x, y, x, y).shift(piece.start_a, piece.start_b)
                for x, y in zip(marks, marks[1:]))
            continue
        segments.append(piece)
        text = a[piece.start_a:piece.end_a]
        selected = a[max(start, piece.start_a):min(end, piece.end_a)].strip()
        if selected and (
            # The blanks around new words have to come along
            selected == text.strip()
            or len(WORD.findall(text)) == 1 and not re.search(r"\s", text)
        ):
            start, end = min(start, piece.start_a), max(end, piece.end_a)
    return Piece(start, end, *_map_range(segments, start, end))


def find_text_cut(text: str) -> Optional[int]:
    """Find the best place for cutting text that's only on one side

    Gives nothing if it's only a word. Blanks go to the second part.
    """
    start = len(text) - len(text.lstrip())
    end = len(text.rstrip())
    middle = (start + end) / 2
    for i, regex in enumerate(TEXT_BREAKS):
        # The better the place, the further away from the middle it may be
        reach = (end - start) * (0.3, 0.2, 0.5, 0.5)[i]
        places = [
            match.end() for match in regex.finditer(text)
            if start < match.end() < end
            and abs(match.end() - middle) <= reach]
        if places:
            return min(places, key=lambda place: abs(place - middle))
    return None
