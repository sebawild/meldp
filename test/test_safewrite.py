
import errno
import itertools
import os
import stat

import pytest

from meld import safewrite
from meld.safewrite import FileEdit, Transaction, WriteError

is_root = hasattr(os, "geteuid") and os.geteuid() == 0


@pytest.fixture(autouse=True)
def trash(tmp_path_factory, monkeypatch):
    data = tmp_path_factory.mktemp("data")
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    return data / "Trash"


def list_trash(trash):
    folder = trash / "files"
    if not (folder.exists() and (trash / "info").exists()):
        return {}
    names = sorted(os.listdir(folder))
    # Without its description, a file in the trash can't be put back
    assert names == sorted(
        name[:-len(".trashinfo")] for name in os.listdir(trash / "info"))
    return {name: (folder / name).read_bytes() for name in names}


def snapshot(folder):
    """Everything that could change: names, contents, permissions, links"""
    result = {}
    for path in sorted(folder.rglob("*")):
        info = path.lstat()
        result[str(path.relative_to(folder))] = (
            stat.S_ISDIR(info.st_mode) or os.readlink(path)
            if path.is_symlink() or path.is_dir()
            else (path.read_bytes(), info.st_mode, info.st_nlink))
    return result


def test_trash(tmp_path, trash):
    path = tmp_path / "Größe 100%.tex"
    for content in (b"one", b"two"):
        path.write_bytes(content)
        safewrite.copy_to_trash(str(path))
    assert list_trash(trash) == {
        "Größe 100%.tex": b"one", "Größe 100%.2.tex": b"two"}
    info = (trash / "info" / "Größe 100%.tex.trashinfo").read_text()
    assert info.startswith("[Trash Info]\nPath=/")
    assert "Gr%C3%B6%C3%9Fe%20100%25.tex\nDeletionDate=" in info


KINDS = ["plain", "symlink", "hard link", "executable"]


def make_target(folder, kind):
    (folder / "work").mkdir(parents=True)
    path = folder / "work" / "file.tex"
    path.write_bytes(b"old\n")
    path.chmod(0o640)
    if kind == "symlink":
        (folder / "shared").mkdir()
        path.rename(folder / "shared" / "real.tex")
        path.symlink_to("../shared/real.tex")
    elif kind == "hard link":
        os.link(path, folder / "work" / "other name")
    elif kind == "executable":
        path.chmod(0o751)
    return path


@pytest.fixture(params=KINDS)
def target(request, tmp_path):
    return make_target(tmp_path, request.param)


def describe(path):
    info = path.stat()
    return path.is_symlink(), info.st_mode, info.st_nlink


def test_save(target, trash):
    before = describe(target)
    names = sorted(os.listdir(target.parent))
    safewrite.save(str(target), b"new\n")
    assert target.read_bytes() == b"new\n"
    assert describe(target) == before
    assert sorted(os.listdir(target.parent)) == names
    if "other name" in names:
        assert (target.parent / "other name").read_bytes() == b"new\n"
    # That would be too much for each time someone presses Ctrl+S
    assert list_trash(trash) == {}


def test_replace_file(target, trash, tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"new\n")
    before = describe(target)
    safewrite.replace_file(str(source), str(target))
    assert target.read_bytes() == b"new\n"
    assert describe(target) == before
    assert list(list_trash(trash).values()) == [b"old\n"]
    # If there's nothing to lose, there's nothing to keep
    safewrite.replace_file(str(source), str(target))
    assert len(list_trash(trash)) == 1


def test_save_new_file(tmp_path):
    path = tmp_path / "file.tex"
    safewrite.save(str(path), b"new\n")
    assert path.read_bytes() == b"new\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o666 & ~safewrite._umask()


def test_save_without_the_drive(tmp_path):
    """If a folder is gone, don't pretend that all is well"""
    (tmp_path / "link").symlink_to("drive/folder/file.tex")
    (tmp_path / "drive").mkdir()
    for path in ("link", "drive/folder/file.tex"):
        with pytest.raises(FileNotFoundError):
            safewrite.save(str(tmp_path / path), b"new\n")
    assert list((tmp_path / "drive").iterdir()) == []


@pytest.mark.skipif(is_root, reason="root can write to any file")
def test_save_read_only_file(tmp_path):
    path = tmp_path / "file"
    path.write_bytes(b"old")
    path.chmod(0o444)
    with pytest.raises(PermissionError):
        safewrite.save(str(path), b"new")
    assert path.read_bytes() == b"old"


def fail_at(monkeypatch, number):
    """Let the given step fail, counting all calls that could change files"""
    steps = []

    def wrap(function):
        def wrapper(*args, **kwargs):
            steps.append(function.__name__)
            if len(steps) == number:
                raise OSError(errno.ENOSPC, "No space left on device")
            return function(*args, **kwargs)
        return wrapper

    for name in ("link", "replace", "rename", "symlink", "fsync", "mkdir",
                 "chmod"):
        monkeypatch.setattr(os, name, wrap(getattr(os, name)))
    monkeypatch.setattr(
        safewrite.shutil, "copyfile", wrap(safewrite.shutil.copyfile))
    monkeypatch.setattr(safewrite, "_write_all", wrap(safewrite._write_all))
    return steps


@pytest.mark.parametrize("kind", KINDS)
def test_failing_save(tmp_path, trash, monkeypatch, kind):
    """There's always either the old version or the new one"""
    for number in itertools.count(1):
        folder = tmp_path / str(number)
        target = make_target(folder, kind)
        before = snapshot(folder)
        with monkeypatch.context() as context:
            steps = fail_at(context, number)
            try:
                safewrite.save(str(target), b"new\n")
            except OSError:
                assert snapshot(folder) == before, steps
            else:
                assert target.read_bytes() == b"new\n", steps
        assert list_trash(trash) == {}, steps
        if len(steps) < number:
            break
    assert number > 3


def make_tree(folder):
    folder.mkdir()
    for name in ("change", "delete", "link target", "mode"):
        (folder / name).write_bytes(name.encode())
    (folder / "link").symlink_to("link target")
    os.link(folder / "change", folder / "second name")
    return [
        FileEdit(str(folder / name), before, after, executable)
        for name, before, after, executable in (
            ("change", b"change", b"changed", None),
            ("delete", b"delete", None, None),
            ("link", b"link target", b"link changed", None),
            ("mode", b"mode", b"mode", True),
            ("a/new/file", None, b"new", None),
        )]


@pytest.fixture
def tree(tmp_path):
    return tmp_path / "tree", make_tree(tmp_path / "tree")


def test_transaction(tree, trash):
    folder, edits = tree
    before = snapshot(folder)
    transaction = Transaction(edits)
    transaction.run()
    assert (folder / "second name").read_bytes() == b"changed"
    assert not (folder / "delete").exists()
    assert (folder / "link").is_symlink()
    assert (folder / "link target").read_bytes() == b"link changed"
    assert os.access(folder / "mode", os.X_OK)
    assert (folder / "a/new/file").read_bytes() == b"new"
    assert sorted(list_trash(trash).values()) == [
        b"change", b"delete", b"link target", b"mode"]

    assert transaction.undo() == {}
    assert snapshot(folder) == before
    assert list_trash(trash) == {}


def test_failing_transaction(tmp_path, trash, monkeypatch):
    """Whatever step fails, either everything has changed or nothing"""
    for number in itertools.count(1):
        folder = tmp_path / str(number)
        transaction = Transaction(make_tree(folder))
        before = snapshot(folder)
        in_trash = list_trash(trash)
        with monkeypatch.context() as context:
            steps = fail_at(context, number)
            try:
                transaction.run()
            except WriteError as err:
                assert not err.not_restored, steps
                assert snapshot(folder) == before, steps
                assert list_trash(trash) == in_trash, steps
            else:
                assert (folder / "a/new/file").read_bytes() == b"new", steps
                assert len(list_trash(trash)) == len(in_trash) + 4
        if len(steps) < number:
            break
    assert number > 20


@pytest.mark.parametrize("name, change", [
    ("change", lambda path: path.write_bytes(b"someone else")),
    ("delete", lambda path: path.unlink()),
    ("a", lambda path: path.write_bytes(b"not a folder")),
])
def test_files_that_have_changed(tree, trash, name, change):
    folder, edits = tree
    change(folder / name)
    before = snapshot(folder)
    with pytest.raises(WriteError):
        Transaction(edits).run()
    assert snapshot(folder) == before
    assert list_trash(trash) == {}


def test_undo_leaves_later_changes_alone(tree, trash):
    folder, edits = tree
    transaction = Transaction(edits)
    transaction.run()
    (folder / "change").write_bytes(b"later")
    (folder / "delete").write_bytes(b"back again")
    problems = transaction.undo()
    assert set(problems) == {
        str(folder / "change"), str(folder / "delete")}
    assert (folder / "change").read_bytes() == b"later"
    assert (folder / "delete").read_bytes() == b"back again"
    assert sorted(list_trash(trash).values()) == [b"change", b"delete"]


def test_two_names_for_the_same_file(tmp_path):
    (tmp_path / "file").write_bytes(b"old")
    (tmp_path / "link").symlink_to("file")
    with pytest.raises(WriteError):
        Transaction([
            FileEdit(str(tmp_path / name), b"old", name.encode())
            for name in ("file", "link")]).run()
    assert (tmp_path / "file").read_bytes() == b"old"
