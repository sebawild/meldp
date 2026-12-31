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

"""Write patches, which is the opposite of what the rest of this package does

All patches have the format of `git diff --binary`, so `git apply` and
`patch -p1` can both read them. (GNU patch can't do binary files, though.)

A patch that leaves something out, or doesn't fit, is of no use, and that may
only turn out when it's too late. So each one gets read and applied again, to
a copy in memory, before anyone gets to see it.

Nothing in here changes any of the files that a patch is about, or anything in
a Git repository.
"""

import base64
import collections
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import zlib
from dataclasses import dataclass, field
from typing import Dict, Generator, Iterable, List, Optional, Sequence, Set, Tuple

from meld.patch.applier import (
    ToolMissing,
    apply_binary,
    apply_hunks,
    format_hunk,
    is_blob,
)
from meld.patch.matcher import split_lines
from meld.patch.parser import FilePatch, Hunk, PatchError, parse_patch

FILE = 0o100644
PROGRAM = 0o100755
SYMLINK = 0o120000
SUBMODULE = 0o160000

#: How many files to pass to Git at once, and how many to name in messages
BATCH = 200
MAX_NAMES = 4

C_ESCAPES = {
    7: b"a", 8: b"b", 9: b"t", 10: b"n", 11: b"v", 12: b"f", 13: b"r",
    ord('"'): b'"', ord("\\"): b"\\",
}


class CreationError(Exception):
    """There is no patch, for the given reason"""


@dataclass
class NewPatch:
    """A patch that has been checked, and what there is to say about it"""

    data: bytes = b""
    files: List[FilePatch] = field(default_factory=list)
    #: What the user should know, such as files that had to be left out
    notes: List[str] = field(default_factory=list)

    def count(self, kind: str) -> int:
        """Count files by what happens to them, as in `FilePatch.kind`"""
        return sum(1 for patch in self.files if patch.kind == kind)

    def count_lines(self, op: str) -> int:
        return sum(
            1 for patch in self.files for hunk in patch.hunks
            for line_op, _ in hunk.lines if line_op == op)

    @property
    def num_binary(self) -> int:
        return sum(1 for patch in self.files if patch.binary is not None)

    @property
    def num_links(self) -> int:
        return sum(
            1 for patch in self.files
            if SYMLINK in (patch.old_mode, patch.new_mode))


#: Creating a patch may take a while. So it's done step by step, with the name
#: of the next file each time.
Creation = Generator[str, None, NewPatch]


# A single file


def quote_name(name: bytes) -> bytes:
    """Quote a file name in the same way as Git, if necessary"""
    if not re.search(rb'[\x00-\x1f\x7f"\\]', name):
        return name
    out = bytearray(b'"')
    for char in name:
        if char in C_ESCAPES:
            out += b"\\" + C_ESCAPES[char]
        elif char < 32 or char == 127:
            out += b"\\%03o" % char
        else:
            out.append(char)
    return bytes(out + b'"')


def hash_blob(content: Optional[bytes]) -> bytes:
    """Get the name that Git has for these contents"""
    if content is None:
        return b"0" * 40
    data = b"blob %d\0" % len(content) + content
    return hashlib.sha1(data, usedforsecurity=False).hexdigest().encode()


def format_file(
    name: str, old: Optional[bytes], new: Optional[bytes],
    old_mode: int = FILE, new_mode: int = FILE,
) -> bytes:
    """Write the part of a patch that is about a certain file

    :param name: Relative path, for both versions
    :param old: The contents before; None if there is no such file
    :param new: The contents after; None if there is no such file any more
    """
    if old == new and (old is None or old_mode == new_mode):
        return b""
    path = os.fsencode(name)
    old_name, new_name = quote_name(b"a/" + path), quote_name(b"b/" + path)
    header = [old_name, new_name]
    if b" " in path and not (old and new) and not old_name.startswith(b'"'):
        # GNU patch relies on this line for empty files, and doesn't understand
        # blanks in there
        header = [b'"%s"' % name for name in header]
    out = [b"diff --git %s %s\n" % (header[0], header[1])]
    suffix = b""
    if old is None:
        out.append(b"new file mode %o\n" % new_mode)
    elif new is None:
        out.append(b"deleted file mode %o\n" % old_mode)
    elif old_mode != new_mode:
        out.append(b"old mode %o\nnew mode %o\n" % (old_mode, new_mode))
    else:
        suffix = b" %o" % new_mode
    if old != new:
        is_binary = b"\0" in (old or b"") or b"\0" in (new or b"")
        # Git needs the complete hashes for binary files
        length = None if is_binary else 10
        out.append(b"index %s..%s%s\n" % (
            hash_blob(old)[:length], hash_blob(new)[:length], suffix))
        if is_binary:
            out += [
                b"GIT binary patch\n",
                _format_literal(new or b""), _format_literal(old or b"")]
        elif old or new:
            # A tab shows where a name with blanks ends
            end = b"\t\n" if b" " in path else b"\n"
            out += [
                b"--- ", b"/dev/null\n" if old is None else old_name + end,
                b"+++ ", b"/dev/null\n" if new is None else new_name + end,
                _format_hunks(old or b"", new or b"")]
    return b"".join(out)


def _format_hunks(old: bytes, new: bytes) -> bytes:
    if not old or not new:
        op, start = ("+", (0, 1)) if new else ("-", (1, 0))
        lines = split_lines(old or new)
        counts = (0, len(lines)) if new else (len(lines), 0)
        return format_hunk(Hunk(
            start[0], counts[0], start[1], counts[1],
            [(op, line) for line in lines]), start[0])
    with tempfile.TemporaryDirectory(prefix="meld-patch-") as folder:
        paths = []
        for i, content in enumerate((old, new)):
            paths.append(os.path.join(folder, str(i)))
            with open(paths[i], "wb") as f:
                f.write(content)
        output = _run(
            ["diff", "--unified=3", "--text", "--label=0", "--label=1", *paths],
            folder, expected=(1,))
    header = b"--- 0\n+++ 1\n"
    if not output.startswith(header):
        raise CreationError("“diff” doesn’t work as expected.")
    return output[len(header):]


def _format_literal(content: bytes) -> bytes:
    """Encode contents for the binary format of Git"""
    out = [b"literal %d\n" % len(content)]
    data = zlib.compress(content, 9)
    for i in range(0, len(data), 52):
        part = data[i:i + 52]
        # The first letter tells the number of bytes
        length = len(part) + (ord("A") - 1 if len(part) <= 26 else ord("a") - 27)
        out += [bytes([length]), base64.b85encode(part, pad=True), b"\n"]
    return b"".join(out) + b"\n"


def _run(
    command: Sequence[str], folder: str, *,
    expected: Sequence[int] = (0,), env: Optional[Dict[str, str]] = None,
    stdin: bytes = b"",
) -> bytes:
    try:
        process = subprocess.run(
            command, cwd=folder, env={**os.environ, **(env or {}), "LC_ALL": "C"},
            input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False)
    except FileNotFoundError as err:
        raise ToolMissing(command[0]) from err
    if process.returncode not in expected:
        reason = process.stderr.decode("utf-8", "replace").strip()
        name = " ".join(command[:1])
        raise CreationError(f"“{name}” has failed: {reason}")
    return process.stdout


def apply_file(patch: FilePatch, content: Optional[bytes]) -> Optional[bytes]:
    """Apply a patch exactly as it is, or raise a `CreationError`"""
    problem = CreationError(
        f"The patch for {_show_name(patch)} doesn’t work, so it isn’t offered. "
        "Did a file change just now?")
    if (content is None) != (patch.kind == "add"):
        raise problem
    if patch.binary is not None:
        if patch.kind == "delete":
            # The other way round, we get to see whether it's the right file
            if apply_binary(None, patch.reversed()) != content:
                raise problem
            return None
        result = apply_binary(content, patch)
        if result is None:
            raise problem
        return result
    if patch.kind == "add":
        return b"".join(text for hunk in patch.hunks for text in hunk.new)
    assert content is not None
    if patch.kind == "delete":
        if b"".join(t for hunk in patch.hunks for t in hunk.old) != content:
            raise problem
        return None
    if not patch.hunks:
        return content
    if not is_blob(content, patch.old_blob):
        raise problem
    outcome = apply_hunks(content, patch)
    if not outcome.is_certain:
        raise problem
    return outcome.after


def _show_name(patch: FilePatch) -> str:
    name = (patch.names or [b"a/?"])[-1]
    return name.partition(b"/")[2].decode("utf-8", "replace")


def _show_names(names: Sequence[str]) -> str:
    """List some names for a message"""
    shown = [
        os.fsencode(name).decode("utf-8", "replace")
        for name in names[:MAX_NAMES]]
    return ", ".join(shown) + (", …" if len(names) > MAX_NAMES else "")


def _make_note(names: Sequence[str], one: str, several: str) -> List[str]:
    if not names:
        return []
    text = one if len(names) == 1 else several.format(n=len(names))
    return [f"{text}: {_show_names(sorted(names))}"]


def create_file_patch(
    name: str, old: Optional[bytes], new: Optional[bytes],
    old_mode: int = FILE, new_mode: int = FILE,
) -> NewPatch:
    """Write a patch for a single file, and check it"""
    data = format_file(name, old, new, old_mode, new_mode)
    if not data:
        return NewPatch()
    files = _parse(data)
    if len(files) != 1:
        raise CreationError(f"The patch for {name} doesn’t work.")
    names = [
        content is not None and prefix + os.fsencode(name) or None
        for prefix, content in ((b"a/", old), (b"b/", new))]
    if [files[0].old_name, files[0].new_name] != names or (
            apply_file(files[0], old) != new):
        raise CreationError(f"The patch for {name} doesn’t work.")
    return NewPatch(data, files)


def _parse(data: bytes) -> List[FilePatch]:
    try:
        patches = parse_patch(data)
    except PatchError as err:
        raise CreationError(f"The patch can’t be read: {err}") from err
    if patches.notes:
        raise CreationError("\n".join(patches.notes))
    return patches.files


# Folders


def create_folder_patch(
    old_root: str, new_root: str,
    names: Iterable[Tuple[Optional[str], Optional[str]]],
) -> Creation:
    """Write a patch that turns the files in a folder into those in another

    As in Git, a symbolic link in a patch is just that. Whatever it leads to is
    either in the folder itself, or none of its business.

    :param names: Pairs of relative paths. They're only different if file names
        were compared without regard to case. Then the old name stays.
    """
    olds: Dict[str, str] = {}
    news: Dict[str, str] = {}
    renamed = []
    for old_name, new_name in names:
        if old_name is not None:
            path = _stop_at_link(old_root, old_name)
            olds[path] = path
        if new_name is not None:
            path = _stop_at_link(new_root, new_name)
            if old_name not in (None, new_name) and path == new_name:
                renamed.append(old_name or "")
                news[old_name or ""] = path
            else:
                news[path] = path

    parts: List[Tuple[str, NewPatch]] = []
    unreadable = []
    for name in sorted({*olds, *news}):
        yield name
        try:
            old, old_mode = _read_file(old_root, olds.get(name))
            new, new_mode = _read_file(new_root, news.get(name))
        except OSError:
            unreadable.append(name)
            continue
        if old is None or new is None or old_mode == new_mode:
            versions = [(old, new, old_mode, new_mode)]
        elif SYMLINK in (old_mode, new_mode):
            # A link has to go before a file can take its place, or vice versa
            versions = [
                (old, None, old_mode, old_mode), (None, new, new_mode, new_mode)]
        else:
            # When comparing folders, permissions aren't a difference
            versions = [(old, new, old_mode, old_mode)]
        for version in versions:
            patch = create_file_patch(name, *version)
            if patch.data:
                parts.append((name, patch))

    folders = {
        name[:i] for name, _ in parts for i, char in enumerate(name)
        if char == "/"}
    if any(name in folders for name, _ in parts):
        # A folder has to be gone before there can be a file of this name
        parts.sort(key=lambda part: part[1].files[0].kind != "delete")
    result = _join([patch for _, patch in parts])
    result.notes += _make_note(
        unreadable, "One file can’t be read, and is missing from the patch",
        "{n} files can’t be read, and are missing from the patch")
    changed = {name for name, _ in parts}
    result.notes += _make_note(
        [name for name in renamed if name in changed],
        "The patch doesn’t change the name of one file",
        "The patch doesn’t change the names of {n} files")
    return result


def _stop_at_link(root: str, name: str) -> str:
    """Get the path of the first symbolic link on the way to a file, if any"""
    for i, char in enumerate(name):
        if char == os.sep and os.path.islink(os.path.join(root, name[:i])):
            return name[:i]
    return name


def _read_file(root: str, name: Optional[str]) -> Tuple[Optional[bytes], int]:
    if name is None:
        return None, FILE
    path = os.path.join(root, name)
    if os.path.islink(path):
        return os.fsencode(os.readlink(path)), SYMLINK
    if not os.path.exists(path) or os.path.isdir(path):
        return None, FILE
    if not os.path.isfile(path):
        raise OSError("Not a regular file")
    with open(path, "rb") as f:
        is_program = os.fstat(f.fileno()).st_mode & stat.S_IXUSR
        return f.read(), PROGRAM if is_program else FILE


def _join(parts: Sequence[NewPatch]) -> NewPatch:
    """Put patches for single files together"""
    data = b"".join(part.data for part in parts)
    files = _parse(data) if data else []
    expected = [file for part in parts for file in part.files]
    if [(f.kind, f.names, f.hunks and [h.lines for h in f.hunks], f.binary)
            for f in files] != [
            (f.kind, f.names, f.hunks and [h.lines for h in f.hunks], f.binary)
            for f in expected]:
        raise CreationError("The patch as a whole doesn’t work.")
    return NewPatch(data, files)


# Git


def create_git_patch(
    root: str, names: Sequence[str], *, reverse: bool = False,
    location: Optional[str] = None,
) -> Creation:
    """Write a patch with uncommitted changes, just like `git diff HEAD`

    :param root: Top level folder of the repository
    :param names: Relative paths of the files. This can include new files that
        Git doesn't know yet.
    :param reverse: Make a patch that undoes the changes
    :param location: If given, there's a note about other files in this folder
        (a relative path, or an empty string) that have changes, too
    """
    yield ""
    with tempfile.TemporaryDirectory(prefix="meld-patch-") as folder:
        git = _Git(root, os.path.join(folder, "index"))
        names = list(dict.fromkeys(names))
        submodules = [n for n in names if git.is_submodule(n)]
        names = [n for n in names if n not in set(submodules)]
        conflicts = git.prepare(names)
        chunks = []
        for batch in _batches(names):
            yield batch[0]
            chunks.append(git.diff(batch, reverse=reverse))
        data = b"".join(chunks)
        files = _parse(data) if data else []

        by_name = collections.defaultdict(list)
        for patch in files:
            by_name[patch.names[0].partition(b"/")[2]].append(patch)
        if set(by_name) - {os.fsencode(n) for n in names}:
            raise CreationError("The patch has files that it shouldn’t have.")
        hashes = git.hash_files(names)
        for name in names:
            yield name
            git.check(name, by_name[os.fsencode(name)], hashes[name], reverse)

        result = NewPatch(data, files)
        result.notes += _make_note(
            conflicts, "One file still has conflicts",
            "{n} files still have conflicts")
        result.notes += _make_note(
            submodules,
            "One submodule isn’t in the patch", "{n} submodules aren’t in the patch")
        if location is not None:
            others = git.find_changed(location) - {*names, *submodules}
            result.notes += _make_note(
                sorted(others),
                "One more file has changes, but isn’t in the patch because the "
                "list doesn’t show it",
                "{n} more files have changes, but aren’t in the patch because "
                "the list doesn’t show them")
    return result


def _batches(names: Sequence[str]) -> List[Sequence[str]]:
    return [names[i:i + BATCH] for i in range(0, len(names), BATCH)]


def _quote_folder(path: str) -> str:
    """Quote a folder for a list of folders in an environment variable"""
    if os.pathsep in path or path.startswith('"'):
        return os.fsdecode(b'"%s"' % re.sub(rb'(["\\])', rb"\\\1", os.fsencode(path)))
    return path


class _Git:
    """Access to a repository, with a copy of the index for our own use"""

    def __init__(self, root: str, index: str):
        self.root = root
        self.env = {"GIT_LITERAL_PATHSPECS": "1", "GIT_OPTIONAL_LOCKS": "0"}
        original = os.path.join(root, os.fsdecode(
            self.run("rev-parse", "--git-path", "index")[:-1]))
        if os.path.exists(original):
            # Git needs the original timestamp, as files that have changed right
            # after it could look the same
            shutil.copy2(original, index)
        self.env["GIT_INDEX_FILE"] = index
        self.head = self.run(
            "rev-parse", "--verify", "--quiet", "HEAD^{commit}",
            expected=(0, 1)).decode().strip()
        if not self.head:
            # There are no commits yet, so everything is new
            self.head = self.run(
                "hash-object", "-t", "tree", "--stdin").decode().strip()
        self._committed: Dict[str, Optional[Tuple[int, str]]] = {}

    def run(self, *args: str, expected: Sequence[int] = (0,),
            stdin: bytes = b"") -> bytes:
        return _run([
            # Settings that would change what the patch looks like, or that
            # start something in the background
            "git", "-c", "core.quotePath=false", "-c", "core.fsmonitor=false",
            "-c", "diff.suppressBlankEmpty=false", *args,
        ], self.root, expected=expected, env=self.env, stdin=stdin)

    def get_committed(self, name: str) -> Optional[Tuple[int, str]]:
        """Get the mode and hash of a file in the last commit"""
        if name not in self._committed:
            self._load_committed([name])
        return self._committed[name]

    def _load_committed(self, names: Sequence[str]) -> None:
        for batch in _batches(names):
            self._committed.update(dict.fromkeys(batch))
            for entry in self.run(
                    "ls-tree", "-z", self.head, "--", *batch).split(b"\0"):
                if entry:
                    info, _, name = entry.partition(b"\t")
                    mode, _kind, blob = info.split()
                    if _kind != b"tree":
                        self._committed[os.fsdecode(name)] = (
                            int(mode, 8), blob.decode())

    def is_submodule(self, name: str) -> bool:
        path = os.path.join(self.root, name)
        committed = self.get_committed(name)
        return bool(committed and committed[0] == SUBMODULE) or (
            os.path.isdir(path) and not os.path.islink(path)
            and committed is None)

    def prepare(self, names: Sequence[str]) -> List[str]:
        """Have Git know about new files, and forget about conflicts

        This only changes our copy of the index.
        """
        if os.path.exists(self.env["GIT_INDEX_FILE"]):
            self.run("update-index", "-q", "--refresh", expected=(0, 1))
        known, conflicts = set(), set()
        for batch in _batches(names):
            for entry in self.run(
                    "ls-files", "--stage", "-z", "--", *batch).split(b"\0"):
                if entry:
                    info, _, name = entry.partition(b"\t")
                    known.add(os.fsdecode(name))
                    if info.split()[2] != b"0":
                        conflicts.add(os.fsdecode(name))
        for name in conflicts:
            mode, blob = self.get_committed(name) or (0, "0" * len(self.head))
            entries = [f"0 {'0' * len(self.head)}\t{name}"]
            if mode:
                entries.append(f"{mode:o} {blob} 0\t{name}")
            else:
                known.discard(name)
            self.run("update-index", "-z", "--index-info", stdin=b"\0".join(
                os.fsencode(entry) for entry in (*entries, "")))
        new = [
            name for name in names if name not in known
            and os.path.lexists(os.path.join(self.root, name))]
        if new:
            self._add(new)
        return sorted(conflicts)

    def _add(self, names: Sequence[str]) -> None:
        """Note new files in our copy of the index, but not their contents"""
        env = self.env
        objects = os.path.join(self.root, os.fsdecode(
            self.run("rev-parse", "--git-path", "objects")[:-1]))
        others = os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES")
        with tempfile.TemporaryDirectory(prefix="meld-patch-") as folder:
            # Git writes an empty object, and that's not for the repository
            self.env = {
                **env, "GIT_OBJECT_DIRECTORY": folder,
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.pathsep.join(
                    filter(None, (_quote_folder(objects), others)))}
            try:
                for batch in _batches(names):
                    self.run("add", "--intent-to-add", "--force", "--", *batch)
            finally:
                self.env = env

    def diff(self, names: Sequence[str], *, reverse: bool) -> bytes:
        # With -R, Git swaps the prefixes as well
        prefixes = ("b/", "a/") if reverse else ("a/", "b/")
        return self.run(
            "diff-index", "--patch", "--binary", "--abbrev=10", "--unified=3",
            "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
            "--no-relative", "--submodule=short",
            f"--src-prefix={prefixes[0]}", f"--dst-prefix={prefixes[1]}",
            *(["-R"] if reverse else []), self.head, "--", *names)

    def hash_files(self, names: Sequence[str]) -> Dict[str, Optional[str]]:
        """Get what the hashes of the files would be if we committed them"""
        hashes: Dict[str, Optional[str]] = {}
        files = []
        for name in names:
            path = os.path.join(self.root, name)
            if os.path.islink(path):
                content = os.fsencode(os.readlink(path))
                hashes[name] = self.run(
                    "hash-object", "--stdin", stdin=content).decode().strip()
            elif os.path.isfile(path):
                files.append(name)
            else:
                hashes[name] = None
        for batch in _batches(files):
            output = self.run("hash-object", "--", *batch).decode().split()
            hashes.update(zip(batch, output))
        return hashes

    def check(
        self, name: str, patches: Sequence[FilePatch], expected: Optional[str],
        reverse: bool,
    ) -> None:
        """Make sure that a patch turns the last commit into what's there now"""
        committed = self.get_committed(name)
        content = None
        if committed:
            if not patches and committed[1] == expected:
                return
            content = self.run("cat-file", "blob", committed[1])
        for patch in reversed(patches) if reverse else patches:
            content = apply_file(
                patch.reversed() if reverse else patch, content)
        if expected is None:
            correct = content is None
        else:
            correct = content is not None and is_blob(content, expected.encode())
        if not correct:
            raise CreationError(
                f"The patch for {name} doesn’t work, so it isn’t offered. Did "
                "the file change just now?")

    def find_changed(self, location: str) -> Set[str]:
        """Find all files with changes, including new ones"""
        paths = [location] if location else []
        output = self.run(
            "diff-index", "--name-only", "--no-renames", "--no-relative",
            "--ignore-submodules=dirty", "-z", self.head, "--", *paths)
        output += self.run(
            "ls-files", "--others", "--exclude-standard", "-z", "--", *paths)
        return {os.fsdecode(name) for name in output.split(b"\0") if name}
