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

"""Change files without ever losing their previous contents

There are three rules:

* Before a file is overwritten or deleted, a copy of it goes to the trash.
  If that fails, so does the whole operation. The exception is `save()`.
* A file is replaced in a single step. Whatever happens, be it a full disk or
  a power failure, there is either the old version or the new one.
* When changing several files, either all of them change or none.

Symbolic links stay in place; it's the file that they lead to that changes.
"""

import contextlib
import datetime
import errno
import filecmp
import os
import shutil
import stat
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from typing import BinaryIO, Dict, List, Optional, Sequence

#: Longest name in the trash that leaves room for what gets added to it
MAX_NAME = 230


class WriteError(Exception):
    """Nothing was changed, because of the given problems"""

    def __init__(self, problems: Dict[str, str], not_restored: Sequence[str] = ()):
        self.problems = problems
        #: Files that did get changed, and couldn't be changed back
        self.not_restored = list(not_restored)
        super().__init__("; ".join(f"{p}: {r}" for p, r in problems.items()))


# The trash


def copy_to_trash(path: str) -> str:
    """Put a copy of a file into the user's trash and return the copy's path

    This follows the freedesktop.org trash specification, so file managers
    list the copy together with the place that it came from. Gio could only
    move the file there, which would leave a moment without the file.
    """
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share")
    trash = os.path.join(data_home, "Trash")
    for name in ("files", "info"):
        os.makedirs(os.path.join(trash, name), mode=0o700, exist_ok=True)

    original = os.path.abspath(path)
    info = "[Trash Info]\nPath={}\nDeletionDate={}\n".format(
        urllib.parse.quote(os.fsencode(original)),
        datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    stem, extension = os.path.splitext(os.path.basename(original))
    while len(os.fsencode(stem + extension)) > MAX_NAME:
        stem, extension = stem[:-1], extension[:20]
    number = 1
    while True:
        name = f"{stem}{f'.{number}' if number > 1 else ''}{extension}"
        number += 1
        info_path = os.path.join(trash, "info", name + ".trashinfo")
        target = os.path.join(trash, "files", name)
        if os.path.lexists(target):
            continue
        try:
            # Creating this file is how names in the trash get reserved
            fd = os.open(info_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        break
    try:
        with os.fdopen(fd, "w") as f:
            f.write(info)
        shutil.copyfile(original, target)
        with contextlib.suppress(OSError):
            shutil.copystat(original, target)
        _sync(target)
    except BaseException:
        remove_from_trash(target)
        raise
    return target


def remove_from_trash(path: str) -> None:
    """Remove a copy that `copy_to_trash` made, for when it isn't needed"""
    folder, name = os.path.split(path)
    info = os.path.join(os.path.dirname(folder), "info", name + ".trashinfo")
    for leftover in (path, info):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(leftover)


# Changing a single file


def _sync(path: str) -> None:
    """Make sure that a file or folder has reached the disk"""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as err:
        # Some network file systems can't do this for folders
        if err.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _sync_folder(path: str) -> None:
    """Try to make sure that new names of files have reached the disk

    This comes last, when it's too late to say that something has failed.
    """
    with contextlib.suppress(OSError):
        _sync(path)


def _read(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def _prepare(
    target: str, content: Optional[bytes] = None, *,
    source: str = "", model: Optional[str] = None,
) -> str:
    """Write new contents to a temporary file next to the target

    The contents are either given directly or come from the file `source`.
    The temporary file gets the permissions of another file, `model`.
    """
    folder, name = os.path.split(target)
    fd, path = tempfile.mkstemp(prefix=f".{name[:50]}.", suffix=".new", dir=folder)
    try:
        if content is None:
            os.close(fd)
            shutil.copyfile(source, path)
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
        _sync(path)
        if model:
            with contextlib.suppress(OSError):
                shutil.copystat(model, path)
            with contextlib.suppress(OSError):
                # Not all file systems have permissions
                os.chmod(path, stat.S_IMODE(os.stat(model).st_mode))
            os.utime(path)
        else:
            os.chmod(path, 0o666 & ~_umask())
    except BaseException:
        os.unlink(path)
        raise
    return path


def _umask() -> int:
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def _move_into_place(prepared: str, target: str, *, replace: bool) -> None:
    """Turn a temporary file into the real one

    :param replace: Whether there is a file that this should replace. If not,
        then never overwrite anything.
    """
    if not replace:
        try:
            # In contrast to renaming, this fails if the target exists
            os.link(prepared, target)
        except FileExistsError:
            raise
        except OSError:
            # There are file systems without hard links
            if os.path.lexists(target):
                raise FileExistsError(errno.EEXIST, "File exists", target)
            os.rename(prepared, target)
        else:
            os.unlink(prepared)
    elif not _rename(prepared, target):
        mode = stat.S_IMODE(os.stat(prepared).st_mode)
        if (mode ^ stat.S_IMODE(os.stat(target).st_mode)) & 0o777:
            os.chmod(target, mode)
        with open(prepared, "rb") as f:
            _overwrite(f.read(), target)
        os.unlink(prepared)
    _sync_folder(os.path.dirname(target))


def _rename(prepared: str, target: str) -> bool:
    """Replace a file by renaming another one, if that's a good idea"""
    if not _can_rename(prepared, target):
        return False
    try:
        os.replace(prepared, target)
    except OSError:
        # For example because the target is mounted from somewhere else
        return False
    return True


def _can_rename(prepared: str, target: str) -> bool:
    """Whether renaming a file to the target only changes the contents"""
    old, new = os.stat(target), os.stat(prepared)
    if old.st_nlink > 1:
        # The file has other names, which would keep the old contents
        return False
    if (old.st_uid, old.st_gid) != (new.st_uid, new.st_gid):
        # The file belongs to someone else, and that has to stay like this
        try:
            os.chown(prepared, old.st_uid, old.st_gid)
        except OSError:
            return False
    return True


def _overwrite(content: bytes, target: str) -> None:
    """Write new contents into an existing file, or leave it as it was"""
    with open(target, "r+b", buffering=0) as f:
        previous = f.read()
        try:
            _write_all(f, content)
        except BaseException:
            # This can't run out of space, since the file didn't get smaller
            _write_all(f, previous)
            raise


def _write_all(f: BinaryIO, content: bytes) -> None:
    f.seek(0)
    view = memoryview(content)
    while view:
        view = view[f.write(view):]
    f.truncate(len(content))
    os.fsync(f.fileno())


def replace_file(source: str, target: str) -> None:
    """Copy a file, with the previous version of the target going to the trash

    If the target is a symbolic link, then this changes the file that the
    link leads to.
    """
    real = os.path.realpath(target)
    if os.path.isdir(real):
        raise IsADirectoryError(errno.EISDIR, "Is a directory", target)
    if not os.path.lexists(real):
        # There's nothing to lose
        try:
            shutil.copyfile(source, real)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(real)
            raise
        return
    if filecmp.cmp(source, real, shallow=False):
        return
    prepared = _prepare(real, source=source, model=real)
    trashed = None
    try:
        trashed = copy_to_trash(real)
        _move_into_place(prepared, real, replace=True)
    except BaseException:
        if trashed:
            remove_from_trash(trashed)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(prepared)
        raise


def replace_by_link(destination: str, path: str) -> None:
    """Create a symbolic link, with whatever file was there going to the trash

    There's no copy if that was a symbolic link, too, since the file that it
    leads to is still there.
    """
    if os.path.isdir(path) and not os.path.islink(path):
        raise IsADirectoryError(errno.EISDIR, "Is a directory", path)
    if os.path.lexists(path) and not os.path.islink(path):
        copy_to_trash(path)
    # The link needs a name that nothing else has for a moment
    folder = tempfile.mkdtemp(prefix=".link.", dir=os.path.dirname(path))
    try:
        link = os.path.join(folder, "link")
        os.symlink(destination, link)
        os.replace(link, path)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def save(path: str, content: bytes) -> None:
    """Save a file from an editor

    Nothing stays behind in the trash, because the user has just seen what
    gets replaced. Still, there's always a complete version on the disk.

    :raises OSError: if that isn't possible. Then the file is as it was.
    :raises WriteError: if the file could be damaged. Then the previous
        version is in the trash.
    """
    real = os.path.realpath(path)
    if not os.path.lexists(real):
        if not os.path.isdir(os.path.dirname(real)):
            # Creating the folder could be the wrong thing to do: maybe it's
            # on a drive that isn't connected
            raise FileNotFoundError(
                errno.ENOENT, "The folder of this file doesn’t exist")
        try:
            Transaction([FileEdit(real, None, content)]).run()
        except WriteError as err:
            raise OSError(errno.EIO, "; ".join(err.problems.values())) from err
        return
    if not os.path.isfile(real):
        raise OSError(errno.EINVAL, "This isn’t a regular file")
    if not os.access(real, os.W_OK):
        raise PermissionError(errno.EACCES, "This file is read-only")

    prepared = trashed = ""
    try:
        with contextlib.suppress(PermissionError):
            # If the folder is read-only, there may still be another way
            prepared = _prepare(real, content, model=real)
        if prepared and _rename(prepared, real):
            _sync_folder(os.path.dirname(real))
            return
        trashed = copy_to_trash(real)
        _overwrite(content, real)
    except OSError as err:
        if trashed and _read(trashed) != _read(real):
            trashed = ""
            raise WriteError(
                {path: err.strerror or str(err)}, not_restored=[path]) from err
        raise
    finally:
        if prepared:
            with contextlib.suppress(OSError):
                os.unlink(prepared)
        if trashed:
            with contextlib.suppress(OSError):
                remove_from_trash(trashed)


# Changing several files at once


@dataclass
class FileEdit:
    """What should happen to a file"""

    path: str
    #: What the file has to contain now; None if there must not be a file
    before: Optional[bytes]
    #: What it should contain; None to delete it
    after: Optional[bytes]
    #: Whether it should be executable; None if that shouldn't change
    executable: Optional[bool] = None


@dataclass
class _Step:
    edit: FileEdit
    #: The file that really changes, if the path has symbolic links in it
    real: str
    mode: Optional[int] = None
    prepared: Optional[str] = None
    trashed: Optional[str] = None


@dataclass
class Transaction:
    """A set of changes that happen together or not at all, and undo for it"""

    edits: Sequence[FileEdit]
    _done: List[_Step] = field(default_factory=list)
    _new_folders: List[str] = field(default_factory=list)

    @property
    def is_done(self) -> bool:
        return bool(self._done)

    def check(self) -> Dict[str, str]:
        """Find reasons why this can't work, by path"""
        problems = {}
        known: Dict[str, FileEdit] = {}
        for edit in self.edits:
            problem = self._find_problem(edit)
            # Symbolic links can make different paths lead to the same file
            other = known.setdefault(os.path.realpath(edit.path), edit)
            if other is not edit:
                problem = f"this is the same file as {other.path}"
            if problem:
                problems[edit.path] = problem
        return problems

    @staticmethod
    def _find_problem(edit: FileEdit) -> str:
        try:
            now = _read(edit.path)
        except OSError as err:
            return err.strerror or str(err)
        if edit.before is None:
            if now is not None or os.path.lexists(edit.path):
                return "this file exists by now"
            return ""
        if now is None:
            return "this file is gone"
        if now != edit.before:
            return "this file has changed in the meantime"
        if edit.after is None:
            if os.path.islink(edit.path):
                return "this is a symbolic link"
            if not os.access(os.path.dirname(edit.path), os.W_OK):
                return "its folder is read-only"
            return ""
        if not os.access(edit.path, os.W_OK):
            return "this file is read-only"
        return ""

    def run(self) -> None:
        """Make the changes

        :raises WriteError: if that isn't possible. Then nothing has changed.
        """
        problems = self.check()
        if problems:
            raise WriteError(problems)
        steps: List[_Step] = []
        started: List[_Step] = []
        path = ""
        try:
            # First do everything that can go wrong without consequences
            for edit in self.edits:
                path = edit.path
                step = _Step(edit, os.path.realpath(edit.path))
                steps.append(step)
                self._prepare_step(step)
            for step in steps:
                path = step.edit.path
                if step.edit.before is not None:
                    try:
                        step.trashed = copy_to_trash(step.real)
                    except OSError as err:
                        raise WriteError({path: (
                            "can’t put a copy of this file into the trash "
                            f"({err.strerror or err})")}) from err
            for step in steps:
                path = step.edit.path
                problem = self._find_problem(step.edit)
                if problem:
                    raise WriteError({path: problem})
                started.append(step)
                self._finish_step(step)
        except (OSError, WriteError) as err:
            not_restored = [
                step.edit.path for step in reversed(started)
                if self._revert_step(step)]
            self._clean_up(steps, not_restored)
            if isinstance(err, WriteError):
                raise WriteError(err.problems, not_restored) from err
            raise WriteError(
                {path: err.strerror or str(err)}, not_restored) from err
        self._done = steps

    def _prepare_step(self, step: _Step) -> None:
        edit = step.edit
        if edit.before is not None:
            step.mode = stat.S_IMODE(os.stat(step.real).st_mode)
        if edit.after is None:
            return
        folder = os.path.dirname(step.real)
        missing = []
        while not os.path.isdir(folder):
            missing.append(folder)
            folder = os.path.dirname(folder)
        for folder in reversed(missing):
            os.mkdir(folder)
            self._new_folders.append(folder)
        step.prepared = _prepare(
            step.real, edit.after,
            model=step.real if edit.before is not None else None)
        if edit.executable is not None:
            _set_executable(step.prepared, edit.executable)

    @staticmethod
    def _finish_step(step: _Step) -> None:
        if step.prepared is None:
            os.unlink(step.edit.path)
            _sync_folder(os.path.dirname(step.edit.path))
        else:
            _move_into_place(
                step.prepared, step.real, replace=step.edit.before is not None)
            step.prepared = None

    @staticmethod
    def _revert_step(step: _Step) -> str:
        """Restore the state before a step, and return a problem, if any"""
        edit = step.edit
        try:
            now = _read(step.real)
            if now == edit.before and now != edit.after:
                # Either this step has failed, or someone else was faster
                return ""
            if now != edit.after:
                return "this file has changed since"
            if edit.before is None:
                os.unlink(step.real)
                return ""
            prepared = _prepare(
                step.real, edit.before,
                model=step.real if edit.after is not None else None)
            if step.mode is not None:
                os.chmod(prepared, step.mode)
            _move_into_place(
                prepared, step.real, replace=edit.after is not None)
        except OSError as err:
            return err.strerror or str(err)
        return ""

    def _clean_up(
        self, steps: Sequence[_Step], not_restored: Sequence[str],
    ) -> None:
        for step in steps:
            if step.prepared:
                with contextlib.suppress(OSError):
                    os.unlink(step.prepared)
            if step.trashed and step.edit.path not in not_restored:
                with contextlib.suppress(OSError):
                    remove_from_trash(step.trashed)
        self._remove_new_folders()

    def _remove_new_folders(self) -> None:
        while self._new_folders:
            # This only ever removes empty folders
            with contextlib.suppress(OSError):
                os.rmdir(self._new_folders.pop())

    def undo(self) -> Dict[str, str]:
        """Restore all files that nobody has touched since

        Returns the problems with those files that this left alone. Their
        previous contents are still in the trash.
        """
        problems = {}
        for step in reversed(self._done):
            problem = self._revert_step(step)
            if problem:
                problems[step.edit.path] = problem
            elif step.trashed:
                with contextlib.suppress(OSError):
                    remove_from_trash(step.trashed)
        self._done = []
        self._remove_new_folders()
        return problems


def _set_executable(path: str, executable: bool) -> None:
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if executable:
        # Whoever can read the file can execute it, as Git does it
        mode |= (mode & 0o444) >> 2
    else:
        mode &= ~0o111
    os.chmod(path, mode)
