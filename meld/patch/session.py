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

"""Work out what a patch would do to a folder, without doing it

A `PatchSession` reads the files that a patch is about and computes what they
would look like. It never writes to the user's files; that's the business of
`meld.safewrite`, and only happens on request.
"""

import enum
import itertools
import os
import stat
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

from meld.patch.applier import Outcome, apply_binary, apply_hunks, is_blob
from meld.patch.locator import Location, Locator, split_name
from meld.patch.matcher import Fit, PlacedHunk
from meld.patch.parser import FilePatch, PatchError, PatchSet, parse_patch

SYMLINK = 0o120000
SUBMODULE = 0o160000


class Status(enum.Enum):
    """What needs to happen with a file"""

    #: Everything fits, and can be applied
    READY = "ready"
    #: The file already is as the patch wants it
    APPLIED = "applied"
    #: Someone has to have a look
    REVIEW = "review"
    #: The file doesn't exist
    MISSING = "missing"
    #: The patch has something in it that we can't deal with
    UNSUPPORTED = "unsupported"


#: From harmless to serious, for files that are changed more than once
SEVERITY = [
    Status.APPLIED, Status.READY, Status.REVIEW, Status.MISSING,
    Status.UNSUPPORTED,
]


@dataclass
class FileChange:
    """What a patch does to one file in the folder"""

    #: Path relative to the folder, and the full path
    path: str
    full_path: str
    #: One of "modify", "add", "delete", "rename", "copy" and "mode"
    kind: str
    status: Status
    #: Path of the file that this one is a renamed version or a copy of
    source: Optional[str] = None
    #: Contents as they are now; None if there is no such file
    before: Optional[bytes] = None
    #: Contents after applying whatever certainly fits; None to delete it
    after: Optional[bytes] = None
    #: Contents with everything at its most likely place, for `REVIEW`
    proposed: Optional[bytes] = None
    #: What the patch would like to find, for `REVIEW`
    expected: Optional[bytes] = None
    #: Whether to make the file executable or not; None to leave it alone
    executable: Optional[bool] = None
    hunks: List[PlacedHunk] = field(default_factory=list)
    reason: str = ""
    #: The real path, if a symbolic link leads out of the folder
    outside: Optional[str] = None

    @property
    def is_changed(self) -> bool:
        """Whether there's any difference to look at"""
        return self.before != self.after or self.proposed is not None

    def count(self, *fits: Fit) -> int:
        return sum(1 for hunk in self.hunks if hunk.fit in fits)

    @property
    def patched(self) -> Optional[bytes]:
        """The contents to show as the patched version"""
        return self.after if self.proposed is None else self.proposed


class _File:
    """The state of a file while going through the patch"""

    def __init__(
        self, folder: str, path: str, *, is_usable: bool = True,
        content: Optional[bytes] = None,
    ):
        self.path = path
        self.full_path = os.path.join(folder, path)
        if content is not None:
            self.before: Optional[bytes] = content
        else:
            self.before = self._read() if is_usable else None
        self.after = self.before
        #: Contents before the current commit, if the patch has several
        self.previous = self.before
        self.was_executable = self.executable = self._is_executable()
        #: Contents including doubtful changes, once there are any
        self.proposed: Optional[bytes] = None
        self.expected: Optional[bytes] = None
        self.kind = ""
        self.source: Optional[str] = None
        self.status: Optional[Status] = None
        self.reason = ""
        self.hunks: List[PlacedHunk] = []
        self.changes = 0

    def _read(self) -> Optional[bytes]:
        try:
            with open(self.full_path, "rb") as f:
                return f.read()
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return None

    def _is_executable(self) -> bool:
        try:
            return bool(os.stat(self.full_path).st_mode & stat.S_IXUSR)
        except OSError:
            return False

    def note(self, kind: str, status: Status, reason: str = "") -> None:
        """Record what an entry of the patch means for this file"""
        self.changes += 1
        self.kind = kind if not self.kind or self.kind == kind else "modify"
        if self.status is None or (
                SEVERITY.index(status) > SEVERITY.index(self.status)):
            self.status = status
            self.reason = reason


class PatchSession:
    """The effects of a patch on a folder"""

    def __init__(
        self, data: bytes, target: str, *, is_default: bool = False,
        strip: Optional[int] = None, reverse: bool = False,
        content: Optional[bytes] = None,
    ):
        """
        :param data: Contents of the patch file
        :param target: The folder that the patch is for, or a single file
        :param is_default: Whether the user hasn't chosen this folder
        :param strip: How many leading folders to strip off the names in the
            patch, which then have to be relative to exactly this folder, as
            for `patch -p`. If None, find the best location.
        :param reverse: Undo the patch instead of applying it
        :param content: What's in the single file, if that's not what is on the
            disk. There may not even be such a file.
        :raises PatchError: if there's nothing to work with
        """
        patches = parse_patch(data)
        if reverse:
            patches = patches.reversed()
        self.message = patches.message
        self.notes = list(patches.notes)
        target = os.path.abspath(target)
        self.single_file: Optional[str] = None
        self._content = content
        #: Number of other files in the patch
        self.num_ignored = 0
        if content is None and os.path.isdir(target):
            folder = target
        else:
            folder, self.single_file = os.path.split(target)
            patches = self._only_for(target, patches)
        self.patches = patches
        if self.single_file:
            self.location = Location(folder, strip or 0)
        elif strip is not None:
            self.location = Location(folder, strip)
        else:
            self.location = Locator(patches, folder).find_location(
                is_default=is_default)
        self.folder = self.location.folder
        self._files: Dict[str, _File] = {}
        self._finished: Set[str] = set()
        self.changes: List[FileChange] = []

    def _only_for(self, target: str, patches: PatchSet) -> PatchSet:
        """Pick what's for a certain file, if a patch has several

        The best choice is the one that shares most of its path. If even the
        name of the file is another one, then the contents have to fit.
        """
        groups: Dict[Tuple[bytes, ...], List[FilePatch]] = {}
        for patch in patches.files:
            groups.setdefault(tuple(patch.names), []).append(patch)
        if len(groups) <= 1:
            return patches
        wanted = split_name(os.fsencode(target))[::-1]

        def count_common(names: Sequence[bytes]) -> int:
            return max((
                sum(1 for _ in itertools.takewhile(
                    lambda pair: pair[0] == pair[1],
                    zip(wanted, split_name(name)[::-1])))
                for name in names), default=0)
        common = {names: count_common(names) for names in groups}
        most = max(common.values())
        name = os.path.basename(target)
        best = [names for names in groups if common[names] == most]
        if not most or len(best) > 1:
            fitting = [
                names for names in best if self._fits(target, groups[names])]
            if not most and not fitting:
                raise PatchError(
                    f"The patch is for several files. None is called {name}, "
                    "and none of the changes fit there.")
            best = fitting or best
        if len(best) > 1:
            raise PatchError(
                f"The patch is for several files called {name}. Choose their "
                "folder instead." if most else
                "The patch is for several files, and it isn’t clear which one "
                f"{name} is.")
        files = groups[best[0]]
        self.num_ignored = len(groups) - 1
        self.notes.append(
            "Ignoring the changes to another file." if self.num_ignored == 1
            else f"Ignoring the changes to {self.num_ignored} other files.")
        return PatchSet(files, patches.message, patches.notes)

    def _fits(self, target: str, files: Sequence[FilePatch]) -> bool:
        """Whether changes fit into a file without any doubt"""
        content = self._content
        if content is None:
            content = _File(*os.path.split(target)).before
        for patch in files:
            if content is None or not patch.hunks:
                return False
            outcome = apply_hunks(content, patch)
            if not outcome.is_certain:
                return False
            content = outcome.after
        return True

    # Going through the patch

    def run(self) -> Iterator[str]:
        """Work out the effects of the patch, one file at a time

        This is a generator, so that a user interface can stay responsive.
        It yields the name of the file that's up next.
        """
        self._files = {}
        self.changes = []
        self._finished = self._find_finished()
        commit = None
        for patch in self.patches.files:
            if patch.commit != commit:
                commit = patch.commit
                for file in self._files.values():
                    file.previous = file.after
            name = (patch.names or [b""])[-1]
            yield os.fsdecode(name)
            self._run_one(patch)
        changes = [
            self._summarize(file) for file in self._files.values()
            if file.status is not None]
        # A patch may have several commits, and undo what it does later on
        self.changes = sorted((
            change for change in changes
            if change.status is not Status.READY or change.before is not None
            or change.after is not None), key=lambda change: change.path)

    def run_all(self) -> List[FileChange]:
        for _name in self.run():
            pass
        return self.changes

    def _find_finished(self) -> Set[str]:
        """Find files that already are what the patch turns them into

        Git patches tell the hash of the result. This matters if a patch has
        several commits: later ones can hide what earlier ones have done.
        """
        #: Hash of the final contents; None if the file should be gone
        results: Dict[str, Optional[bytes]] = {}
        #: Files that depend on each other, because of renames and copies
        groups: Dict[str, Set[str]] = {}
        for patch in self.patches.files:
            old = self.single_file or self.location.resolve(patch.old_name)
            new = self.single_file or self.location.resolve(patch.new_name)
            blob = patch.new_blob
            if not blob and old and not patch.hunks and not patch.binary:
                # Without any changes, there's no hash either
                blob = results.get(old)
            if old and patch.kind in ("delete", "rename"):
                results[old] = None
            if new and patch.kind != "delete":
                results[new] = blob or b""
            group = set[str]().union(
                *(groups.get(path, {path}) for path in (old, new) if path))
            groups.update({path: group for path in group})

        def is_finished(path: str) -> bool:
            content = self._file(path).before
            blob = results[path]
            if blob is None:
                return content is None
            return content is not None and is_blob(content, blob)

        finished = {path for path in results if is_finished(path)}
        return {path for path in finished if groups[path] <= finished}

    def _file(self, path: str) -> _File:
        if path not in self._files:
            self._files[path] = _File(
                self.folder, path,
                content=self._content if path == self.single_file else None)
        return self._files[path]

    def _find(self, patch: FilePatch) -> Optional[str]:
        """Find the file for a patch, as it is after what came before it"""
        if self.single_file:
            return self.single_file
        for name in reversed(patch.names):
            path = self.location.resolve(name)
            if path in self._files and self._files[path].after is not None:
                return path
        path = self.location.find(patch)
        if path in self._files and self._files[path].after is None:
            return None
        return path

    def _run_one(self, patch: FilePatch) -> None:
        found = self._find(patch)
        source = self.single_file or self.location.resolve(patch.old_name)
        target = self.single_file or self.location.resolve(patch.new_name)
        path = found or target or source
        if path is None:
            names = " → ".join(
                name.decode("utf-8", "replace") for name in patch.names)
            self._note_unusable(patch.kind, names or "?", (
                "this name doesn’t work in this folder" if names else
                "the patch doesn’t say which file this is for"))
            return
        if os.path.isdir(os.path.join(self.folder, path)):
            self._note_unusable(
                patch.kind, path, "there is a folder of this name")
        elif {source, target} - {None} <= self._finished:
            self._note_finished(patch, source, target)
        elif patch.combined:
            self._file(path).note(
                "modify", Status.UNSUPPORTED,
                "this is a merge commit, which has a format of its own")
        elif SYMLINK in (patch.old_mode, patch.new_mode):
            self._file(path).note(
                patch.kind, Status.UNSUPPORTED,
                "this is about a symbolic link, not about a file")
        elif SUBMODULE in (patch.old_mode, patch.new_mode):
            self._file(path).note(
                patch.kind, Status.UNSUPPORTED, "this is a Git submodule")
        elif patch.kind in ("rename", "copy") and source and target:
            self._run_rename(patch, source, target)
        elif patch.kind == "add" or self._is_implicit_addition(patch, found):
            self._run_addition(patch, target or path)
        elif found is None:
            self._run_without_file(patch, path)
        elif patch.kind == "delete":
            self._run_deletion(patch, found)
        else:
            self._run_modification(patch, found)

    def _note_finished(
        self, patch: FilePatch, source: Optional[str], target: Optional[str],
    ) -> None:
        if patch.kind in ("rename", "delete") and source:
            old = self._file(source)
            old.source = target if patch.kind == "rename" else None
            old.note("delete", Status.APPLIED)
        if patch.kind != "delete" and target:
            new = self._file(target)
            if patch.kind in ("rename", "copy"):
                new.source = source
            self._change_mode(new, patch)
            changed = new.executable != new.was_executable
            new.note(
                "mode" if changed else patch.kind,
                Status.READY if changed else Status.APPLIED)

    def _note_unusable(self, kind: str, path: str, reason: str) -> None:
        file = _File(self.folder, path, is_usable=False)
        file.note(kind, Status.UNSUPPORTED, reason)
        self._files.setdefault(f"\0{path}", file)

    @staticmethod
    def _is_implicit_addition(patch: FilePatch, found: Optional[str]) -> bool:
        """Whether plain `diff` output describes a new file

        That looks the same as an insertion into an empty file.
        """
        return (
            found is None and patch.kind == "modify" and
            len(patch.hunks) == 1 and not patch.hunks[0].old and
            patch.hunks[0].old_start == 0)

    def _run_without_file(self, patch: FilePatch, path: str) -> None:
        file = self._file(path)
        if patch.kind == "delete":
            file.note("delete", Status.APPLIED)
        else:
            file.note(patch.kind, Status.MISSING, "there is no such file")

    def _run_modification(self, patch: FilePatch, path: str) -> None:
        file = self._file(path)
        assert file.after is not None
        self._change_mode(file, patch)
        if patch.binary is not None or patch.content_missing:
            self._run_binary(file, patch)
            return
        if not patch.hunks:
            changed = file.executable != file.was_executable
            file.note("mode", Status.READY if changed else Status.APPLIED)
            return
        self._change_contents(file, patch, "modify")

    def _change_contents(
        self, file: _File, patch: FilePatch, kind: str,
    ) -> None:
        assert file.after is not None
        outcome = apply_hunks(file.after, patch)
        proposed = outcome
        if file.proposed is not None:
            # An earlier part of the patch was doubtful already
            proposed = apply_hunks(file.proposed, patch)
        if outcome.is_certain and proposed.is_certain:
            done = all(hunk.fit is Fit.APPLIED for hunk in outcome.hunks)
            unchanged = kind == "modify" and (
                file.executable == file.was_executable)
            file.note(kind, (
                Status.APPLIED if done and unchanged else Status.READY))
        else:
            doubtful = [h for h in proposed.hunks if not h.fit.is_certain]
            reason = doubtful[0].reason if doubtful else ""
            file.note(kind, Status.REVIEW, reason)
        if not proposed.is_certain or file.proposed is not None:
            file.proposed = _best_version(proposed)
            # With several changes to a file, there is no single version
            # that the patch is based on
            file.expected = proposed.expected if file.changes == 1 else None
        file.after = outcome.after
        file.hunks += proposed.hunks

    def _run_binary(self, file: _File, patch: FilePatch) -> None:
        assert file.after is not None
        if is_blob(file.after, patch.new_blob):
            file.note("modify", Status.APPLIED)
        elif patch.content_missing:
            file.note(
                "modify", Status.UNSUPPORTED,
                "the patch doesn’t include the contents of this binary file")
        else:
            content = apply_binary(file.after, patch)
            if content is None:
                file.note(
                    "modify", Status.UNSUPPORTED,
                    "the patch is for another version of this binary file")
            else:
                file.after = content
                file.note("modify", Status.READY)

    def _run_addition(self, patch: FilePatch, path: str) -> None:
        file = self._file(path)
        if patch.content_missing:
            done = file.after is not None and is_blob(file.after, patch.new_blob)
            file.note(
                "add", Status.APPLIED if done else Status.UNSUPPORTED,
                "" if done else
                "the patch doesn’t include the contents of this binary file")
            return
        if patch.binary is not None:
            content = apply_binary(None, patch)
            if content is None:
                file.note(
                    "add", Status.UNSUPPORTED, "the binary data is damaged")
                return
        else:
            content = b"".join(
                text for hunk in patch.hunks for text in hunk.new)
        if file.after is None:
            file.after = content
            file.executable = bool((patch.new_mode or 0) & stat.S_IXUSR)
            file.note("add", Status.READY)
        elif file.after == content:
            file.note("add", Status.APPLIED)
        else:
            file.proposed = content
            file.note(
                "add", Status.REVIEW,
                "there already is a different file of this name")

    def _run_deletion(self, patch: FilePatch, path: str) -> None:
        file = self._file(path)
        expected = b"".join(text for hunk in patch.hunks for text in hunk.old)
        if patch.binary is not None or patch.content_missing:
            same = is_blob(file.after or b"", patch.old_blob)
        else:
            same = file.after == expected
        if same:
            file.after = None
            file.note("delete", Status.READY)
        else:
            file.expected = expected if patch.hunks else None
            file.note(
                "delete", Status.REVIEW,
                "the patch deletes this file, but yours is different")

    def _run_rename(self, patch: FilePatch, source: str, target: str) -> None:
        old, new = self._file(source), self._file(target)
        # The file may also be changed by the same commit, but what gets
        # renamed or copied is how it was before
        original = old.previous
        is_kept = patch.kind == "copy" or old.after is not old.previous
        new.source = source
        if original is None:
            if new.after is None:
                new.note(patch.kind, Status.MISSING, f"there is no {source}")
            elif patch.hunks or patch.binary is not None:
                # It already has the new name
                self._run_modification(patch, target)
            else:
                new.note(patch.kind, Status.APPLIED)
            return
        if new.after is not None:
            if patch.hunks:
                wanted = apply_hunks(original, patch)
                is_done = wanted.is_certain and wanted.after == new.after
            else:
                is_done = original == new.after and patch.binary is None
            if not is_done:
                new.note(patch.kind, Status.REVIEW, (
                    f"both {source} and {target} exist"))
                return
            new.note(patch.kind, Status.APPLIED)
        else:
            new.after = original
            new.proposed = old.proposed
            new.executable = old.executable
            self._change_mode(new, patch)
            if patch.binary is not None:
                new.after = apply_binary(original, patch)
                if new.after is None:
                    new.note(
                        patch.kind, Status.UNSUPPORTED,
                        "the patch is for another version of this binary file")
                    return
                new.note(patch.kind, Status.READY)
            elif patch.hunks:
                self._change_contents(new, patch, patch.kind)
            else:
                new.note(patch.kind, Status.READY)
        if not is_kept and new.status in (Status.READY, Status.APPLIED):
            old.after = None
            old.source = target
            old.note("delete", Status.READY)

    @staticmethod
    def _change_mode(file: _File, patch: FilePatch) -> None:
        # Git writes the mode even if it doesn't change it
        if patch.new_mode is not None and patch.new_mode != patch.old_mode:
            file.executable = bool(patch.new_mode & stat.S_IXUSR)

    # Results

    def _summarize(self, file: _File) -> FileChange:
        assert file.status is not None
        outside = None
        if file.before is not None or os.path.lexists(file.full_path):
            real = os.path.realpath(file.full_path)
            top = os.path.realpath(self.folder)
            if not real.startswith(top.rstrip(os.sep) + os.sep):
                outside = real
        executable = None
        if file.after is not None and file.executable != file.was_executable:
            executable = file.executable
        status = file.status
        if status is Status.READY and file.before == file.after and (
                executable is None):
            status = Status.APPLIED
        return FileChange(
            path=file.path, full_path=file.full_path, kind=file.kind,
            status=status, source=file.source, before=file.before,
            after=file.after, proposed=file.proposed, expected=file.expected,
            executable=executable, hunks=file.hunks, reason=file.reason,
            outside=outside)

    @property
    def patch_command(self) -> str:
        """The command that does roughly the same without Meld"""
        folder = self.folder.replace("'", "'\\''")
        return f"patch -p{self.location.strip} -d '{folder}'"


def _best_version(outcome: Outcome) -> bytes:
    return outcome.after if outcome.proposed is None else outcome.proposed
