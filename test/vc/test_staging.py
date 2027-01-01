
import os
import random
import subprocess

import pytest

from meld.vc.staging import (
    StagedFile,
    StagingError,
    commit,
    find_staged_files,
    is_about_staged,
)


class Repo:
    def __init__(self, folder):
        self.folder = str(folder)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.folder, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    def path(self, name):
        return os.path.join(self.folder, name)

    def write(self, name, content):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "wb") as f:
            f.write(content)

    def read(self, name):
        with open(self.path(name), "rb") as f:
            return f.read()

    def file(self, name):
        return StagedFile(self.folder, self.path(name))

    def commit_all(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "all")

    def staged(self, name):
        return self.git("cat-file", "blob", ":" + name)


@pytest.fixture
def repo(tmp_path):
    repo = Repo(tmp_path)
    repo.write("f.tex", b"1\n2\n3\n")
    repo.commit_all()
    return repo


@pytest.mark.parametrize("name", [
    "g.tex", "sub/g.tex", "with blank.tex", "ä“ö”.tex", "*.tex", ":(top)x",
    "-n", "tab\tand\nnewline", "'quoted\"", "sub/[a].tex",
])
def test_any_name(repo, name):
    repo.write(name, b"old\n")
    repo.commit_all()
    repo.write(name, b"new\n")
    file = repo.file(name)
    assert not file.find_problem()
    assert file.load() == file.load_commit() == b"old\n"
    file.save(b"something else\n")
    assert repo.staged(name) == b"something else\n"
    assert repo.read(name) == b"new\n"
    assert file.load() == b"something else\n"
    assert file.load_commit() == b"old\n"
    assert find_staged_files(repo.folder) == [("M", name)]


def test_others_are_left_alone(repo):
    """Only this file changes, in the staging area and nowhere else"""
    repo.write("other.tex", b"a\n")
    repo.commit_all()
    repo.write("other.tex", b"b\n")
    repo.git("add", "other.tex")
    repo.write("other.tex", b"c\n")
    repo.write("f.tex", b"1\nnew\n3\n")
    before = repo.git("ls-files", "-s", "other.tex")
    file = repo.file("f.tex")
    file.load()
    file.save(b"1\nstaged\n3\n")
    assert repo.git("ls-files", "-s", "other.tex") == before
    assert repo.read("other.tex") == b"c\n"
    assert repo.read("f.tex") == b"1\nnew\n3\n"
    commit(repo.folder, "One\n\nmessage\n# with this")
    assert repo.git("show", "HEAD:f.tex") == b"1\nstaged\n3\n"
    assert repo.git("show", "HEAD:other.tex") == b"b\n"
    assert repo.git("log", "-1", "--format=%B").strip() == (
        b"One\n\nmessage\n# with this")
    assert repo.git("status", "--porcelain") == b" M f.tex\n M other.tex\n"


def test_new_file(repo):
    """Git doesn't know this file yet, and there's no commit either"""
    repo.write("new.sh", b"1\n2\n")
    os.chmod(repo.path("new.sh"), 0o755)
    file = repo.file("new.sh")
    assert file.load() == b"" and file.load_commit() is None
    assert file.entry is None and not file.find_problem()
    file.save(b"1\n", is_file=True)
    assert repo.git("ls-files", "-s", "new.sh").startswith(b"100755 ")
    assert repo.staged("new.sh") == b"1\n"
    assert find_staged_files(repo.folder) == [("A", "new.sh")]


def test_repository_without_commits(tmp_path):
    repo = Repo(tmp_path)
    repo.write("f", b"1\n")
    file = repo.file("f")
    assert file.load() == b"" and file.load_commit() is None
    file.save(b"2\n")
    assert find_staged_files(repo.folder) == [("A", "f")]
    commit(repo.folder, "first")
    assert file.load_commit() == b"2\n"


def test_intent_to_add(repo):
    repo.write("new.tex", b"1\n2\n")
    repo.git("add", "-N", "new.tex")
    file = repo.file("new.tex")
    assert file.load() == b""
    file.save(b"2\n")
    assert repo.staged("new.tex") == b"2\n"
    assert find_staged_files(repo.folder) == [("A", "new.tex")]


def test_mode_stays(repo):
    os.chmod(repo.path("f.tex"), 0o755)
    file = repo.file("f.tex")
    file.load()
    file.save(b"new\n")
    assert repo.git("ls-files", "-s", "f.tex").startswith(b"100644 ")


def test_changes_by_others_are_noticed(repo):
    repo.write("f.tex", b"1\nnew\n3\n")
    file = repo.file("f.tex")
    file.load()
    assert file.is_current()
    repo.git("add", "f.tex")
    assert not file.is_current()
    file.load()
    assert file.is_current()
    repo.git("rm", "--cached", "-q", "-f", "f.tex")
    assert not file.is_current()


@pytest.mark.parametrize("attribute, problem", [
    ("filter=lfs", True), ("filter", True), ("-filter", False),
    ("text", False), ("diff=tex", False)])
def test_filters(repo, attribute, problem):
    repo.write(".gitattributes", f"*.tex {attribute}\n".encode())
    assert bool(repo.file("f.tex").find_problem()) == problem


def test_not_a_normal_file(repo):
    os.symlink("f.tex", repo.path("link"))
    os.mkdir(repo.path("folder"))
    for name in ("link", "folder", "missing"):
        assert repo.file(name).find_problem()


def test_conflict(repo):
    repo.git("checkout", "-q", "-b", "other")
    repo.write("f.tex", b"1\na\n3\n")
    repo.commit_all()
    repo.git("checkout", "-q", "-")
    repo.write("f.tex", b"1\nb\n3\n")
    repo.commit_all()
    with pytest.raises(subprocess.CalledProcessError):
        repo.git("merge", "other")
    with pytest.raises(StagingError, match="conflict"):
        repo.file("f.tex").load()


def test_locked(repo):
    """Another Git is at work right now"""
    repo.write("f.tex", b"new\n")
    file = repo.file("f.tex")
    file.load()
    entry = file.entry
    repo.write(".git/index.lock", b"")
    with pytest.raises(StagingError, match="index.lock"):
        file.save(b"new\n")
    assert file.entry == entry and file.load() == b"1\n2\n3\n"


def test_commit_fails(repo):
    with pytest.raises(StagingError, match="nothing|working tree clean"):
        commit(repo.folder, "message")
    repo.write(".git/hooks/pre-commit", b"#!/bin/sh\necho no way\nexit 1\n")
    os.chmod(repo.path(".git/hooks/pre-commit"), 0o755)
    file = repo.file("f.tex")
    file.load()
    file.save(b"new\n")
    with pytest.raises(StagingError, match="no way"):
        commit(repo.folder, "message")
    assert repo.staged("f.tex") == b"new\n"


@pytest.mark.parametrize("seed", range(6))
def test_all_of_a_file_is_like_git_add(repo, seed):
    """With any settings for line endings"""
    rand = random.Random(seed)
    if rand.random() < 0.6:
        repo.git("config", "core.autocrlf", rand.choice(["true", "input"]))
    if rand.random() < 0.5:
        repo.write(".gitattributes", rand.choice([
            b"*.tex text eol=crlf\n", b"*.tex -text\n", b"*.tex text=auto\n"]))
    content = b"".join(
        rand.choice([b"a", b"", "ä".encode()]) + rand.choice([b"\n", b"\r\n"])
        for _ in range(20))
    repo.write("f.tex", content)
    file = repo.file("f.tex")
    file.load()
    file.save(content, is_file=True)
    entry = file.entry
    repo.git("add", "f.tex")
    file.load()
    assert file.entry == entry


def test_taking_back_a_new_file(repo):
    """Then it's not in the staging area any more, rather than empty"""
    repo.write("new.tex", b"1\n")
    file = repo.file("new.tex")
    file.load()
    file.save(b"1\n", is_file=True)
    assert find_staged_files(repo.folder) == [("A", "new.tex")]
    file.save(b"")
    assert file.entry is None and file.is_current()
    assert find_staged_files(repo.folder) == []
    assert repo.git("status", "--porcelain") == b"?? new.tex\n"
    file.save(b"1\n", is_file=True)
    assert find_staged_files(repo.folder) == [("A", "new.tex")]


def test_empty_files_can_be_staged(repo):
    """An empty version is something else if the file has been there"""
    repo.write("empty.tex", b"")
    file = repo.file("empty.tex")
    file.load()
    file.save(b"", is_file=True)
    assert find_staged_files(repo.folder) == [("A", "empty.tex")]
    file = repo.file("f.tex")
    file.load()
    file.save(b"")
    assert find_staged_files(repo.folder) == [
        ("A", "empty.tex"), ("M", "f.tex")]
    assert repo.staged("f.tex") == b""


def test_changes_of_the_last_commit_are_noticed(repo):
    repo.write("f.tex", b"1\n2\n")
    file = repo.file("f.tex")
    file.load(), file.load_commit()
    assert file.is_current(with_commit=True)
    repo.git("commit", "-q", "-a", "-m", "another program")
    assert not file.is_current(with_commit=True)
    assert not file.is_current(with_index=False, with_commit=True)


def test_guessing_what_to_commit(repo):
    for name in ("a.tex", "a.tex.bak", "sub/b.tex", "sub/ä.tex"):
        repo.write(name, b"1\n")
    repo.commit_all()
    root = repo.folder

    def guess(*names):
        staged = [name for _kind, name in find_staged_files(root)]
        return is_about_staged(root, [
            repo.path(name) if name else root for name in names], staged)

    for name in ("a.tex", "a.tex.bak", "sub/ä.tex"):
        repo.write(name, b"2\n")
    assert not guess("a.tex") and not guess("")
    repo.git("add", "sub/ä.tex")
    # There's nothing else, so these are the same
    assert guess("sub/ä.tex") and guess("sub")
    # But here, the rest would be missing
    assert not guess("sub", "a.tex") and not guess("")
    assert not guess("a.tex")
    repo.git("add", "a.tex")
    repo.write("a.tex", b"3\n")
    assert guess("a.tex") and guess("") and guess("a.tex", "a.tex.bak")
    assert not guess("a.tex.bak")
