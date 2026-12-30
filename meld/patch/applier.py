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

"""Work out what a patch makes of the contents of a file

Everything here goes from bytes to bytes. External programs run on copies in
a temporary folder and don't get to know where the real files are.

A hunk counts as fitting only if two things agree on the result: GNU patch,
and our own idea of where the hunk goes (see `meld.patch.matcher`). All
other hunks are up to the user. For these there's a proposal, in which they
are at the most likely place.
"""

import collections
import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from meld.patch.matcher import (
    Fit,
    PlacedHunk,
    SourcedLine,
    join_lines,
    place_hunks,
    rebuild,
    split_lines,
)
from meld.patch.parser import FilePatch, Hunk

#: Seconds after which we give up on an external program
TIMEOUT = 60


class ToolMissing(RuntimeError):
    """A program that we need isn't installed"""


@dataclass
class Outcome:
    """The effect of a patch on the contents of one file"""

    #: The contents with all hunks that certainly fit
    after: bytes
    hunks: List[PlacedHunk] = field(default_factory=list)
    #: The contents with all hunks at their most likely place, if some of
    #: them need a decision
    proposed: Optional[bytes] = None
    #: The original contents, but with the text that the patch expects in
    #: those places that need a decision
    expected: Optional[bytes] = None
    #: Whether this is exactly the version that the patch was made for
    is_original: bool = False
    #: Whether line endings differ between the patch and the file
    line_endings_differ: bool = False

    @property
    def is_certain(self) -> bool:
        return all(hunk.fit.is_certain for hunk in self.hunks)


def apply_hunks(content: bytes, patch: FilePatch) -> Outcome:
    """Apply the hunks for a file to its contents"""
    is_original = is_blob(content, patch.old_blob)
    original_lines = split_lines(content)
    lines, hunks = original_lines, patch.hunks
    ignore_cr = not is_original and _line_endings_differ(lines, hunks)
    if ignore_cr:
        lines = [_without_cr(line) for line in lines]
        hunks = [
            _with_lines(h, [(op, _without_cr(text)) for op, text in h.lines])
            for h in hunks]

    placed = place_hunks(lines, hunks, is_original=is_original)
    for hunk in placed:
        if hunk.hunk.recounted and hunk.fit.is_certain:
            _demote(hunk, "this part of the patch is damaged or was edited")

    result = _apply_certain(lines, placed)
    if result is None:
        # GNU patch sees it differently. That's most likely about hunks with
        # deviating context, but when in doubt, leave it all to the user.
        for hunk in placed:
            if hunk.fit is Fit.FUZZY:
                _demote(hunk, "the surrounding text differs")
        result = _apply_certain(lines, placed)
    if result is None:
        for hunk in placed:
            if hunk.fit is not Fit.APPLIED and hunk.fit.is_certain:
                _demote(hunk, "GNU patch gets a different result")
        result = list(enumerate(lines))

    newline = _usual_newline(original_lines) if ignore_cr else None

    def restore(sourced: Sequence[SourcedLine]) -> bytes:
        """Get back to the file's own line endings"""
        restored = []
        for i, text in sourced:
            if newline and i is not None:
                text = original_lines[i]
            elif newline and text.endswith(b"\n"):
                text = text[:-1] + newline
            restored.append(text)
        return join_lines(restored)

    outcome = Outcome(
        after=restore(result), hunks=placed, is_original=is_original,
        line_endings_differ=ignore_cr)
    if not outcome.is_certain:
        pieces = [piece for hunk in placed for piece in hunk.pieces]
        doubtful = [
            piece for hunk in placed for piece in hunk.pieces
            if not hunk.fit.is_certain]
        outcome.proposed = restore(rebuild(lines, pieces))
        outcome.expected = restore(rebuild(lines, doubtful, undo=True))
    return outcome


def _demote(hunk: PlacedHunk, reason: str) -> None:
    hunk.fit = Fit.REVIEW
    hunk.reason = reason


def _apply_certain(
    lines: List[bytes], placed: Sequence[PlacedHunk],
) -> Optional[List[SourcedLine]]:
    """Apply the hunks that fit, or return None if there's any doubt"""
    todo = [
        hunk for hunk in placed
        if hunk.fit.is_certain and hunk.fit is not Fit.APPLIED]
    if not todo:
        return list(enumerate(lines))
    pieces = [piece for hunk in todo for piece in hunk.pieces]
    result = rebuild(lines, pieces)
    texts = [text for _, text in result]
    if not _only_changes_what_the_patch_says(lines, texts, todo):
        return None
    if run_patch(b"".join(lines), todo) != b"".join(texts):
        return None
    return result


def _only_changes_what_the_patch_says(
    before: Sequence[bytes], after: Sequence[bytes],
    hunks: Sequence[PlacedHunk],
) -> bool:
    """Check that no other line has disappeared or shown up"""
    count = collections.Counter
    minus = count(t for h in hunks for op, t in h.hunk.lines if op == "-")
    plus = count(t for h in hunks for op, t in h.hunk.lines if op == "+")
    disappeared = count(before) - count(after)
    appeared = count(after) - count(before)
    return not (disappeared - minus) and not (appeared - plus)


def run_patch(content: bytes, placed: Sequence[PlacedHunk]) -> Optional[bytes]:
    """Have GNU patch apply some hunks to a copy of the contents

    Returns None unless all of them fit.

    In merge mode, patch doesn't use “fuzz”. This is on purpose: ignoring
    context lines is what makes patch insert the same paragraph twice if a
    patch has already been applied, because blank lines are all that's left
    to tell where it goes.
    """
    chunks = [b"--- old\n+++ new\n"]
    for hunk in placed:
        assert hunk.start is not None
        first = hunk.start + 1 if hunk.hunk.old else hunk.start
        chunks.append(format_hunk(hunk.hunk, first))
    with tempfile.TemporaryDirectory(prefix="meld-patch-") as folder:
        paths = {
            name: os.path.join(folder, name) for name in ("old", "diff", "new")}
        _write(paths["old"], content)
        _write(paths["diff"], b"".join(chunks))
        status = _run([
            "patch", "--unified", "--force", "--merge", "--silent",
            f"--output={paths['new']}", paths["old"], paths["diff"],
        ], folder)
        if status != 0:
            return None
        with open(paths["new"], "rb") as f:
            return f.read()


def format_hunk(hunk: Hunk, old_start: int) -> bytes:
    """Write a hunk in unified diff format, for the given line"""
    out = [b"@@ -%d,%d +%d,%d @@\n" % (
        old_start, len(hunk.old), hunk.new_start, len(hunk.new))]
    for op, text in hunk.lines:
        out.append(op.encode() + text)
        if not text.endswith(b"\n"):
            out.append(b"\n\\ No newline at end of file\n")
    return b"".join(out)


def apply_binary(content: Optional[bytes], patch: FilePatch) -> Optional[bytes]:
    """Have git apply a binary patch to a copy of the contents

    Returns None if the patch isn't for these contents.
    """
    if patch.binary is None or not patch.old_blob or not patch.new_blob:
        return None
    # The data has the original direction, even if we want to go backwards
    original = patch.reversed() if patch.binary_reversed else patch
    header = [b"diff --git a/file b/file"]
    if original.kind == "add":
        header.append(b"new file mode 100644")
    elif original.kind == "delete":
        header.append(b"deleted file mode 100644")
    header.append(b"index %s..%s" % (
        original.old_blob or b"", original.new_blob or b""))
    header.append(b"GIT binary patch")
    text = b"\n".join(header + list(patch.binary)) + b"\n"
    with tempfile.TemporaryDirectory(prefix="meld-patch-") as folder:
        target = os.path.join(folder, "file")
        diff = os.path.join(folder, "diff")
        if content is not None:
            _write(target, content)
        _write(diff, text)
        command = ["git", "-c", "core.autocrlf=false", "apply"]
        if patch.binary_reversed:
            command.append("--reverse")
        if _run(command + [diff], folder) != 0:
            return None
        try:
            with open(target, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None


def is_blob(content: bytes, blob: Optional[bytes]) -> bool:
    """Whether contents have the given (abbreviated) Git object name"""
    if not blob or len(blob) < 7 or not blob.strip(b"0"):
        return False
    name = blob.decode()
    data = b"blob %d\0" % len(content) + content
    return (
        hashlib.sha1(data, usedforsecurity=False).hexdigest().startswith(name)
        or hashlib.sha256(data).hexdigest().startswith(name)
    )


def _write(path: str, content: bytes) -> None:
    with open(path, "wb") as f:
        f.write(content)


def _run(command: List[str], folder: str) -> int:
    """Run a program on temporary files, sheltered from the user's setup"""
    env: Dict[str, str] = {
        key: value for key, value in os.environ.items()
        # These would change what git and patch do
        if not key.startswith("GIT_") and not re.match(
            r"PATCH_|POSIXLY_CORRECT$|QUOTING_STYLE$|SIMPLE_BACKUP|VERSION_CO",
            key)
    }
    env["LC_ALL"] = "C"
    # Don't look for a repository in the folders above the temporary folder
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.realpath(folder))
    try:
        return subprocess.run(
            command, cwd=folder, env=env, timeout=TIMEOUT,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=False,
        ).returncode
    except FileNotFoundError as err:
        raise ToolMissing(command[0]) from err
    except subprocess.TimeoutExpired:
        return -1


# Line endings


def _without_cr(line: bytes) -> bytes:
    return line[:-2] + b"\n" if line.endswith(b"\r\n") else line


def _with_lines(hunk: Hunk, lines: List[Tuple[str, bytes]]) -> Hunk:
    return Hunk(
        hunk.old_start, hunk.old_len, hunk.new_start, hunk.new_len, lines,
        hunk.heading, hunk.patch_line, hunk.recounted)


def _line_endings_differ(
    lines: Sequence[bytes], hunks: Sequence[Hunk],
) -> bool:
    """Whether more of the patch fits if we ignore how lines end"""
    wanted = [text for hunk in hunks for text in hunk.old]
    if not any(line.endswith(b"\r\n") for line in (*lines, *wanted)):
        return False
    exact = set(lines)
    loose = {_without_cr(line) for line in lines}
    return (
        sum(_without_cr(text) in loose for text in wanted) >
        sum(text in exact for text in wanted)
    )


def _usual_newline(lines: Sequence[bytes]) -> bytes:
    windows = sum(1 for line in lines if line.endswith(b"\r\n"))
    return b"\r\n" if 2 * windows > len(lines) else b"\n"
