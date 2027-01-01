
from unittest import mock

import pytest

from meld.matchers.diffutil import Differ
from meld.matchers.myers import DiffChunk
from meld.refine import Piece
from meld.undo import UndoSequence


class Texts:
    """Two texts with a comparison, like in FileDiff but without any widgets"""

    def __init__(self, *texts):
        from meld.meldbuffer import MeldBuffer
        from meld.splitting import Anchor, ChangeSplitter

        with mock.patch("meld.meldbuffer.bind_settings", mock.DEFAULT):
            self.buffers = [MeldBuffer() for _ in range(2)]
        for buf, text in zip(self.buffers, texts):
            buf.set_text(text)
        self.points = []
        self.undo = UndoSequence(self.buffers)
        self.splits = ChangeSplitter(
            self.buffers, self.undo,
            lambda: [(marks, Anchor.Line) for marks in self.points])
        self.differ = Differ()
        self.differ.splitter = self.splits.split_chunks
        self.update()

    def update(self):
        for _ in self.differ.set_sequences_iter(
                [self.get(pane).split("\n") for pane in range(2)]):
            pass

    def get(self, pane):
        buf = self.buffers[pane]
        return buf.get_text(*buf.get_bounds(), False)

    @property
    def changes(self):
        """What's in each change, on the left and on the right"""
        from meld.splitting import get_lines

        pieces = [
            self.splits.get_offsets(get_lines(chunk))
            for chunk, _none in self.differ.all_changes()]
        return [
            tuple(self.splits.get_text(pane, p) for pane in range(2))
            for p in pieces]

    def copy(self, index, src):
        """Copy a change, in the same way as FileDiff.replace_chunk()"""
        from meld.filediff import FileDiff

        filediff = mock.Mock(FileDiff)
        filediff.textbuffer = self.buffers
        filediff.textview = [mock.Mock(), mock.Mock()]
        filediff.splits = self.splits
        filediff._before_exchange = (
            lambda *args: FileDiff._before_exchange(filediff, *args))
        filediff._keep_positions = (
            lambda *args: FileDiff._keep_positions(filediff, *args))
        filediff._get_range = (
            lambda *args: FileDiff._get_range(filediff, *args))
        filediff._conflicts = []
        chunk = self.differ.get_chunk(index, src, 1 - src)
        FileDiff.replace_chunk(filediff, src, 1 - src, chunk)
        self.update()


@pytest.mark.parametrize("order", [(0, 0, 0), (1, 1, 0), (2, 1, 0), (2, 0, 0)])
@pytest.mark.parametrize("src", [0, 1])
@pytest.mark.parametrize("texts", [
    # New lines, in the middle and at the end
    ("a\n1\n2\n3\nz", "a\nz"), ("a\n1\n2\n3", "a"), ("1\n2\n3", ""),
    ("a\n1\n2\n3\n", "a\n"), ("1\n2\n3\nz", "z"),
    # Changed ones
    ("a\n1\n2\n3\nz", "a\nx1\nx2\nx3\nz"), ("1\n2\n3", "x1\nx2\nx3"),
])
def test_copying_parts(texts, src, order):
    """Parts stay apart, whatever happens to the other ones"""
    t = Texts(*texts)
    assert len(t.changes) == 1
    chunk = next(t.differ.all_changes())[0]
    for i in (1, 2):
        t.splits.cut_lines(
            chunk.start_b + i,
            chunk.start_a + (i if chunk.tag == "replace" else 0))
    t.update()
    parts = t.changes
    assert len(parts) == 3
    for index in order:
        t.copy(index, src)
        del parts[index]
        assert [
            tuple(x.strip("\n") for x in change) for change in t.changes
        ] == [tuple(x.strip("\n") for x in part) for part in parts]
    assert t.get(0) == t.get(1) == texts[src]


def test_undo_brings_cuts_back():
    t = Texts("a\n1\n2\nz", "a\nz")
    t.splits.cut_lines(2, 1)
    t.update()
    before = t.changes
    assert before == [("1\n", ""), ("2\n", "")]
    for buf in t.buffers:
        from meld.meldbuffer import BufferDeletionAction, BufferInsertionAction

        def on_insert(buf, it, text, _length):
            t.undo.add_action(
                BufferInsertionAction(buf, it.get_offset(), text))

        def on_delete(buf, start, end):
            t.undo.add_action(BufferDeletionAction(
                buf, start.get_offset(), buf.get_text(start, end, False)))
        buf.connect("insert-text", on_insert)
        buf.connect("delete-range", on_delete)
    t.splits.remember("context")
    t.copy(0, 1)
    assert t.changes == [("2\n", "")]
    t.undo.undo()
    assert t.splits.restore() == "context"
    t.update()
    assert t.changes == before


def get_words(t, chunk):
    return [
        tuple(t.splits.get_text(pane, p) for pane in range(2))
        for p in t.splits.get_words(chunk)]


LINES = (
    r"$G=(V,E) := {}$Contract($G$, $e$).", r"$G\gets{}$Contract$(G,e)$.")


def test_words():
    """From lines to blocks and words, and back again"""
    t = Texts(*(f"a\n{line}\nz" for line in LINES))
    chunk = DiffChunk("replace", 1, 2, 1, 2)
    assert not t.splits.has_words(chunk)
    assert t.splits.split_into_words(chunk)
    assert t.splits.has_words(chunk)
    blocks = [(r"=(V,E) := ", r"\gets"), ("($G$, $e$)", "$(G,e)$")]
    assert get_words(t, chunk) == blocks

    # Just the second block gets split
    first, second = t.splits.get_words(chunk)
    assert not t.splits.split_words(chunk, first)
    assert t.splits.split_words(chunk, second)
    words = get_words(t, chunk)
    assert words[0] == blocks[0]
    assert len(words) > 3

    assert t.splits.join_words(chunk, first) is None
    last = t.splits.get_words(chunk)[-1]
    assert t.splits.join_words(chunk, last) == second
    assert get_words(t, chunk) == blocks
    assert t.splits.join_words(chunk, second) is None

    assert t.splits.join(chunk, chunk)
    assert not t.splits.has_words(chunk)
    assert not t.splits.join(chunk, chunk)


def test_block_that_is_a_whole_line():
    """This doesn't count as a level of its own"""
    t = Texts("a\nx, y\nz", "a\nu, v\nz")
    chunk = DiffChunk("replace", 1, 2, 1, 2)
    assert t.splits.split_into_words(chunk)
    assert get_words(t, chunk) == [("x", "u"), ("y", "v")]
    assert t.splits.join_words(chunk, t.splits.get_words(chunk)[0]) is None
    assert t.splits.join(chunk, chunk)
    assert not t.splits.has_words(chunk)

    t = Texts("a\nx\nz", "a\nu\nz")
    assert not t.splits.split_into_words(chunk)


def test_single_block_in_a_line():
    """It's the only change, but still good to see before copying it"""
    t = Texts("a\nOne. Two.\nz", "a\nOne. New one. And another. Two.\nz")
    chunk = DiffChunk("replace", 1, 2, 1, 2)
    assert t.splits.split_into_words(chunk)
    (new, ) = get_words(t, chunk)
    assert new[0] == "" and new[1].strip() == "New one. And another."
    assert t.splits.split_words(chunk, t.splits.get_words(chunk)[0])
    words = t.splits.get_words(chunk)
    assert len(words) == 2
    assert t.splits.split_words(chunk, words[1])
    assert len(t.splits.get_words(chunk)) == 3
    block = t.splits.join_words(chunk, words[0])
    assert get_words(t, chunk) == [new]
    assert [block] == t.splits.get_words(chunk)


@pytest.mark.parametrize("text, parts", [
    ("One is here. Two is there.", ["One is here.", " Two is there."]),
    ("one two", ["one", " two"]),
    # There's nothing to split
    ("word", None), ("", None), (" ", None),
])
def test_words_in_new_lines(text, parts):
    t = Texts(f"a\n{text}\nz", "a\nz")
    chunk = DiffChunk("insert", 1, 1, 1, 2)
    assert t.splits.split_into_words(chunk) == bool(parts)
    assert t.splits.has_words(chunk) == bool(parts)
    if parts:
        assert get_words(t, chunk) == [(part, "") for part in parts]
        # A word doesn't get any smaller
        assert not t.splits.split_words(chunk, Piece(2, 5, 2, 2))


def test_synchronization_points_stay_with_their_lines():
    t = Texts("a\n1\n2\nz", "a\nz")
    line_z = [
        buf.create_mark(None, buf.get_iter_at_line(line))
        for buf, line in zip(t.buffers, (3, 1))]
    t.points = [line_z]
    t.copy(0, 0)
    assert [
        buf.get_iter_at_mark(mark).get_line()
        for buf, mark in zip(t.buffers, line_z)] == [3, 3]


@pytest.mark.parametrize("src, dst, expected", [
    # Text that doesn't change has fixed positions. This one is copied from
    # the middle of one place to the middle of the other.
    (0, 1, 4), (2, 1, 1),
])
def test_positions_in_texts_that_do_not_change(src, dst, expected):
    from meld.meldbuffer import MeldBuffer
    from meld.splitting import Anchor, ChangeSplitter

    with mock.patch("meld.meldbuffer.bind_settings", mock.DEFAULT):
        buffers = [MeldBuffer() for _ in range(3)]
    for buf, text in zip(buffers, ("12345678", "abcdef", "ABCDEF")):
        buf.set_text(text)
    middle = buffers[1]
    mark = middle.create_mark(None, middle.get_iter_at_offset(3), True)
    positions = [((5, mark, 2), Anchor.Character)]
    splits = ChangeSplitter(buffers, UndoSequence(buffers), lambda: positions)
    after = splits.before_exchange(src, dst, (2, 7), (1, 5))
    middle.delete(*map(middle.get_iter_at_offset, (1, 5)))
    middle.insert(middle.get_iter_at_offset(1), "34567")
    after(1, 6)
    assert middle.get_iter_at_mark(mark).get_offset() == expected


def test_position_at_the_end_of_the_last_line():
    """New lines after it come with a line break that belongs to them"""
    from meld.meldbuffer import MeldBuffer
    from meld.splitting import Anchor, ChangeSplitter

    with mock.patch("meld.meldbuffer.bind_settings", mock.DEFAULT):
        buffers = [MeldBuffer() for _ in range(2)]
    for buf, text in zip(buffers, ("a\nnew", "a")):
        buf.set_text(text)
    marks = [
        buffers[1].create_mark(None, buffers[1].get_end_iter(), is_start)
        for is_start in (True, False)]
    positions = [
        ((1, marks[0]), Anchor.LineEnd), ((5, marks[1]), Anchor.Character)]
    splits = ChangeSplitter(buffers, UndoSequence(buffers), lambda: positions)
    after = splits.before_exchange(0, 1, (2, 5), (1, 1))
    end = buffers[1].insert_at_line(1, "new")
    after(2, end.get_offset())
    assert [
        buffers[1].get_iter_at_mark(mark).get_offset() for mark in marks
    ] == [1, 5]
