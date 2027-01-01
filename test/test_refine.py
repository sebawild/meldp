
import random
import time

import pytest

from meld.refine import (
    Piece,
    apply_cuts,
    find_line_cut,
    find_text_cut,
    find_words,
    group_words,
    map_line,
    map_lines,
    map_words,
    match_lines,
)


def split(text):
    return text.split("\n") if text else []


OLD = split(
    "\\begin{itemize}\n"
    "  \\item it is simple\n"
    "  \\item it uses existing runs\n"
    "some old line\n"
    "another one\n"
    "The proof is in the appendix.")
NEW = split(
    "\\begin{enumerate}\n"
    "  \\item it is very simple\n"
    "  \\item it uses all existing runs\n"
    "The proof is in the full version.")


@pytest.mark.parametrize("cuts, expected", [
    ([], [(0, 4, 0, 6)]),
    ([(2, 3)], [(0, 2, 0, 3), (2, 4, 3, 6)]),
    ([(3, 3), (2, 3)], [(0, 2, 0, 3), (2, 3, 3, 3), (3, 4, 3, 6)]),
    # These don't go through
    ([(0, 0), (4, 6), (5, 3), (2, 7)], [(0, 4, 0, 6)]),
    # The second one doesn't fit after the first one
    ([(1, 3), (2, 2)], [(0, 1, 0, 3), (1, 4, 3, 6)]),
])
def test_apply_cuts(cuts, expected):
    assert apply_cuts(Piece(0, 4, 0, 6), cuts) == expected


def test_match_lines():
    assert match_lines(tuple(OLD), tuple(NEW)) == [(0, 0), (1, 1), (2, 2), (5, 3)]
    assert match_lines(("",), ("",)) == [(0, 0)]


@pytest.mark.parametrize("a, b, cut", [
    (OLD, NEW, (2, 2)),
    # New or deleted lines: in half, but rather between paragraphs
    (split("1\n2\n3\n4"), [], (2, 0)),
    ([], split("1\n2\n3\n4"), (0, 2)),
    (split("1\n2\n3\n4\n\n5\n6"), [], (5, 0)),
    (split("a\nb\n\\begin{x}\nc\nd\ne\nf"), [], (2, 0)),
    # Nothing in common
    (split("one\ntwo"), split("3\n4\n5\n6"), (1, 2)),
    (["one"], split("3\n4\n5"), (1, 1)),
    (split("one two three four\nfive six seven"),
     split("one two\nthree four\nfive six\nseven"), (1, 2)),
    # One word is on the other side of the cut, but that's easy to see
    (split("we show that the sort\nis stable in the\nworst case and never\nslow"),
     split("we show that our sort\nis stable in the worst\ncase and never\nslow"),
     (2, 2)),
    # Words are better than lines here
    (split("in this section we show that the sort is always stable, even in the\n"
           "worst case, and never needs more than one extra pass over the input"),
     split("in this new section we show\n"
           "that the sort is always stable, even in the worst case, and never\n"
           "needs more than one extra pass over the input"), None),
    (["one"], ["two"], None),
    ([], ["two"], None),
])
def test_find_line_cut(a, b, cut):
    assert find_line_cut(a, b) == cut


@pytest.mark.parametrize("line, expected", [
    (0, 0), (1, 1), (2, 2), (3, 3), (4, 3), (5, 3), (6, 4)])
def test_map_line(line, expected):
    assert map_line(OLD, NEW, line) == expected


@pytest.mark.parametrize("start, end, expected", [
    (1, 2, (1, 2)), (0, 3, (0, 3)), (0, 6, (0, 4)),
    # These lines have no counterpart
    (3, 5, (3, 3)), (3, 4, (3, 3)), (2, 4, (2, 3)), (4, 6, (3, 4)),
])
def test_map_lines(start, end, expected):
    assert map_lines(OLD, NEW, start, end) == expected


def test_map_lines_keeps_what_is_unclear():
    """What isn't a version of the selected lines isn't replaced"""
    a, b = split("x = 1\nfoo\nbar\ny = 2"), split("x = 2\nbaz\ny = 3")
    assert map_lines(a, b, 1, 3) == (1, 2)
    assert map_lines(a, b, 1, 2) == (1, 1)
    assert map_lines(a, b, 2, 3) == (2, 2)
    assert map_lines(a, b, 2, 4) == (2, 3)


def test_map_lines_by_position():
    a, b = split("x = 1\nfoo\nbar\ny = 2"), split("w\nx = 2\nbaz\nqux\ny = 3")
    assert map_lines(a, b, 1, 2) == (2, 3)
    assert map_lines(a, b, 2, 3) == (3, 4)
    assert map_lines(a, b, 0, 2) == (1, 3)
    assert map_lines(b, a, 3, 5) == (2, 4)


TIKZ = r"\draw (0,0) -- (1,1) node {a};", r"\draw (0,0) -- (2,1) -- (3,3) node {b};"


@pytest.mark.parametrize("selected, source, target", [
    ("1,1", "1,1", "2,1"), ("(1,1)", "(1,1)", "(2,1)"),
    ("node {a}", "node {a}", "node {b}"), ("\\draw", "\\draw", "\\draw"),
])
def test_map_words(selected, source, target):
    a, b = TIKZ
    start = a.index(selected)
    piece = map_words(a, b, start, start + len(selected))
    assert a[piece.start_a:piece.end_a] == source
    assert b[piece.start_b:piece.end_b] == target


def test_map_words_takes_complete_words():
    piece = map_words("has three steps", "has two steps", 5, 8)
    assert piece == Piece(4, 9, 4, 7)


@pytest.mark.parametrize("a, b", [
    ("a b\r\nc d\r\n\r\ne", "a x\nc d\n\nf"),
    ("a x\nc d\n\nf", "a b\r\nc d\r\n\r\ne"),
])
def test_words_with_different_line_breaks(a, b):
    """Nothing gets cut inside of a line break, and these don't count"""
    assert [
        (a[p.start_a:p.end_a], b[p.start_b:p.end_b]) for p in find_words(a, b)
    ] == [(a[2], b[2]), (a[-1], b[-1])]
    for start in range(len(a) + 1):
        if a[start - 1:start + 1] == "\r\n":
            continue
        rest = map_words(a, b, start, len(a))
        assert b[:rest.start_b].split() == (
            b.split()[:len(a[:rest.start_a].split())])


@pytest.mark.parametrize("a, b, blocks", [
    # These are close to each other
    ("$G\\gets{}$Contract($G$, $e$).", "$G\\gets{}$Contract$(G,e)$.",
     [("($G$, $e$)", "$(G,e)$")]),
    ("from left to right", "from right to left",
     [("left to right", "right to left")]),
    ("at (0,0)", "at (1,1)", [("0,0", "1,1")]),
    ("a new, fast way", "an old, slow way", [("a new, fast", "an old, slow")]),
    # These aren't
    ("(0,0) -- (1,1)", "(0,1) -- (2,1)", [("0", "1"), ("1", "2")]),
    ("Runs are reversed.", "Runs get reversed in place.",
     [("are", "get"), ("", " in place")]),
    # Nothing ends between two brackets
    ("Let $V=\\{u,v\\}$ with cost $c(e)$", "Let $G=(\\{u,v\\},E')$ with cost $c'(e)$",
     [("V=\\{u,v\\}", "G=(\\{u,v\\},E')"), ("", "'")]),
    ("it is always stable", "it is \\emph{always} stable",
     [("always", "\\emph{always}")]),
    ("it is $always$ stable", "it is always stable", [("$always$", "always")]),
    ("as **always** and even now", "as always and even then",
     [("**always**", "always"), ("now", "then")]),
    ("see `merge_runs` and x*y", "see merge_runs and x*z",
     [("`merge_runs`", "merge_runs"), ("y", "z")]),
    # Half-open intervals, and escaped characters
    ("$[0,1]$ or always $[2,3]$", "$[0,1)$ or always $[2,4]$",
     [("]", ")"), ("3", "4")]),
    ("one \\$ for always more", "one for always more \\$",
     [("\\$ ", ""), ("", " \\$")]),
    # Nothing goes on in the next line
    ("(one more\ntwo", "one more\n)two", [("(", ""), ("", ")")]),
    ("one x\ntwo", "1 x\n2", [("one", "1"), ("two", "2")]),
])
def test_group_words(a, b, blocks):
    words = find_words(a, b)
    groups = group_words(a, b, tuple(words))
    assert [
        (a[p.start_a:p.end_a], b[p.start_b:p.end_b]) for p in groups] == blocks
    # Nothing gets lost, and it's possible to go on with the words
    for word in words:
        assert sum(word.is_in(group) for group in groups) == 1


def test_grouping_many_words():
    """This has to be fast enough for doing it after each key"""
    part = "( x y z and some more words "
    a = part * 2000
    b = a.replace("(", "[")
    words = tuple(
        Piece(i, i + 1, i, i + 1) for i in range(0, len(a), len(part)))
    start = time.monotonic()
    assert group_words(a, b, words) == list(words)
    assert time.monotonic() - start < 2


def test_large_texts():
    """Lines are found first, so this doesn't take long"""
    rand = random.Random(2)
    lines = [
        " ".join(rand.choices("abcdefghijklmnopqrstuvwxyz", k=40)) + "\n"
        for _ in range(150)]
    a = "".join(lines)
    b = "".join(
        line.replace("a", "x") for i, line in enumerate(lines) if i % 10)
    words = find_words(a, b)
    assert len(words) > 20
    text, shift = a, 0
    for p in words:
        assert p.end_a - p.start_a < 100
        new = b[p.start_b:p.end_b]
        text = text[:p.start_a + shift] + new + text[p.end_a + shift:]
        shift += len(new) - (p.end_a - p.start_a)
    assert text == b
    # Above some limit, it's just one change
    assert find_words(a * 50, b * 50) == [Piece(0, len(a) * 50, 0, len(b) * 50)]
    many = ["x y z"] * 300
    assert map_lines(many, [*many, "x"], 10, 20) == (10, 20)


@pytest.mark.parametrize("a, b, selected, source, target", [
    # Without the blank, this would become "the longruns"
    ("Sort the long runs", "Sort the runs", "long", "long ", ""),
    ("Sort the runs here", "Sort the runs", "here", " here", ""),
    ("Sort the long runs", "Sort the runs", "the long", "the long ", "the "),
    ("Sort the very long runs", "Sort the runs", "very", "very", ""),
    ("one.\nnew\ntwo", "one.\ntwo", "new", "new\n", ""),
])
def test_map_words_takes_blanks_around_new_words(
        a, b, selected, source, target):
    start = a.index(selected)
    piece = map_words(a, b, start, start + len(selected))
    assert a[piece.start_a:piece.end_a] == source
    assert b[piece.start_b:piece.end_b] == target


def test_map_words_after_a_line_break():
    """Equal text has an exact counterpart, whatever it starts with"""
    a = "one left\ntwo left\nthree left\n"
    b = "one old\ntwo old\nthree old\n"
    piece = map_words(a, b, a.index("two"), a.rindex(" left"))
    assert b[piece.start_b:piece.end_b] == "two old\nthree"


def test_map_words_inserts():
    a, b = "one, two, three", "one, three"
    assert map_words(a, b, 5, 9) == Piece(5, 10, 5, 5)


@pytest.mark.parametrize("text, first", [
    ("One is here. Two is there.", "One is here."),
    ("one two three four", "one two"),
    ("one", None), ("  one  ", None), ("", None),
    ("(0,0) -- (1,1) -- (2,2) -- (3,3)", "(0,0) -- (1,1)"),
    ("a+b", "a"),
])
def test_find_text_cut(text, first):
    cut = find_text_cut(text)
    assert (text[:cut] if cut is not None else None) == first


def test_pieces_make_up_the_whole():
    """Whatever gets cut, the pieces always lead to the other side"""
    rand = random.Random(1)
    words = ["a", "b", "ab", " ", " ", "\n", "\n", ", ", "\\x", "{", "}", "é"]
    for _ in range(400):
        texts = [
            "".join(rand.choices(words, k=rand.randrange(40)))
            for _ in range(2)]
        pieces = [Piece(0, len(split(texts[0])), 0, len(split(texts[1])))]
        a, b = (split(text) for text in texts)
        for _ in range(6):
            i = rand.randrange(len(pieces))
            p = pieces[i]
            cut = find_line_cut(a[p.start_a:p.end_a], b[p.start_b:p.end_b])
            if cut:
                parts = apply_cuts(
                    p, [(cut[0] + p.start_a, cut[1] + p.start_b)])
                assert len(parts) == 2
                pieces[i:i + 1] = parts
        assert pieces[0][0] == pieces[0][2] == 0
        assert pieces[-1][1::2] == (len(a), len(b))
        assert all(
            (x.end_a, x.end_b) == (y.start_a, y.start_b)
            for x, y in zip(pieces, pieces[1:]))

        # Take over all words, one after the other, in any order
        text, target = texts
        for _ in range(200):
            found = find_words(text, target)
            if not found:
                break
            p = rand.choice(found)
            text = (
                text[:p.start_a] + target[p.start_b:p.end_b] + text[p.end_a:])
        assert text == target

        for _ in range(5):
            start, end = sorted(rand.randrange(len(a) + 1) for _ in range(2))
            x, y = map_lines(a, b, start, end)
            assert 0 <= x <= y <= len(b)
            start, end = sorted(
                rand.randrange(len(texts[0]) + 1) for _ in range(2))
            p = map_words(*texts, start, end)
            assert 0 <= p.start_a <= start <= end <= p.end_a <= len(texts[0])
            assert 0 <= p.start_b <= p.end_b <= len(texts[1])
