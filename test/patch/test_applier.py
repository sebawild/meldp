
import random
import shutil
import subprocess

import pytest

from meld.patch.applier import apply_hunks
from meld.patch.matcher import Fit
from meld.patch.parser import parse_patch

pytestmark = pytest.mark.skipif(
    not shutil.which("patch") or not shutil.which("git"),
    reason="needs patch and git")

BASE = b"".join(b"line %d of the text\n" % i for i in range(1, 41))


def edit(content, *replacements):
    for old, new in replacements:
        assert content.count(old) == 1
        content = content.replace(old, new)
    return content


def make_patch(tmp_path, old, new, *options):
    (tmp_path / "old").write_bytes(old)
    (tmp_path / "new").write_bytes(new)
    data = subprocess.run(
        ["diff", *(options or ["-u"]), "old", "new"], cwd=tmp_path,
        capture_output=True).stdout
    return parse_patch(data).files[0]


def merge(tmp_path, ours, base, theirs):
    for name, content in zip("abc", (ours, base, theirs)):
        (tmp_path / name).write_bytes(content)
    result = subprocess.run(
        ["git", "merge-file", "-p", "a", "b", "c"], cwd=tmp_path,
        capture_output=True)
    return result.stdout if result.returncode == 0 else None


THEIRS = edit(
    BASE, (b"line 9 of", b"line nine of"), (b"line 11 of", b"line eleven of"),
    (b"line 30 of the text\n", b"line 30 of the text\nand another line\n"))


@pytest.fixture
def patch(tmp_path):
    return make_patch(tmp_path, BASE, THEIRS)


@pytest.mark.parametrize("ours, expected, fits", [
    (BASE, THEIRS, [Fit.EXACT, Fit.EXACT]),
    (THEIRS, THEIRS, [Fit.APPLIED, Fit.APPLIED]),
    # The text has moved
    (b"title\n" + BASE, b"title\n" + THEIRS, [Fit.MOVED, Fit.MOVED]),
    # The second change is already there
    (edit(BASE, (b"line 31 of", b"and another line\nline 31 of")), THEIRS,
     [Fit.EXACT, Fit.APPLIED]),
    # One half of the first hunk is already there
    (edit(BASE, (b"line 9 of", b"line nine of")), THEIRS,
     [Fit.FUZZY, Fit.EXACT]),
    # Someone else has edited a line nearby, and that has to stay
    (edit(BASE, (b"line 7 of", b"my line 7 of")),
     edit(THEIRS, (b"line 7 of", b"my line 7 of")), [Fit.FUZZY, Fit.EXACT]),
])
def test_certain(patch, ours, expected, fits):
    outcome = apply_hunks(ours, patch)
    assert [hunk.fit for hunk in outcome.hunks] == fits
    assert outcome.is_certain
    assert outcome.after == expected


def test_conflict(patch):
    ours = edit(BASE, (b"line 9 of the text", b"line 9 of my own text"))
    outcome = apply_hunks(ours, patch)
    assert [hunk.fit for hunk in outcome.hunks] == [Fit.REVIEW, Fit.EXACT]
    assert outcome.hunks[0].line == 9
    # What's certain gets applied, the rest is only a proposal
    assert outcome.after == edit(
        ours, (b"line 31 of", b"and another line\nline 31 of"))
    assert outcome.proposed == THEIRS
    assert outcome.expected == BASE


def test_no_similar_text(tmp_path):
    base = b"Alpha.\n\nMergesort is optimal.\n\nOmega.\n"
    patch = make_patch(
        tmp_path, base, edit(base, (b"optimal", b"worst-case optimal")), "-U0")
    ours = b"Alpha.\n\nThis is about heaps.\n\nOmega.\n"
    outcome = apply_hunks(ours, patch)
    assert [hunk.fit for hunk in outcome.hunks] == [Fit.LOST]
    assert outcome.after == ours
    # Even then, nothing of the patch goes unnoticed
    assert b"Mergesort is worst-case optimal.\n" in outcome.proposed
    assert b"Mergesort is optimal.\n" in outcome.expected
    assert b"This is about heaps.\n" in outcome.proposed


def test_same_place_twice(tmp_path):
    block = b"\\begin{proof}\n  Clear.\n\\end{proof}\n\n"
    filler = b"".join(b"text %d\n" % i for i in range(20))
    base = filler + block + filler
    patch = make_patch(
        tmp_path, base, base.replace(b"  Clear.\n", b"  By induction.\n"),
        "-U1")
    # Now there are two of them, and none is where it used to be
    ours = b"new\n" * 7 + block + filler + b"new\n" * 7 + block
    outcome = apply_hunks(ours, patch)
    assert not outcome.is_certain
    assert outcome.after == ours


def test_same_row_in_another_table(tmp_path):
    """The only place that's left isn't necessarily the right one"""
    def table(title, *rows):
        return (f"<h2>{title}</h2>\n<table>\n" + "".join(
            f"<tr>\n<td>\n{name}\n</td>\n<td>\n<p>\n{text}\n</p>\n</td>\n</tr>\n"
            for name, text in rows) + "</table>\n").encode()

    albums = table("Albums", ("path", "Its folder"), ("label", "Its name"))
    photos = table("Photos", ("url", "Its address"), ("label", "Its album"))
    patch = make_patch(
        tmp_path, albums + photos,
        albums + photos.replace(b"label", b"album"))
    assert apply_hunks(albums + photos, patch).is_certain
    outcome = apply_hunks(albums, patch)
    assert not outcome.is_certain
    assert outcome.after == albums


def test_later_version_is_there(tmp_path):
    """Don't insert a section next to a revised version of it"""
    def section(numbers):
        return b"".join(
            [b"\\section{Solutions for the first chapter}\n"]
            + [b"This is sentence number %d of the text.\n" % i for i in numbers]
            + [b"\\label{sec:solutions-first-chapter}\n\n"])

    before = b"\\maketitle\n\n"
    after = b"\\section{Solutions for the second chapter}\n\nThey are simple.\n"
    patch = make_patch(
        tmp_path, before + after, before + section(range(8)) + after)
    ours = b"Welcome.\n\n" + section(range(10, 18)) + after
    outcome = apply_hunks(ours, patch)
    assert not outcome.is_certain
    assert outcome.after == ours


def test_patch_would_insert_a_paragraph_twice(tmp_path):
    """This is what plain “patch” gets wrong"""
    base = b"\n".join(
        b"Paragraph %d with a couple of words.\n" % i for i in range(8))
    new = base.replace(b"Paragraph 4", b"This one is new.\n\nParagraph 4")
    patch = make_patch(tmp_path, base, new)
    ours = new.replace(b"Paragraph 4", b"Later, this came in.\n\nParagraph 4")
    outcome = apply_hunks(ours, patch)
    assert outcome.after == ours
    assert not outcome.is_certain


def test_line_endings_of_the_file_stay(tmp_path):
    patch = make_patch(tmp_path, BASE, THEIRS)
    outcome = apply_hunks(BASE.replace(b"\n", b"\r\n"), patch)
    assert outcome.is_certain
    assert outcome.after == THEIRS.replace(b"\n", b"\r\n")


WORDS = """algorithm mergesort run length time worst case input theorem proof
tree node heap entropy bound sorted array cost comparison""".split()


def random_line(rand):
    if rand.random() < 0.4:
        return rand.choice(["", "", "\\end{proof}", "\\item", "}", "---"])
    return " ".join(rand.choices(WORDS, k=rand.choice([2, 5, 12])))


def random_edit(rand, lines, count):
    lines = list(lines)
    for _ in range(count):
        i = rand.randint(0, len(lines))
        lines[i:i + rand.choice([0, 1, 1, 3])] = [
            random_line(rand) for _ in range(rand.choice([0, 1, 1, 3]))]
    return lines


@pytest.mark.parametrize("seed", range(150))
def test_random_texts(tmp_path, seed):
    """If we're certain, then so is git, and it has the same result"""
    rand = random.Random(seed)
    base = [random_line(rand) for _ in range(rand.choice([3, 10, 60]))]
    base, theirs, ours = (
        "".join(f"{line}\n" for line in lines).encode() for lines in (
            base, random_edit(rand, base, rand.choice([1, 3])),
            random_edit(rand, base, rand.choice([0, 1, 4]))))
    if base == theirs:
        return
    patch = make_patch(tmp_path, base, theirs)

    original = apply_hunks(base, patch)
    assert original.is_certain and original.after == theirs
    back = apply_hunks(theirs, patch.reversed())
    assert back.is_certain and back.after == base
    again = apply_hunks(theirs, patch)
    assert again.after == theirs or not again.is_certain

    outcome = apply_hunks(ours, patch)
    merged = merge(tmp_path, ours, base, theirs)
    if outcome.is_certain and merged is not None:
        assert outcome.after == merged
