
import random

import pytest

from meld.matchers.diffutil import Differ
from meld.matchers.myers import DiffChunk


def run(iterator):
    for _ in iterator:
        pass


def get_chunks(differ):
    """Get all changes as ranges of lines, from left to right"""
    return [(c[3], c[4], c[1], c[2]) for c, _none in differ.all_changes()]


def check(differ, texts):
    """Lines outside of changes are equal, so nothing can be overwritten"""
    a = b = 0
    for start_a, end_a, start_b, end_b in get_chunks(differ):
        assert start_a < end_a or start_b < end_b
        assert texts[0][a:start_a] == texts[1][b:start_b]
        a, b = end_a, end_b
    assert texts[0][a:] == texts[1][b:]


def check_point(differ, point, sizes):
    """No unchanged line is before a point on one side, and after it on the other"""
    a = b = 0
    for chunk in [*get_chunks(differ), (sizes[0], sizes[0], sizes[1], sizes[1])]:
        length = chunk[0] - a
        assert (
            a + length <= point[0] and b + length <= point[1]
            or a >= point[0] and b >= point[1]
            or point[0] - a == point[1] - b)
        a, b = chunk[1], chunk[3]


class Editor:
    """Two texts as lists of lines, and positions that move with them"""

    def __init__(self, rand):
        self.rand = rand
        self.texts = [rand.choices("abcdef", k=rand.randrange(1, 15))]
        self.texts.append([
            x if rand.random() < 0.7 else rand.choice("abcdef")
            for x in self.texts[0] if rand.random() < 0.9] or ["a"])
        self.points = []
        self.differ = Differ()

    def add_point(self):
        self.points.append([
            self.rand.randrange(len(text)) for text in self.texts])
        self.differ.syncpoints = [
            [(lambda p=p: p[1], lambda p=p: p[0])] for p in self.points]

    def edit(self):
        pane = self.rand.randrange(2)
        text = self.texts[pane]
        start = self.rand.randrange(len(text))
        size = self.rand.randrange(4)
        if self.rand.random() < 0.5:
            # As if text with line breaks gets typed into a line
            text[start:start + 1] = self.rand.choices("abcdef", k=size + 1)
        else:
            size = -min(size, len(text) - start - 1)
            text[start:start + 1 - size] = self.rand.choices("abcdef")
        for point in self.points:
            if size >= 0 and point[pane] > start:
                point[pane] += size
            elif size < 0 and point[pane] > start:
                point[pane] = max(start, point[pane] + size)
        self.differ.change_sequence(pane, start, size, self.texts)


@pytest.mark.parametrize("num_points", [0, 1, 3])
def test_editing(num_points):
    """The comparison is always up to date, also with synchronization points"""
    rand = random.Random(num_points)
    for _ in range(150):
        editor = Editor(rand)
        for _ in range(num_points):
            editor.add_point()
        run(editor.differ.set_sequences_iter(editor.texts))
        check(editor.differ, editor.texts)
        for _ in range(15):
            editor.edit()
            check(editor.differ, editor.texts)
            if num_points == 1:
                check_point(
                    editor.differ, editor.points[0], [len(x) for x in editor.texts])


def test_crossed_points_are_ignored():
    differ = Differ()
    differ.syncpoints = [
        [(lambda: 1, lambda: 3)], [(lambda: 2, lambda: 2)],
        [(lambda: 3, lambda: 3)]]
    texts = [list("abcd"), list("abcd")]
    run(differ.set_sequences_iter(texts))
    check(differ, texts)


def test_splitter():
    """Changes can be cut into smaller ones, and it's known which one is where"""
    differ = Differ()
    texts = [list("a1234z"), list("axyz")]
    run(differ.set_sequences_iter(texts))
    assert get_chunks(differ) == [(1, 5, 1, 3)]

    parts = [
        DiffChunk("replace", 1, 2, 1, 3), DiffChunk("replace", 2, 3, 3, 4),
        DiffChunk("insert", 3, 3, 4, 5)]
    differ.splitter = lambda chunks: parts if len(chunks) == 1 else chunks
    differ.update_splits(texts)
    assert get_chunks(differ) == [(1, 3, 1, 2), (3, 4, 2, 3), (4, 5, 3, 3)]
    check(differ, texts)
    for i, part in enumerate(parts):
        assert differ.find_index((part, None)) == i
        assert differ.has_chunk(0, part)
        assert differ.get_merged_chunk(i) == (part, None)
    assert differ.find_index((DiffChunk("replace", 1, 3, 1, 5), None)) is None
    assert differ.diff_count() == 3
    # All of them are found around a line that several ones are next to
    assert list(differ.single_changes(1, (3, 3))) == parts[1:]
    assert list(differ.single_changes(0, (3, 3))) == [
        DiffChunk("replace", 1, 3, 1, 2), DiffChunk("replace", 3, 4, 2, 3)]
