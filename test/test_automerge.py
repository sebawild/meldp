
import random
import subprocess
from unittest import mock

import pytest

from meld import automerge
from meld.textformat import TextFormat


def git_merge(folder, versions, *options):
    for name, content in zip(("left", "base", "right"), versions):
        (folder / name).write_bytes(content)
    return subprocess.run(
        ["git", "merge-file", "--stdout", *options, "left", "base", "right"],
        cwd=folder, capture_output=True).stdout


def merge(*versions):
    return automerge.merge(*(TextFormat(version) for version in versions))


def locate(conflict, text):
    """Get the number of the first line of a conflict, and its lines"""
    start, end = conflict.start, conflict.end
    first, lines = conflict.split(
        text[start:end], text[:start][-1:] in ("", "\n"), end == len(text))
    return text.count("\n", 0, start) + first, lines


def decide(result, side):
    """Take the same version for all conflicts"""
    lines = result.format.text.split("\n")
    for conflict in reversed(result.conflicts):
        first, before = locate(conflict, result.format.text)
        lines[first:first + len(before)] = conflict.versions[side]
    return "\n".join(lines)


def compare(result, versions):
    """Get all differences, with None if one of the sides has none there"""
    regions = []
    for conflict in result.conflicts:
        first, lines = locate(conflict, result.format.text)
        assert conflict.is_open(lines)
        regions.append((
            (first, first + len(lines)), conflict.left, conflict.right))
    differ = automerge.MergeDiffer()
    differ.find_conflicts = lambda: regions
    texts = [TextFormat(version).text for version in versions]
    texts[1] = result.format.text
    lines = [text.split("\n") for text in texts]
    for _step in differ.set_sequences_iter(lines):
        pass
    return differ, lines


def random_versions(seed):
    """Get three versions with lots of repetition, which is what's difficult"""
    rand = random.Random(seed)

    def lines(count):
        return [rand.choice(["", "", "a", "b", "c", "}"]) for _ in range(count)]

    def edit(text):
        text = list(text)
        for _ in range(rand.randint(1, 4)):
            i = rand.randint(0, len(text))
            text[i:i + rand.choice([0, 0, 1, 3])] = lines(rand.choice([0, 1, 3]))
        return text

    base = lines(rand.choice([0, 5, 20]))
    return ["".join(line + "\n" for line in text).encode()[
        :None if rand.random() < 0.8 else -1]
        for text in (edit(base), base, edit(base))]


@pytest.mark.parametrize("seed", range(60))
def test_like_git(tmp_path, seed):
    versions = random_versions(seed)
    result = merge(*versions)
    for side, option in enumerate(("--ours", "--theirs")):
        expected = git_merge(tmp_path, versions, option)
        assert decide(result, side) == TextFormat(expected).text
    if not result.conflicts:
        assert result.format.content.rstrip(b"\n") == (
            git_merge(tmp_path, versions).rstrip(b"\n"))

    # Each conflict is a single one on the screen as well, and nothing else is
    differ, lines = compare(result, versions)
    assert len(differ.conflicts) == len(result.conflicts)
    for i, conflict in zip(differ.conflicts, result.conflicts):
        for chunk, text, expected in zip(
                differ._merge_cache[i], lines[::2], conflict.versions):
            assert chunk.tag == "conflict"
            assert text[chunk.start_b:chunk.end_b] == (expected or (
                [""] if text == [""] else []))
        line = differ._merge_cache[i][0].start_a
        assert differ.locate_chunk(1, line)[0] == i

    # All other lines are the same, also next to the conflicts
    for side, text in enumerate(lines[::2]):
        position = (0, 0)
        for chunks in differ._merge_cache:
            chunk = chunks[side]
            if not chunk:
                continue
            start = chunk.start_a, chunk.start_b
            assert start != position or start == (0, 0)
            assert lines[1][position[0]:start[0]] == text[position[1]:start[1]]
            position = chunk.end_a, chunk.end_b
        assert lines[1][position[0]:] == text[position[1]:]


@pytest.mark.parametrize("left, base, right, expected, conflicts", [
    # Changes in different places
    (b"a1\nb\nc\n", b"a\nb\nc\n", b"a\nb\nc2\n", b"a1\nb\nc2\n", []),
    # The same change
    (b"a1\nb\n", b"a\nb\n", b"a1\nb\n", b"a1\nb\n", []),
    # Part of it is the same
    (b"x\na1\n", b"a\n", b"x\na2\n", b"x\na\n", [["a"]]),
    # Changes next to each other
    (b"a1\nb\n", b"a\nb\n", b"a\nb2\n", b"a\nb\n", [["a", "b"]]),
    # New lines in the same place
    (b"a\n1\nb\n", b"a\nb\n", b"a\n2\nb\n", b"a\nb\n", [[]]),
    (b"a\n1\n", b"a\n", b"a\n2\n", b"a\n", [[]]),
    # Someone has deleted what the other one has changed, or the whole file
    (b"a\nc\n", b"a\nb\nc\n", b"a\nb2\nc\n", b"a\nb\nc\n", [["b"]]),
    (b"", b"a\nb\nc\nd\n", b"a1\nb\nc\nd1\n", b"a\nb\nc\nd\n",
     [["a", "b", "c", "d"]]),
    (b"", b"a\n", b"a\n", b"", []),
    # Both have added the file. On the screen, there's always a line.
    (b"a\n1\nb\n", b"", b"a\n2\nb\n", b"a\nb\n", [[]]),
    (b"1\n", b"", b"2\n", b"", [[""]]),
    # All line endings stay as they are
    (b"a1\r\nb\nc\r\nd\n", b"a\r\nb\nc\r\nd\n", b"a\r\nb\nc\r\nd2\r\n",
     b"a1\r\nb\nc\r\nd2\r\n", []),
    (b"a1\nb\nc", b"a\nb\nc", b"a\nb\nc", b"a1\nb\nc", []),
    (b"a\nb\nc\n", b"a\nb\nc", b"a2\nb\nc", b"a2\nb\nc\n", []),
    # These aren't conflicts, whatever they look like
    (b"<<<<<<< a\n=======\nb\n", b"<<<<<<< a\n=======\n",
     b">>>>>>> b\n<<<<<<< a\n=======\n",
     b">>>>>>> b\n<<<<<<< a\n=======\nb\n", []),
])
def test_merge(left, base, right, expected, conflicts):
    result = merge(left, base, right)
    assert result.format.content == expected
    assert [conflict.before for conflict in result.conflicts] == conflicts


def test_charsets():
    left, base, right = (
        text.encode("latin-1") for text in ("ä1\nb\nc\n", "ä\nb\nc\n", "ä\nb\nc2\n"))
    versions = [TextFormat(v, "ISO-8859-15") for v in (left, base, right)]
    result = automerge.merge(*versions)
    assert result.format.content == "ä1\nb\nc2\n".encode("latin-1")
    assert result.format.charset == "ISO-8859-15"

    # Without any special characters, it doesn't matter
    ascii_version = TextFormat(b"a\nb\nc\n")
    automerge.merge(versions[0], ascii_version, ascii_version)
    with pytest.raises(automerge.MergeError):
        automerge.merge(versions[0], ascii_version, TextFormat("ü\n".encode()))


def test_no_git(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(automerge.MergeError, match="Git"):
        merge(b"a\n", b"b\n", b"c\n")


@pytest.mark.parametrize("text, starts_line, is_end, is_open", [
    ("b\n", True, False, True),
    # Something is written at the start of the next line
    ("b\nnew", True, False, True),
    # The lines after it are gone
    ("b", True, True, True),
    # There are more empty lines
    ("\nb\n\n", True, False, True),
    # One of the versions, or something else
    ("b1\n", True, False, False),
    ("", True, False, False),
    ("b\nnew\n", True, False, False),
    ("", True, True, False),
    # It's in the same line as what was before it
    ("b\n", False, False, False),
])
def test_decision(text, starts_line, is_end, is_open):
    conflict, = merge(b"a\nb1\nc\n", b"a\nb\nc\n", b"a\nc\n").conflicts
    _first, lines = conflict.split(text, starts_line, is_end)
    assert conflict.is_open(lines) == is_open


@pytest.mark.parametrize("text, is_open", [
    ("", True), (" more", True), ("\n", True), ("\n1", False), ("\nnew", False)])
def test_decision_at_the_end(text, is_open):
    conflict, = merge(b"a\n1\n", b"a\n", b"a\n2\n").conflicts
    first, lines = conflict.split(text, False, True)
    assert first == 1
    assert conflict.is_open(lines) == is_open


@pytest.mark.parametrize("options", [[], ["--diff3"], ["--zdiff3"]])
def test_undecided(tmp_path, options):
    left = b"a1\nb\nx\nc1\nd\n1\n2\n3\n\ne1"
    base = b"a\nb\nc\nd\n1\n2\n3\n\ne"
    right = b"a\nb2\nx\nc2\nd\n1\n2\n3\n\ne2"
    versions = left, base, right
    content = git_merge(tmp_path, versions, *options)
    if not content:
        pytest.skip("This needs a newer version of Git")
    assert content.count(b"<<<<<<< ") > 1
    assert automerge.is_undecided(content, *versions)
    # In the version control view, the order may be different
    assert automerge.is_undecided(content, right, base, left)

    # Now someone changes something, or solves a conflict
    assert not automerge.is_undecided(
        content.replace(b"\nd\n", b"\nd new\n"), *versions)
    assert not automerge.is_undecided(
        content.replace(b"c2\n", b"c2 new\n"), *versions)
    start = content.index(b"<<<<<<< ")
    end = content.index(b"\n", content.index(b">>>>>>> ")) + 1
    assert not automerge.is_undecided(
        content[:start] + b"a1\nb\n" + content[end:], *versions)
    assert not automerge.is_undecided(left, *versions)


class Result:
    """The result of a merge, with its conflicts, but without any widgets"""

    def __init__(self, left, base, right):
        from meld.meldbuffer import MeldBuffer

        with mock.patch("meld.meldbuffer.bind_settings", mock.DEFAULT):
            self.buffer = MeldBuffer()
        merge = automerge.merge(*(
            TextFormat(text.encode()) for text in (left, base, right)))
        self.buffer.set_text(merge.format.text)
        self.states = [
            automerge.ConflictState(conflict, *(
                self.buffer.create_mark(
                    None, self.buffer.get_iter_at_offset(offset), is_start)
                for offset, is_start in (
                    (conflict.start, True), (conflict.end, False))))
            for conflict in merge.conflicts]

    def replace(self, old, new):
        start = self.buffer.get_start_iter().forward_search(old, 0, None)[0]
        end = start.copy()
        end.forward_chars(len(old))
        self.buffer.delete(start, end)
        self.buffer.insert(start, new)

    @property
    def open_conflicts(self):
        return [
            conflict.lines
            for conflict in automerge.find_open_conflicts(self.states)]


TWO_CONFLICTS = (
    "a1\na2\nx\ny\nz\nb1\nend\n", "A1\nA2\nx\ny\nz\nB1\nend\n",
    "aa1\naa2\nx\ny\nz\nbb1\nend\n")


@pytest.mark.parametrize("new, is_partial, is_open", [
    ("A1\nA2", False, True),
    # A complete version is a decision, and so is anything typed
    ("a1\na2", False, False), ("aa1\naa2", False, False),
    ("a1\nA2", False, False),
    # But a part of a version isn't
    ("a1\nA2", True, True), ("a1\naa2", True, True), ("", True, True),
    ("a1\na2", True, False),
    # The kind of line break doesn't matter
    ("a1\r\nA2", True, True), ("a1\r\na2", True, False),
])
def test_partly_decided_conflict(new, is_partial, is_open):
    result = Result(*TWO_CONFLICTS)
    assert result.open_conflicts == [
        ((0, 2), (0, 2), (0, 2)), ((5, 6), (5, 6), (5, 6))]
    state = result.states[0]
    result.replace("A1\nA2", new)
    state.is_partial = is_partial
    assert state.is_open == is_open
    assert len(result.open_conflicts) == 1 + is_open

    action = automerge.DecisionAction(state)
    assert action.redo() == [action] and not state.is_open
    assert action.undo() == [action] and state.is_open == is_open


def test_conflicts_on_the_same_line_are_one():
    """Conflicts can't overlap in the comparison"""
    result = Result(*TWO_CONFLICTS)
    for state in result.states:
        state.is_partial = True
    assert result.open_conflicts == [
        ((0, 2), (0, 2), (0, 2)), ((5, 6), (5, 6), (5, 6))]
    result.replace("A1\nA2\nx\ny\nz\nB1", "new\ntext")
    assert result.open_conflicts == [((0, 2), (0, 6), (0, 6))]
    result.states[0].is_done = True
    assert result.open_conflicts == [((0, 2), (5, 6), (5, 6))]
