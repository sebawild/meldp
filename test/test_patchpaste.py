
import pytest

from meld.patch.session import PatchSession

PATCH = "@@ -1,3 +1,3 @@\n a\n-b\n+B\n c\n"


@pytest.mark.parametrize("text, expected", [
    (PATCH, True),
    ("--- a/x\n+++ b/x\n" + PATCH, True),
    ("Look at this:\n\n" + PATCH.replace("\n", "\r\n"), True),
    ("", False),
    ("a\nb\nc\n", False),
    ("--- a/x\n+++ b/x\n", False),
    # TikZ and friends
    (r"\draw (0,0) -- (1,1);" "\n@@ nothing\n", False),
])
def test_is_patch(text, expected):
    from meld.patchpaste import is_patch

    assert is_patch(text) == expected


@pytest.mark.parametrize("content, expected", [
    ("a\nb\nc\n", False),
    ("a\nB\nc\n", True),
    # Neither of them fits, so this is the usual direction
    ("something else\n", False),
])
def test_direction(content, expected):
    from meld.patchpaste import _is_done

    changes = [
        PatchSession(
            PATCH.encode(), "/text", content=content.encode(), reverse=reverse,
        ).run_all()[0]
        for reverse in (False, True)]
    assert _is_done(*changes) == expected


def test_direction_of_a_patch_that_is_partly_applied():
    """Then the rest of it is still missing"""
    from meld.patchpaste import _is_done

    lines = [str(i) for i in range(30)]
    patch = (
        "@@ -1,3 +1,3 @@\n 0\n-1\n+one\n 2\n"
        "@@ -20,3 +20,3 @@\n 19\n-20\n+twenty\n 21\n")
    lines[1] = "one"
    content = "\n".join(lines).encode() + b"\n"
    changes = [
        PatchSession(
            patch.encode(), "/text", content=content, reverse=reverse,
        ).run_all()[0]
        for reverse in (False, True)]
    assert not _is_done(*changes)
    assert changes[0].patched == content.replace(b"\n20\n", b"\ntwenty\n")
    assert changes[1].patched == content.replace(b"\none\n", b"\n1\n")


def test_preview_cannot_be_written(tmp_path):
    import os

    from meld.patch.preview import write_preview

    paths = [
        write_preview("patched", "some/runs.tex", content)
        for content in (b"one", b"two")]
    assert [os.path.basename(path) for path in paths] == ["runs.tex"] * 2
    assert [open(path, "rb").read() for path in paths] == [b"one", b"two"]
    assert not os.stat(paths[0]).st_mode & 0o222


@pytest.mark.parametrize("name, expected", [
    ("a/paper/runs.tex", "paper/runs.tex"), ("runs.tex", "runs.tex"),
    ("b/other/runs.tex", "runs.tex"), ("../paper/runs.tex", "paper/runs.tex"),
    ("a/else.tex", None), ("a/paper", None), ("/", None),
])
def test_find_file(tmp_path, name, expected):
    from meld.patchpaste import find_file

    (tmp_path / "paper").mkdir()
    for file in ("runs.tex", "paper/runs.tex"):
        (tmp_path / file).write_text("")
    path = find_file(name, str(tmp_path))
    assert path == (expected and str(tmp_path / expected))
