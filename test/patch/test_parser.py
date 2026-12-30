
import pytest

from meld.patch.parser import PatchError, parse_patch

GIT_PATCH = rb'''From 5d1a1a3 Mon Sep 17 00:00:00 2001
From: Anna <anna@example.org>
Subject: [PATCH] Rename and edit

Why it matters
---
 old.tex => "new n\303\244me.tex" | 2 +-

diff --git a/old.tex "b/new n\303\244me.tex"
similarity index 80%
rename from old.tex
rename to "new n\303\244me.tex"
index 1111111..2222222 100644
--- a/old.tex
+++ "b/new n\303\244me.tex"
@@ -1,3 +1,3 @@ \section{One}
 one
-two
+zwei
 three
diff --git a/run.sh b/run.sh
old mode 100644
new mode 100755
diff --git a/gone.md b/gone.md
deleted file mode 100644
index 3333333..0000000
--- a/gone.md
+++ /dev/null
@@ -1 +0,0 @@
-bye
\ No newline at end of file
--
2.43.0
'''


def test_git_patch():
    patches = parse_patch(GIT_PATCH)
    assert "Why it matters" in patches.message
    renamed, mode, deleted = patches.files

    assert renamed.kind == "rename"
    assert renamed.new_name == "b/new näme.tex".encode()
    assert (renamed.old_blob, renamed.new_blob) == (b"1111111", b"2222222")
    assert renamed.hunks[0].old == [b"one\n", b"two\n", b"three\n"]
    assert renamed.hunks[0].new == [b"one\n", b"zwei\n", b"three\n"]

    assert (mode.old_mode, mode.new_mode) == (0o100644, 0o100755)
    assert mode.hunks == []

    assert deleted.kind == "delete"
    # The signature at the end isn't part of the last hunk
    assert deleted.hunks[0].lines == [("-", b"bye")]


@pytest.mark.parametrize("data, names", [
    # diff -ru
    (b"diff -ru x/a.tex y/a.tex\n"
     b"--- x/a.tex\t2026-01-01 10:00:00.000000000 +0100\n"
     b"+++ y/a.tex\t2026-01-02 10:00:00.000000000 +0100\n",
     [b"x/a.tex", b"y/a.tex"]),
    # svn diff
    (b"Index: a.tex\n" + 67 * b"=" + b"\n"
     b"--- a.tex\t(revision 1)\n+++ a.tex\t(working copy)\n",
     [b"a.tex", b"a.tex"]),
    # Names with blanks, as written by git and by diff
    (b"--- a/my file.tex\t\n+++ b/my file.tex\t\n",
     [b"a/my file.tex", b"b/my file.tex"]),
])
def test_names(data, names):
    patch, = parse_patch(data + b"@@ -1 +1 @@\n-x\n+y\n").files
    assert [patch.old_name, patch.new_name] == names


def test_saved_with_windows_line_endings():
    data = b"--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n one\n-two\n+zwei\n"
    windows = parse_patch(data.replace(b"\n", b"\r\n")).files[0]
    assert windows.old_name == b"a/x"
    assert [op for op, _ in windows.hunks[0].lines] == [" ", "-", "+"]


def test_wrong_line_counts_are_noticed():
    # Someone has edited the patch by hand
    data = b"--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n one\n-two\n+zwei\n+drei\n"
    hunk, = parse_patch(data).files[0].hunks
    assert hunk.recounted
    assert hunk.new == [b"one\n", b"zwei\n", b"drei\n"]


def test_removed_line_that_looks_like_a_header():
    data = b"--- a/x\n+++ b/x\n@@ -1,3 +1,2 @@\n one\n--- old\n+++ new\n-three\n"
    hunk, = parse_patch(data).files[0].hunks
    assert hunk.lines == [
        (" ", b"one\n"), ("-", b"-- old\n"), ("+", b"++ new\n"),
        ("-", b"three\n")]


@pytest.mark.parametrize("data", [
    b"",
    b"just some text\n",
    b"*** a/x\n--- b/x\n***************\n*** 1 ****\n! x\n--- 1 ----\n! y\n",
])
def test_not_a_unified_diff(data):
    with pytest.raises(PatchError):
        parse_patch(data)


def test_reversed_twice():
    for patch in parse_patch(GIT_PATCH).files:
        assert patch.reversed().reversed() == patch
