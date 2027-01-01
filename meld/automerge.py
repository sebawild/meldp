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

"""Start a merge with everything in place that isn't a conflict

What is a conflict, and what happens to all other changes, is up to Git. It
gets the unchanged contents of the files, so neither text filters nor line
endings make a difference.

`git merge-file` doesn't tell which lines of the files belong to a conflict. So
do the same merge here, based on the differences that Git finds, and only use
it if the result is the same.

A conflict starts with the text from before both changes. It's open until the
user takes over one of the versions, or changes something there. After copying
just a part of a version, it stays open until the user says that it's done.
"""

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import (
    Callable,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from gi.repository import GLib, Gtk

from meld.conf import _
from meld.matchers.diffutil import Differ
from meld.matchers.myers import DiffChunk
from meld.textformat import LINE_ENDING, TextFormat, convert

#: The first line of something, and the one after its last line
Range = Tuple[int, int]
#: What belongs to a conflict in the middle, on the left, and on the right
ConflictLines = Tuple[Range, Range, Range]
Lines = List[bytes]

HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
#: Anything in a file that could be mistaken for one of Git's markers
MARKER = re.compile(rb"^(?:<+|\|+|=+|>+)", re.MULTILINE)


class MergeError(Exception):
    """There's no automatic merge, for a reason that the user can read"""


@dataclass(frozen=True)
class Conflict:
    """A place in the merge result that's up to the user"""

    #: The characters of the result that it's about
    start: int
    end: int
    #: The lines that are there as long as nobody has decided
    before: List[str]
    #: Whether this goes up to the end of the file
    reaches_end: bool
    #: What the two versions have in this place
    versions: Tuple[List[str], List[str]]
    left: Range
    right: Range

    @property
    def is_after_end(self) -> bool:
        """Whether this is about new lines after the last one

        There's nothing in the result there, not even a line. So it starts at
        the end of the last one, and whatever gets there has a line break
        before it.
        """
        return self.reaches_end and not self.before

    def split(
        self, text: str, starts_line: bool, is_end: bool,
    ) -> Tuple[int, List[str]]:
        """Split the text that's in this place now into lines

        :param starts_line: Whether it's at the start of a line. Otherwise,
            the first part of it still belongs to the line before.
        :param is_end: Whether there's nothing after it
        :return: The number of the first complete line, and all of them
        """
        lines = text.split("\n")
        if not self.reaches_end and not (is_end and lines[-1]):
            # This part belongs to the line after it
            lines.pop()
        first = int(self.is_after_end or not starts_line)
        return first, lines[first:]

    def is_open(self, lines: List[str], is_partial: bool = False) -> bool:
        """Whether there's no decision yet, with these lines in the result

        :param is_partial: Whether that's just a part of a version so far
        """
        if lines == self.before:
            return True
        # Another kind of line break can be all that's different
        lines = [line.removesuffix("\r") for line in lines]
        if lines in self.versions:
            return False
        # Empty lines before or after it may have nothing to do with it
        return is_partial or _strip(lines) == _strip(self.before)


@dataclass(eq=False)
class ConflictState:
    """What has happened to a conflict so far"""

    conflict: Conflict
    #: Where it is now in the result
    start: Gtk.TextMark
    end: Gtk.TextMark
    #: Whether the user has copied just a part of a version there
    is_partial: bool = False
    #: Whether the user has said so
    is_done: bool = False

    def find_lines(self) -> Tuple[Range, List[str]]:
        """Get its lines in the result, and what's there"""
        buf = self.start.get_buffer()
        start, end = (
            buf.get_iter_at_mark(mark) for mark in (self.start, self.end))
        first, lines = self.conflict.split(
            buf.get_text(start, end, False), start.starts_line(), end.is_end())
        first += start.get_line()
        return (first, first + len(lines)), lines

    @property
    def is_open(self) -> bool:
        return not self.is_done and self.conflict.is_open(
            self.find_lines()[1], self.is_partial)


@dataclass
class OpenConflict:
    """One or several conflicts that the user has yet to decide on"""

    states: List[ConflictState]
    #: Its lines in the result, and in the two versions
    lines: ConflictLines

    @property
    def is_partial(self) -> bool:
        return any(state.is_partial for state in self.states)


def find_open_conflicts(states: Iterable[ConflictState]) -> List[OpenConflict]:
    """Get all open conflicts, from top to bottom

    If the user replaces what's between two of them, then they can end up on
    the same line. They're a single one in that case.
    """
    result: List[OpenConflict] = []
    for state in states:
        if not state.is_open:
            continue
        lines = (
            state.find_lines()[0], state.conflict.left, state.conflict.right)
        if result:
            (start, end), *_sides = result[-1].lines
            if lines[0][0] < end or lines[0][0] == start:
                result[-1].states.append(state)
                result[-1].lines = tuple(
                    (first[0], last[1])
                    for first, last in zip(result[-1].lines, lines))
                continue
        result.append(OpenConflict([state], lines))
    return result


class DecisionAction:
    """The user has marked a conflict as done. This can be undone."""

    def __init__(self, state: ConflictState) -> None:
        self.state = state
        self.buffer = state.start.get_buffer()

    def undo(self) -> List["DecisionAction"]:
        self.state.is_done = False
        return [self]

    def redo(self) -> List["DecisionAction"]:
        self.state.is_done = True
        return [self]


@dataclass(frozen=True)
class Merge:
    format: TextFormat
    conflicts: List[Conflict]


def _strip(lines: List[str]) -> List[str]:
    """Remove empty lines from both ends"""
    filled = [i for i, line in enumerate(lines) if line.strip()]
    return lines[filled[0]:filled[-1] + 1] if filled else []


@dataclass(frozen=True)
class _Block:
    """Lines of the three files that belong to a conflict"""

    left: Range
    base: Range
    right: Range


def merge(left: TextFormat, base: TextFormat, right: TextFormat) -> Merge:
    """Merge two versions of a file

    :raises MergeError: if that's not possible
    """
    versions = (left, base, right)
    # In plain ASCII, all of them are the same
    charsets = {v.charset for v in versions if not v.content.isascii()}
    if len(charsets) > 1:
        raise MergeError(_("The files have different encodings."))
    charset = charsets.pop() if charsets else base.charset

    lines = [_split_lines(v.content) for v in versions]
    parts = [part for part in _merge_lines(*lines) if part]
    content: Lines = []
    size = 0
    conflicts = []
    for part in parts:
        if isinstance(part, _Block):
            new = lines[1][slice(*part.base)]
            if part is not parts[-1] and new and not new[-1].endswith(b"\n"):
                # It used to be the last line, but both versions add others
                new[-1] += (base.newlines or ["\n"])[0].encode()
            sides = ((lines[0], part.left), (lines[2], part.right))
            conflicts.append((
                size, size + len(_to_text(new, charset)),
                _to_lines(new, charset),
                tuple(
                    _to_lines(version[slice(*block)], charset)
                    for version, block in sides),
                *(tuple(len(_to_lines(version[:i], charset)) for i in block)
                  for version, block in sides)))
        else:
            new = part
        content += new
        size += len(_to_text(new, charset))

    try:
        result = TextFormat(b"".join(content), charset)
    except GLib.Error as err:
        raise MergeError(
            _("That’s not possible with the encoding of these files.")) from err
    result.has_final_newline = left.has_final_newline or right.has_final_newline
    return Merge(result, [
        _find_conflict(result.text, start, end, before, end == size, *others)
        for start, end, before, *others in conflicts])


def _find_conflict(
    text: str, start: int, end: int, before: List[str], reaches_end: bool,
    *others,
) -> Conflict:
    """Find a conflict in the text on the screen, without the last newline"""
    if reaches_end and not end:
        # An empty file has an empty line on the screen
        before = [""]
    size = len(text)
    conflict = Conflict(
        min(start, size), min(end, size), before, reaches_end, *others)
    _first, lines = conflict.split(
        text[conflict.start:conflict.end],
        text[:conflict.start][-1:] in ("", "\n"), conflict.end == size)
    if lines != before:
        # This never happens, but the user has to be able to rely on it
        raise MergeError(_("The conflicts aren’t where they should be."))
    return conflict


def is_undecided(
    content: bytes, left: bytes, base: bytes, right: bytes,
) -> bool:
    """Whether a file is what Git writes if there are conflicts

    Otherwise, someone has already worked on it.
    """
    lines = [_split_lines(version) for version in (left, base, right)]
    try:
        parts = list(_merge_lines(*lines))
    except MergeError:
        return False
    results = []
    for version, name in ((lines[0], "left"), (lines[2], "right")):
        result: Lines = []
        for part in parts:
            result += (
                version[slice(*getattr(part, name))]
                if isinstance(part, _Block) else part)
        results.append(_without_newline(result))
    actual = [
        _without_newline(_decide(_split_lines(content), section))
        for section in (0, 2)]
    return actual in (results, results[::-1])


def _decide(lines: Lines, section: int) -> Lines:
    """Replace the conflicts of a file by what's in one of their sections"""
    result = []
    current = None
    for line in lines:
        if line.startswith(b"<<<<<<< "):
            current = 0
        elif current is not None and line.startswith((b"||||||| ", b"|||||||\n")):
            current = 1
        elif current is not None and line.rstrip(b"\r\n") == b"=======":
            current = 2
        elif current is not None and line.startswith(b">>>>>>> "):
            current = None
        elif current is None or current == section:
            result.append(line)
    return result


def _split_lines(content: bytes) -> Lines:
    """Split into lines like Git does"""
    return re.findall(rb"[^\n]*\n|[^\n]+\Z", content)


def _to_text(lines: Lines, charset: str) -> str:
    try:
        text = convert(b"".join(lines), "UTF-8", charset).decode()
    except GLib.Error as err:
        raise MergeError(
            _("That’s not possible with the encoding of these files.")) from err
    return LINE_ENDING.sub("\n", text)


def _to_lines(lines: Lines, charset: str) -> List[str]:
    """Get lines like they are on the screen"""
    return _to_text(lines, charset).removesuffix("\n").split("\n") if lines else []


def _merge_lines(
    left: Lines, base: Lines, right: Lines,
) -> Iterator[Union[Lines, _Block]]:
    """Yield lines that are merged, and what isn't"""
    if base and bool(left) != bool(right) and base not in (left, right):
        # If someone has deleted the whole file, then that's one conflict,
        # rather than one for each part that the other one has changed
        yield _Block((0, len(left)), (0, len(base)), (0, len(right)))
        return

    try:
        with tempfile.TemporaryDirectory(prefix="meld-merge-") as folder:
            for name, lines in (("left", left), ("base", base), ("right", right)):
                with open(os.path.join(folder, name), "wb") as f:
                    f.writelines(lines)
            expected = _run_merge(folder, left + base + right)
            changes = [
                _find_changes(folder, name) for name in ("left", "right")]
    except FileNotFoundError as err:
        raise MergeError(_("This needs Git, which isn’t installed.")) from err
    except OSError as err:
        raise MergeError(str(err)) from err

    parts: List[Union[Lines, _Block]] = [[]]
    done = 0
    for block in _find_blocks(*changes):
        parts[-1] += base[done:block.base[0]]
        done = block.base[1]
        if not block.right or not block.left:
            parts[-1] += (
                left[slice(*block.left)] if block.left
                else right[slice(*block.right)])
        elif left[slice(*block.left)] == right[slice(*block.right)]:
            # Both have made the same change
            parts[-1] += left[slice(*block.left)]
        else:
            parts += [block, []]
    parts[-1] += base[done:]

    result = [
        [_without_newline(lines[slice(*lines_range)]) for lines, lines_range in (
            (left, part.left), (base, part.base), (right, part.right))]
        if isinstance(part, _Block) else part for part in parts]
    if result != expected:
        raise MergeError(_("Git gets a different result."))

    for part in parts:
        if isinstance(part, _Block):
            yield from _narrow_down(part, left, base, right)
        else:
            yield part


def _run_git(folder: str, *args: str) -> subprocess.CompletedProcess:
    # The user's configuration would only make a difference where it shouldn't
    env = {**os.environ, "HOME": folder, "XDG_CONFIG_HOME": folder,
           "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", *args], cwd=folder, env=env, stdin=subprocess.DEVNULL,
        capture_output=True)


def _run_merge(folder: str, all_lines: Lines) -> List:
    """Yield lines that are merged, and the three versions of what isn't"""
    size = 1 + max([6] + [
        len(match.group()) for match in map(MARKER.match, all_lines) if match])
    process = _run_git(
        folder, "merge-file", "--stdout", "--diff3", f"--marker-size={size}",
        "left", "base", "right")
    # This is the number of conflicts, up to 127, unless there was an error
    if not 0 <= process.returncode <= 127:
        raise MergeError(process.stderr.decode("utf-8", "replace").strip())
    parts: List = [[]]
    for line in _split_lines(process.stdout):
        marker = line[:1] if line[:size] == line[:1] * size else b""
        if marker == b"<":
            parts.append([[]])
            target = parts[-1][-1]
        elif marker in (b"|", b"="):
            parts[-1].append([])
            target = parts[-1][-1]
        elif marker == b">":
            parts[-1] = [_without_newline(lines) for lines in parts[-1]]
            parts.append([])
        elif len(parts) % 2:
            parts[-1].append(line)
        else:
            target.append(line)
    return parts


def _without_newline(lines: Lines) -> Lines:
    """Ignore that Git completes the last line of a file in a conflict"""
    return lines[:-1] + [line.rstrip(b"\r\n") for line in lines[-1:]]


def _find_changes(folder: str, name: str) -> List[Tuple[Range, Range]]:
    """Get the lines of the base and of the other file for each difference"""
    # Without any context, Git takes a shortcut that it doesn't take in a merge
    process = _run_git(
        folder, "diff", "--no-index", "--unified=1", "--text", "--no-color",
        "--no-ext-diff", "--no-textconv", "--no-indent-heuristic",
        "--diff-algorithm=myers", "base", name)
    if process.returncode not in (0, 1):
        raise MergeError(process.stderr.decode("utf-8", "replace").strip())
    changes: List[Tuple[Range, Range]] = []
    old = new = -1
    is_open = False
    for line in _split_lines(process.stdout):
        match = HUNK.match(line)
        if match:
            old, old_len, new, new_len = (
                int(n) if n else 1 for n in match.groups())
            # If there are no lines, then it's the number of the line before
            old, new = old - bool(old_len), new - bool(new_len)
            is_open = False
        elif old < 0 or line.startswith(b"\\"):
            # The names of the files, or “No newline at end of file”
            continue
        elif line.startswith(b" "):
            old, new = old + 1, new + 1
            is_open = False
        else:
            start = changes.pop() if is_open else ((old, old), (new, new))
            old += line.startswith(b"-")
            new += line.startswith(b"+")
            changes.append(((start[0][0], old), (start[1][0], new)))
            is_open = True
    return changes


def _find_blocks(
    left: List[Tuple[Range, Range]], right: List[Tuple[Range, Range]],
) -> Iterator:
    """Put changes together that overlap, or that are next to each other"""
    groups: List[Tuple[List, List]] = []
    end = -1
    for change, side in sorted(
            [(change, 0) for change in left] + [(change, 1) for change in right]):
        if change[0][0] > end:
            groups.append(([], []))
        groups[-1][side].append(change)
        end = max(end, change[0][1])
    for sides in groups:
        old = [change[0] for side in sides for change in side]
        start, end = min(o[0] for o in old), max(o[1] for o in old)
        ranges = [
            (side[0][1][0] - (side[0][0][0] - start),
             side[-1][1][1] + (end - side[-1][0][1])) if side else None
            for side in sides]
        yield _Block(ranges[0], (start, end), ranges[1])


def _narrow_down(
    block: _Block, left: Lines, base: Lines, right: Lines,
) -> Iterator[Union[Lines, _Block]]:
    """Separate what both versions agree on from the actual conflict"""
    ours, before, theirs = (
        lines[slice(*lines_range)] for lines, lines_range in (
            (left, block.left), (base, block.base), (right, block.right)))
    if _without_newline(ours) == _without_newline(theirs):
        # They have found different ways to the same result
        yield ours if ours[-1:] > theirs[-1:] else theirs
        return
    shorter = min(len(ours), len(theirs))
    start = next(
        (i for i in range(shorter) if ours[i] != theirs[i]), shorter)
    end = next(
        (i for i in range(shorter - start) if ours[-1 - i] != theirs[-1 - i]),
        shorter - start)
    if before in (ours[start:len(ours) - end], theirs[start:len(theirs) - end]):
        # Then it wouldn't look like a conflict any more, but Git says it is
        yield block
        return
    yield ours[:start]
    yield _Block(
        (block.left[0] + start, block.left[1] - end), block.base,
        (block.right[0] + start, block.right[1] - end))
    yield ours[len(ours) - end:]


class MergeDiffer(Differ):
    """Show open conflicts, and nothing else, as conflicts

    Otherwise, changes to neighbouring lines wouldn't count as conflicts, and
    those that the user has solved by editing still would.
    """

    def __init__(self) -> None:
        super().__init__()
        #: Gives all open conflicts. Without it, this is a normal comparison.
        self.find_conflicts: Optional[
            Callable[[], Sequence[ConflictLines]]] = None

    def _merge_diffs(self, seq0, seq1, texts) -> Iterator:
        if not self.find_conflicts or not self._initialised:
            yield from super()._merge_diffs(seq0, seq1, texts)
            return
        blocks: List[List[DiffChunk]] = [[], []]
        for middle, *sides in self.find_conflicts():
            for i, side in enumerate(sides):
                if middle[1] == self.seqlength[1] and (
                        texts[2 * i][:2] == [""]):
                    # An empty file has one line on the screen
                    side = 0, 1
                blocks[i].append(DiffChunk("conflict", *middle, *side))
        seqs = [
            self._align(seq, blocks[i], texts[1], texts[2 * i])
            for i, seq in enumerate((seq0, seq1))]
        for block in zip(*blocks):
            positions = [seq.index(chunk) for seq, chunk in zip(seqs, block)]
            yield from self._merge_others(
                *(seq[:i] for seq, i in zip(seqs, positions)), texts)
            yield block
            seqs = [seq[i + 1:] for seq, i in zip(seqs, positions)]
        yield from self._merge_others(*seqs, texts)

    def _merge_others(self, seq0, seq1, texts) -> Iterator:
        for chunks in super()._merge_diffs(seq0, seq1, texts):
            if chunks[0] and chunks[0].tag == "conflict":
                chunks = tuple(
                    chunk._replace(tag=(
                        "insert" if chunk.start_a == chunk.end_a else
                        "delete" if chunk.start_b == chunk.end_b else
                        "replace"))
                    for chunk in chunks)
            yield chunks

    def _align(
        self, chunks: List[DiffChunk], blocks: List[DiffChunk], old, new,
    ) -> List[DiffChunk]:
        """Change the differences such that the blocks are among them"""
        for block in blocks:
            # Between two differences, there are equal lines. Go there from the
            # block, in both directions, and compare what's on the way again.
            starts = [(0, 0)] + [(c.end_a, c.end_b) for c in chunks]
            ends = [(c.start_a, c.start_b) for c in chunks]
            ends.append((self.seqlength[1], self.seqlength[1] + (
                starts[-1][1] - starts[-1][0])))
            first = max(
                i for i, (a, b) in enumerate(starts)
                if a <= block.start_a and b <= block.start_b)
            last = min(
                i for i, (a, b) in enumerate(ends)
                if a >= block.end_a and b >= block.end_b)
            # Include one more of the equal lines on each side, and stop where
            # there's another one that separates this from other differences
            offset = starts[first][1] - starts[first][0]
            before = min(ends[first][0], block.start_a, block.start_b - offset)
            missing = 1
            while True:
                extra = min(missing, before - starts[first][0])
                missing, before = missing - extra, before - extra
                if before > starts[first][0] or not first or (
                        chunks[first - 1].tag == "conflict"):
                    break
                first -= 1
                before = ends[first][0]
            before = before, before + starts[first][1] - starts[first][0]

            offset = starts[last][1] - starts[last][0]
            after = max(starts[last][0], block.end_a, block.end_b - offset)
            missing = 1
            while True:
                extra = min(missing, ends[last][0] - after)
                missing, after = missing - extra, after + extra
                if after < ends[last][0] or last == len(chunks):
                    break
                last += 1
                after = starts[last][0]
            after = after, after + starts[last][1] - starts[last][0]

            chunks = [
                *chunks[:first],
                *self._compare(
                    old, new, before, (block.start_a, block.start_b), -1),
                block,
                *self._compare(old, new, (block.end_a, block.end_b), after, 1),
                *chunks[last:]]
        return chunks

    def _compare(self, old, new, start, end, step) -> List[DiffChunk]:
        """Compare lines before (-1) or after (1) a conflict

        The line next to the conflict is the same in all files, unless the user
        has changed it.
        """
        (old_start, new_start), (old_end, new_end) = start, end
        while old_start < old_end and new_start < new_end:
            if step > 0 and old[old_start] == new[new_start]:
                old_start, new_start = old_start + 1, new_start + 1
            elif step < 0 and old[old_end - 1] == new[new_end - 1]:
                old_end, new_end = old_end - 1, new_end - 1
            else:
                break
        if old_start == old_end and new_start == new_end:
            return []
        matcher = self._matcher(
            None, old[old_start:old_end], new[new_start:new_end])
        return [
            DiffChunk(
                chunk.tag, chunk.start_a + old_start, chunk.end_a + old_start,
                chunk.start_b + new_start, chunk.end_b + new_start)
            for chunk in matcher.get_difference_opcodes()]

    def _update_line_cache(self) -> None:
        super()._update_line_cache()
        for i in self.conflicts:
            line = next(c for c in self._merge_cache[i] if c).start_a
            current, _previous, following = self._line_cache[1][line]
            if current != i:
                # If there's nothing in the middle, then this belongs to the
                # same line as a change after it. The conflict comes first.
                self._line_cache[1][line] = i, i - 1 if i else None, following
