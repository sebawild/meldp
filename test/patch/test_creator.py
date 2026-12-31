
import os
import shutil
import subprocess

import pytest

from meld.patch import creator
from meld.patch.creator import (
    CreationError,
    create_file_patch,
    create_folder_patch,
    create_git_patch,
    quote_name,
)
from meld.patch.parser import unquote
from meld.patch.session import PatchSession, Status

pytestmark = pytest.mark.skipif(
    not shutil.which("patch") or not shutil.which("git"),
    reason="needs patch and git")

VERSIONS = [
    None, b"", b"\n", b"text", b"text\n", b"\ntext\n\n", b"one\r\ntwo\r\n",
    b"one\r\ntwo", b"-- a/b\n++ c\n@@ -1 +1 @@\n", b"\\ No newline\ntext",
    b"diff --git a/x b/x\nindex 1..2\n", "Umlaut ü\n".encode("latin-1"),
    b"\0binary\n", bytes(range(256)) * 3,
    b"".join(b"line %d\n" % i for i in range(40)),
    b"".join(b"line %d\n" % i for i in range(40) if i not in (3, 30)),
]


def finish(creation):
    while True:
        try:
            next(creation)
        except StopIteration as stop:
            return stop.value


def write(folder, files):
    for name, content in files.items():
        path = folder / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def read(folder):
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and ".git" not in path.parts}


def git(folder, *args, stdin=None):
    env = {
        **os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.org",
        "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.org"}
    return subprocess.run(
        ["git", *args], cwd=folder, env=env, check=True, input=stdin,
        capture_output=True).stdout


@pytest.mark.parametrize("name", [
    b"file", b"with blank", "ü".encode(), b'"', b"back\\slash", b"\t\n\x7f\x01"])
def test_quote_name(name):
    assert unquote(quote_name(name)) == name


@pytest.mark.parametrize("old", range(len(VERSIONS)))
def test_file(tmp_path, old):
    for i, new in enumerate(VERSIONS):
        folder = tmp_path / str(i)
        folder.mkdir()
        patch = create_file_patch("a folder/x.tex", VERSIONS[old], new)
        assert bool(patch.data) == (VERSIONS[old] != new)
        if VERSIONS[old] is not None:
            write(folder, {"a folder/x.tex": VERSIONS[old]})
        if patch.data:
            git(folder, "apply", "--whitespace=nowarn", "-", stdin=patch.data)
        assert read(folder).get("a folder/x.tex") == new


FOLDERS = (
    {"same": b"1\n", "changed": b"old\n", "sub/gone": b"x", "x": b"file\n"},
    {"same": b"1\n", "changed": b"new\n", "sub/new b": b"", "x/y": b"in\n"})


@pytest.mark.parametrize("old, new", [(0, 1), (1, 0)])
def test_folders(tmp_path, old, new):
    folders = [tmp_path / "a", tmp_path / "b"]
    for folder, files in zip(folders, FOLDERS):
        write(folder, files)
    names = sorted({*FOLDERS[0], *FOLDERS[1]})
    patch = finish(create_folder_patch(
        str(folders[old]), str(folders[new]), [(name, name) for name in names]))
    assert not patch.notes
    assert patch.count("modify") == 1
    git(folders[old], "apply", "-", stdin=patch.data)
    assert read(folders[old]) == FOLDERS[new]


def test_folders_with_special_files(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    write(old, {"README": b"1\n", "target": b"text\n", "file": b"1\n"})
    write(new, {
        "Readme": b"2\n", "target": b"text 2\n", "folder/file": b"1\n"})
    (old / "folder").symlink_to(new / "folder")
    for name, target in (("same", "target"), ("other", "README")):
        (old / name).symlink_to("target")
        (new / name).symlink_to(target)
    (new / "file").symlink_to("target")
    os.mkfifo(new / "pipe")
    patch = finish(create_folder_patch(str(old), str(new), [
        ("README", "Readme"), ("same", "same"), ("other", "other"),
        ("file", "file"), (None, "pipe"), ("target", "target"),
        ("folder/file", "folder/file")]))
    assert len(patch.notes) == 2
    assert "pipe" in patch.notes[0] and "missing" in patch.notes[0]
    assert "README" in patch.notes[1]
    assert patch.num_links == 3
    git(old, "apply", "-", stdin=patch.data)
    assert read(old) == {
        "README": b"2\n", "target": b"text 2\n", "folder/file": b"1\n",
        "same": b"text 2\n", "other": b"2\n", "file": b"text 2\n"}
    assert not (old / "folder").is_symlink() and (old / "file").is_symlink()


@pytest.fixture
def repository(tmp_path):
    folder = tmp_path / "repository"
    folder.mkdir()
    git(folder, "init", "-q")
    write(folder, {
        "a.tex": b"one\ntwo\n", "sub/gone.tex": b"text", "same": b"1\n",
        "staged ü.tex": b"1\n2\n", "picture": b"\0old"})
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "message")
    return folder


def get_index(repository):
    return (repository / ".git" / "index").read_bytes()


def test_git(repository, tmp_path):
    before = read(repository)
    write(repository, {"staged ü.tex": b"1\nstaged\n", "new staged": b"x\n"})
    git(repository, "add", "-A")
    write(repository, {
        "a.tex": b"one\n2\n", "sub/gone.tex": None, "sub/new.tex": b"new\n",
        "staged ü.tex": b"1\nstaged\nunstaged\n", "picture": b"\0new"})
    # Settings that make `git diff` print something else
    for name, value in (
            ("diff.noprefix", "true"), ("diff.external", "false"),
            ("color.ui", "always"), ("core.quotePath", "true")):
        git(repository, "config", name, value)
    index, after = get_index(repository), read(repository)
    names = sorted({*before, *after})

    copy = tmp_path / "copy"
    for reverse, start, end in ((False, before, after), (True, after, before)):
        shutil.rmtree(copy, ignore_errors=True)
        write(copy, start)
        patch = finish(create_git_patch(
            str(repository), names, reverse=reverse, location=""))
        assert not patch.notes
        git(copy, "apply", "-", stdin=patch.data)
        assert read(copy) == end
    assert get_index(repository) == index
    assert read(repository) == after


def test_git_notes(repository):
    write(repository, {"a.tex": b"1\n", "sub/new.tex": b"new\n", "x": b"x"})
    patch = finish(create_git_patch(str(repository), ["a.tex"], location=""))
    assert len(patch.files) == 1
    assert patch.notes == [
        "2 more files have changes, but aren’t in the patch because the list "
        "doesn’t show them: sub/new.tex, x"]
    patch = finish(create_git_patch(str(repository), ["a.tex"], location="sub"))
    assert patch.notes[0].startswith("One more file")
    assert patch.notes[0].endswith(": sub/new.tex")
    assert not finish(create_git_patch(str(repository), ["a.tex"])).notes


def test_git_before_first_commit(tmp_path):
    git(tmp_path, "init", "-q")
    write(tmp_path, {"a": b"1\n", "b": b"2\n"})
    git(tmp_path, "add", "a")
    patch = finish(create_git_patch(str(tmp_path), ["a", "b"], location=""))
    assert patch.count("add") == 2 and not patch.notes


def test_git_conflict(repository, tmp_path):
    before = read(repository)
    git(repository, "checkout", "-q", "-b", "other")
    write(repository, {"a.tex": b"theirs\n"})
    git(repository, "commit", "-q", "-a", "-m", "theirs")
    git(repository, "checkout", "-q", "-")
    write(repository, {"a.tex": b"ours\n"})
    git(repository, "commit", "-q", "-a", "-m", "ours")
    with pytest.raises(subprocess.CalledProcessError):
        git(repository, "merge", "other")
    patch = finish(create_git_patch(str(repository), ["a.tex"], location=""))
    assert patch.notes == ["One file still has conflicts: a.tex"]
    write(tmp_path / "copy", {**before, "a.tex": b"ours\n"})
    git(tmp_path / "copy", "apply", "-", stdin=patch.data)
    assert read(tmp_path / "copy") == read(repository)


def test_wrong_patches_are_not_offered(repository, monkeypatch):
    """Whatever goes wrong when writing a patch, nobody gets to see it"""
    write(repository, {"a.tex": b"one\n2\n"})
    original = creator._run

    def run(command, *args, **kwargs):
        output = original(command, *args, **kwargs)
        return output.replace(b"+2", b"+3") if (
            "diff-index" in command or command[0] == "diff") else output
    monkeypatch.setattr(creator, "_run", run)
    with pytest.raises(CreationError):
        finish(create_git_patch(str(repository), ["a.tex"]))
    with pytest.raises(CreationError):
        create_file_patch("a.tex", b"one\ntwo\n", b"one\n2\n")

    def leave_out(command, *args, **kwargs):
        return b"" if "diff-index" in command else original(
            command, *args, **kwargs)
    monkeypatch.setattr(creator, "_run", leave_out)
    with pytest.raises(CreationError):
        finish(create_git_patch(str(repository), ["a.tex"]))


def test_our_own_patches_fit(repository, tmp_path):
    """Meld can apply what Meld has created"""
    write(tmp_path / "copy", read(repository))
    write(repository, {
        "a.tex": b"one\n2\n", "sub/gone.tex": None, "new": b"new",
        "picture": b"\0new"})
    names = ["a.tex", "sub/gone.tex", "new", "picture"]
    patch = finish(create_git_patch(str(repository), names))
    session = PatchSession(patch.data, str(tmp_path / "copy"))
    changes = {change.path: change for change in session.run_all()}
    assert sorted(changes) == sorted(names)
    for name, change in changes.items():
        assert change.status is Status.READY
        assert change.patched == read(repository).get(name)
