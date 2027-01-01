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

"""Read and write single files in the staging area of Git

What's in there is what the next commit gets. Git itself can only add whole
files, or parts that one chooses in a terminal. This is for any contents.

Nothing in here changes the user's own files.
"""

import os
import stat
import subprocess
from typing import List, NamedTuple, Optional, Sequence, Set, Tuple

from meld.conf import _

#: Modes of files that are just text or data
REGULAR, EXECUTABLE = "100644", "100755"


class StagingError(Exception):
    """Something isn't possible, for a reason that the user can read"""


class Entry(NamedTuple):
    """A file in the staging area"""

    mode: str
    blob: str


def run_git(
    root: str, *args: str, stdin: bytes = b"", ok_codes: Sequence[int] = (0,),
) -> bytes:
    """
    :param ok_codes: Exit codes that don't mean that something went wrong
    :raises StagingError: with what Git has to say about it
    """
    # Just having a look shouldn't get in the way of other programs
    env = {**os.environ, "LC_ALL": "C.UTF-8", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, env=env, input=stdin,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as err:
        raise StagingError(str(err)) from err
    if result.returncode not in ok_codes:
        raise StagingError(
            (result.stderr or result.stdout).decode("utf-8", "replace").strip()
            or f"git {args[0]}: {result.returncode}")
    return result.stdout


class StagedFile:
    """What the staging area has for a file"""

    def __init__(self, root: str, path: str) -> None:
        """
        :param root: Top folder of the repository
        :param path: Full path of the file
        """
        self.root = root
        self.path = path
        self.name = os.path.relpath(path, root)
        #: What was there when we last looked. None if Git doesn't know the
        #: file yet, or if it's staged to be deleted.
        self.entry: Optional[Entry] = None
        #: The same for the last commit
        self.commit_entry: Optional[Entry] = None
        #: Whether there's no text at all. Then it doesn't say anything about
        #: line endings and the like.
        self.is_empty = True

    def find_problem(self) -> str:
        """Say why it's not possible to stage a part of this file, if so"""
        entry = self._read_entry()
        if entry and entry.mode not in (REGULAR, EXECUTABLE):
            return _("This isn’t a normal file.")
        if os.path.islink(self.path) or not os.path.isfile(self.path):
            return _("This isn’t a normal file.")
        value = run_git(
            self.root, "check-attr", "-z", "filter", "--", self.name,
        ).split(b"\0")[2]
        if value not in (b"unspecified", b"unset", b""):
            # What's in the repository is something else, such as a reference
            # to a file on a server
            return _(
                "This file goes through the filter “{name}” on its way into "
                "the repository. So there’s only all or nothing.").format(
                    name=value.decode("utf-8", "replace"))
        return ""

    def _read_entry(self) -> Optional[Entry]:
        output = run_git(
            self.root, "ls-files", "-s", "-z", "--", self._literal_name)
        entries = [line.partition(b"\t")[0].split()
                   for line in output.split(b"\0") if line]
        if any(stage != b"0" for _mode, _blob, stage in entries):
            raise StagingError(
                _("There’s still a conflict in this file. Solve it first."))
        for mode, blob, _stage in entries:
            return Entry(mode.decode(), blob.decode())
        return None

    @property
    def _literal_name(self) -> str:
        # The name itself may look like a pattern
        return ":(top,literal)" + self.name

    def load(self) -> bytes:
        """Get what's staged now. If there's nothing, that's empty."""
        self.entry = self._read_entry()
        content = self._read_blob(self.entry.blob) if self.entry else b""
        self.is_empty = not content
        return content

    def load_commit(self) -> Optional[bytes]:
        """Get the file from the last commit, or None if it wasn't there"""
        self.commit_entry = self._read_commit_entry()
        if self.commit_entry:
            return self._read_blob(self.commit_entry.blob)
        return None

    def _read_commit_entry(self) -> Optional[Entry]:
        output = run_git(
            self.root, "ls-tree", "-z", "HEAD", "--", self._literal_name,
            # There may be no commit at all
            ok_codes=(0, 128))
        for line in output.split(b"\0"):
            if line:
                mode, kind, blob = line.partition(b"\t")[0].split()
                if kind == b"blob":
                    return Entry(mode.decode(), blob.decode())
        return None

    def _read_blob(self, blob: str) -> bytes:
        return run_git(self.root, "cat-file", "blob", blob)

    def is_current(
        self, *, with_index: bool = True, with_commit: bool = False,
    ) -> bool:
        """Whether nobody else has changed something in the meantime"""
        return (
            (not with_index or self._read_entry() == self.entry) and
            (not with_commit
             or self._read_commit_entry() == self.commit_entry))

    def save(self, content: bytes, *, is_file: bool = False) -> bytes:
        """Put something into the staging area

        :param is_file: Whether this has the format of the file. Git may use
            other line endings in the repository.
        :returns: What's in the staging area now
        """
        if not content and self._is_new():
            # Everything has been taken back. That's different from adding
            # an empty file.
            run_git(
                self.root, "update-index", "--force-remove", "--", self.name)
            self.entry, self.is_empty = self._read_entry(), True
            return b""

        args = ["hash-object", "-w", "--stdin"]
        if is_file:
            args += ["--path", self.name]
        blob = run_git(self.root, *args, stdin=content).decode().strip()
        entry = Entry(self.entry.mode if self.entry else self._get_mode(), blob)
        run_git(
            self.root, "update-index", "-z", "--index-info",
            stdin=f"{entry.mode} {entry.blob} 0\t".encode() + (
                os.fsencode(self.name) + b"\0"))
        if self._read_entry() != entry:
            # This never happens, but the user has to be able to rely on it
            raise StagingError(_("Git hasn’t taken the new version."))
        self.entry = entry
        content = self._read_blob(entry.blob)
        self.is_empty = not content
        return content

    def _is_new(self) -> bool:
        """Whether the file isn't empty, and not in the last commit"""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return False
        return size > 0 and not self._read_commit_entry()

    def _get_mode(self) -> str:
        try:
            is_executable = os.stat(self.path).st_mode & stat.S_IXUSR
        except OSError:
            # It has been deleted in the meantime
            is_executable = False
        return EXECUTABLE if is_executable else REGULAR


def find_staged_files(root: str) -> List[Tuple[str, str]]:
    """Get the names of all files that the next commit changes

    :returns: The kind of change, such as "M", and the name
    """
    output = run_git(
        root, "diff", "--cached", "--name-status", "--no-renames", "-z")
    fields = [os.fsdecode(field) for field in output.split(b"\0")[:-1]]
    return list(zip(fields[::2], fields[1::2]))


def is_about_staged(
    root: str, paths: Sequence[str], staged: Sequence[str],
) -> bool:
    """Guess if somebody who wants to commit files means what's staged

    That's so if a part of a file is staged, and if there's nothing else.

    :param paths: Full paths of files and folders
    :param staged: The names of all staged files
    """
    output = run_git(root, "diff", "--name-only", "-z")
    unstaged = [os.fsdecode(name) for name in output.split(b"\0")[:-1]]
    prefixes = [
        "" if name == "." else name + "/" for name in (
            os.path.relpath(path, root) for path in paths)]

    def select(names: Sequence[str]) -> Set[str]:
        return {name for name in names if any(
            (name + "/").startswith(prefix) for prefix in prefixes)}

    mine, others = select(staged), select(unstaged)
    return bool(mine & others or mine and not others)


def commit(root: str, message: str) -> str:
    """Commit what's staged, and nothing else

    :returns: What Git says about it
    """
    output = run_git(
        root, "commit", "--file=-", "--cleanup=whitespace",
        stdin=message.encode())
    return output.decode("utf-8", "replace").strip()
