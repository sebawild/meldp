
import os
import shutil
import subprocess

import pytest

from meld.patch.parser import PatchError
from meld.patch.session import PatchSession, Status

pytestmark = pytest.mark.skipif(
    not shutil.which("patch") or not shutil.which("git"),
    reason="needs patch and git")

FILES = {
    "macros.tex": "% macros\n\\newcommand{\\N}{\\mathbb N}\n",
    "paper/main.tex": "\\input{../macros}\n\nHello world.\n\nThe end.\n",
    "paper/sections/intro.tex": "\\section{Introduction}\n\nSome words.\n",
    "talk/main.tex": "\\input{../macros}\n\nSlides.\n\nThe end.\n",
}


class Repository:
    """A folder with a git repository, and an easy way to make patches"""

    def __init__(self, folder):
        self.folder = folder
        self.git("init", "-q")
        for name, text in FILES.items():
            self.write(name, text)
        self.commit()

    def git(self, *args):
        env = {
            **os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.org",
            "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.org"}
        return subprocess.run(
            ["git", *args], cwd=self.folder, env=env, check=True,
            capture_output=True).stdout

    def write(self, name, text):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "message", "--allow-empty")

    def make_patch(self, changes, *options, command="diff"):
        """Get the patch for some changes, without keeping them"""
        for name, text in changes.items():
            if text is None:
                (self.folder / name).unlink()
            else:
                self.write(name, text)
        self.git("add", "-A")
        data = self.git(command, "--cached", "-M", "--binary", *options)
        self.git("reset", "-q", "--hard")
        return data

    def run(self, data, folder=".", **kwargs):
        session = PatchSession(data, str(self.folder / folder), **kwargs)
        return {change.path: change for change in session.run_all()}


@pytest.fixture
def repo(tmp_path):
    return Repository(tmp_path)


NEW_INTRO = "\\section{Introduction}\n\nBetter words.\n"


@pytest.mark.parametrize("folder", [
    ".", "paper", "paper/sections", "talk",
    # Pointing to the file itself works, too
    "paper/sections/intro.tex",
])
@pytest.mark.parametrize("options", [
    [], ["--no-prefix"], ["--src-prefix=old/", "--dst-prefix=new/"],
    ["--relative=paper"], ["-U0"],
])
def test_any_folder(repo, folder, options):
    data = repo.make_patch({"paper/sections/intro.tex": NEW_INTRO}, *options)
    change, = repo.run(data, folder).values()
    if (folder, options) == ("talk", ["--relative=paper"]):
        # We look above and below, but not next to the folder
        assert change.status is Status.MISSING
        return
    assert change.full_path == str(repo.folder / "paper/sections/intro.tex")
    if "-U0" not in options:
        assert (change.status, change.after) == (
            Status.READY, NEW_INTRO.encode())
    # Nothing has changed so far
    assert repo.git("status", "--short") == b""


def test_same_name_in_several_folders(repo):
    """The contents tell which of them is meant"""
    data = repo.make_patch(
        {"talk/main.tex": FILES["talk/main.tex"].replace("Slides", "New")},
        "--relative=talk")
    change, = repo.run(data).values()
    assert change.full_path == str(repo.folder / "talk/main.tex")
    assert change.status is Status.READY


@pytest.mark.parametrize("name, is_default, folder", [
    # Git writes names as seen from the top, but what the user says counts
    ("new.md", True, "."),
    ("new.md", False, "paper"),
    # There's no folder “paper/talk”, but there is one at the top
    ("talk/new.md", False, "."),
])
def test_only_new_files(repo, name, is_default, folder):
    data = repo.make_patch({name: "New\n"})
    session = PatchSession(
        data, str(repo.folder / "paper"), is_default=is_default)
    change, = session.run_all()
    assert change.status is Status.READY
    assert change.full_path == str((repo.folder / folder / name).resolve())


def test_all_kinds_of_changes(repo):
    data = repo.make_patch({
        "macros.tex": None,
        "common/macros.tex": FILES["macros.tex"] + "% moved\n",
        "talk/main.tex": None,
        "new.md": "New\n",
    })
    changes = repo.run(data, "paper")
    assert {name: (c.kind, c.status) for name, c in changes.items()} == {
        "common/macros.tex": ("rename", Status.READY),
        "macros.tex": ("delete", Status.READY),
        "new.md": ("add", Status.READY),
        "talk/main.tex": ("delete", Status.READY),
    }
    assert changes["common/macros.tex"].source == "macros.tex"
    assert changes["common/macros.tex"].after.endswith(b"% moved\n")
    assert changes["new.md"].before is None
    assert changes["talk/main.tex"].after is None


def test_applied_already(repo):
    data = repo.make_patch(
        {"paper/sections/intro.tex": NEW_INTRO, "new.md": "New\n"})
    repo.write("paper/sections/intro.tex", NEW_INTRO)
    repo.write("new.md", "New\n")
    assert {c.status for c in repo.run(data).values()} == {Status.APPLIED}
    backwards = repo.run(data, reverse=True)
    assert backwards["new.md"].after is None
    assert backwards["paper/sections/intro.tex"].after == (
        FILES["paper/sections/intro.tex"].encode())


def test_other_text_is_never_ready(repo):
    data = repo.make_patch({"paper/sections/intro.tex": NEW_INTRO})
    local = "\\section{Introduction}\n\nMy own words.\n"
    repo.write("paper/sections/intro.tex", local)
    change, = repo.run(data).values()
    assert change.status is Status.REVIEW
    assert change.after == local.encode()
    assert change.proposed == NEW_INTRO.encode()


def test_new_file_that_exists(repo):
    data = repo.make_patch({"new.md": "New\n"})
    repo.write("new.md", "This is mine\n")
    change, = repo.run(data).values()
    assert change.status is Status.REVIEW


def test_missing_file(repo):
    data = repo.make_patch({"paper/sections/intro.tex": NEW_INTRO})
    (repo.folder / "paper/sections/intro.tex").unlink()
    change, = repo.run(data).values()
    assert change.status is Status.MISSING


def test_binary(repo):
    (repo.folder / "x.bin").write_bytes(bytes(range(256)))
    repo.commit()
    data = repo.make_patch({"x.bin": "\0 now something else"})
    change, = repo.run(data).values()
    assert (change.status, change.after) == (
        Status.READY, b"\0 now something else")
    # A binary patch is good for exactly one version
    (repo.folder / "x.bin").write_bytes(b"\0 another version")
    change, = repo.run(data).values()
    assert change.status is Status.UNSUPPORTED


@pytest.mark.parametrize("name", [
    "../../outside", "../outside", ".git/config", "x/../../outside",
    "x/.GIT/config"])
def test_stays_in_the_folder(repo, name):
    data = f"--- a/{name}\n+++ b/{name}\n@@ -0,0 +1 @@\n+x\n".encode()
    for folder in (".", "paper"):
        for strip in (None, 0, 1, 2, 3):
            for change in repo.run(data, folder, strip=strip).values():
                if change.status not in (Status.UNSUPPORTED, Status.MISSING):
                    # Stripping can make a harmless name out of it
                    path = os.path.relpath(change.full_path, repo.folder)
                    assert not {"..", ".git", ".GIT"} & set(path.split("/"))
                    assert os.path.realpath(change.full_path).startswith(
                        str(repo.folder) + "/")


def test_files_outside_are_pointed_out(repo, tmp_path_factory):
    shared = tmp_path_factory.mktemp("shared") / "refs.bib"
    shared.write_text("old\n")
    (repo.folder / "refs.bib").symlink_to(shared)
    data = b"--- a/refs.bib\n+++ b/refs.bib\n@@ -1 +1 @@\n-old\n+new\n"
    change, = repo.run(data).values()
    assert change.outside == str(shared)


def test_series_of_commits(repo):
    """Later patches start from the results of earlier ones"""
    repo.write("macros.tex", FILES["macros.tex"] + "% one\n")
    repo.commit()
    repo.write("macros.tex", FILES["macros.tex"] + "% one\n% two\n")
    repo.commit()
    data = repo.git("format-patch", "--stdout", "HEAD~2")
    repo.git("reset", "-q", "--hard", "HEAD~2")
    change, = repo.run(data).values()
    assert change.status is Status.READY
    assert change.after.endswith(b"% one\n% two\n")


TWO_FILES = b"""\
--- a/x/one.tex
+++ b/x/one.tex
@@ -1,3 +1,3 @@
 a
-b
+B
 c
--- a/y/one.tex
+++ b/y/one.tex
@@ -1,3 +1,3 @@
 d
-e
+E
 f
"""


@pytest.mark.parametrize("target, content, expected", [
    # The path decides, if it can
    ("/home/me/x/one.tex", b"a\nb\nc\n", b"a\nB\nc\n"),
    ("/home/me/y/one.tex", b"d\ne\nf\n", b"d\nE\nf\n"),
    # Otherwise it's what fits, even if the file has another name
    ("/home/me/one.tex", b"d\ne\nf\n", b"d\nE\nf\n"),
    ("/two.tex", b"a\nb\nc\n", b"a\nB\nc\n"),
    ("/text", b"a\nb\nc\n", b"a\nB\nc\n"),
    ("/two.tex", b"a\nB\nc\n", b"a\nB\nc\n"),
])
def test_text_that_is_not_on_the_disk(target, content, expected):
    session = PatchSession(TWO_FILES, target, content=content)
    change, = session.run_all()
    assert change.before == content and change.patched == expected
    assert change.status is (
        Status.APPLIED if content == expected else Status.READY)
    assert session.num_ignored == 1


@pytest.mark.parametrize("target, content, message", [
    ("/two.tex", b"something else\n", "none of the changes fit"),
    ("/one.tex", b"something else\n", "several files called one.tex"),
])
def test_unclear_which_file_it_is(target, content, message):
    with pytest.raises(PatchError, match=message):
        PatchSession(TWO_FILES, target, content=content)


def test_open_text_comes_before_the_file(tmp_path):
    """Unsaved changes count, and the file stays as it is"""
    file = tmp_path / "one.tex"
    file.write_bytes(b"a\nb\nc\n")
    data = b"@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"
    content = b"new\na\nb\nc\n"
    change, = PatchSession(data, str(file), content=content).run_all()
    assert change.patched == b"new\na\nB\nc\n"
    change, = PatchSession(data, str(file)).run_all()
    assert change.patched == b"a\nB\nc\n"
    assert file.read_bytes() == b"a\nb\nc\n"
