
from unittest import mock

import pytest

from meld.meldbuffer import (
    BufferDeletionAction,
    BufferInsertionAction,
    MeldBuffer,
)
from meld.undo import UndoSequence

TEXT = "0\n1\n2\n3\n4\n"


@pytest.fixture
def buf():
    with mock.patch("meld.meldbuffer.bind_settings", mock.DEFAULT):
        buf = MeldBuffer()
    buf.set_text(TEXT)
    buf.undo_sequence = UndoSequence([buf])
    buf.connect("insert-text", lambda buf, it, text, _length: (
        buf.undo_sequence.add_action(
            BufferInsertionAction(buf, it.get_offset(), text))))
    buf.connect("delete-range", lambda buf, start, end: (
        buf.undo_sequence.add_action(BufferDeletionAction(
            buf, start.get_offset(), buf.get_text(start, end, False)))))
    return buf


def get_text(buf):
    return buf.get_text(*buf.get_bounds(), False)


def edit(buf, start, end, text):
    buf.begin_user_action()
    position = buf.get_iter_at_offset(start)
    buf.delete(position, buf.get_iter_at_offset(end))
    buf.insert(position, text)
    buf.end_user_action()


@pytest.mark.parametrize("start, end", [
    (0, 10), (0, 4), (0, 6), (4, 6), (5, 7), (6, 10), (2, 4), (4, 8)])
@pytest.mark.parametrize("text", ["", "new", "new\nlines\n"])
def test_anchors(buf, start, end, text):
    positions = 4, 6
    buf.anchors = [
        buf.create_mark(None, buf.get_iter_at_offset(position), is_start)
        for position, is_start in zip(positions, (True, False))]

    def get_positions():
        return tuple(
            buf.get_iter_at_mark(mark).get_offset() for mark in buf.anchors)

    # Whoever wants to know about new text already gets the right positions
    seen = []
    buf.connect_after("insert-text", lambda *args: seen.append(get_positions()))

    edit(buf, start, end, text)
    after = get_text(buf), get_positions()
    for _ in range(2):
        buf.undo_sequence.undo()
        assert get_text(buf) == TEXT
        assert get_positions() == positions
        assert seen[-1] == positions
        buf.undo_sequence.redo()
        assert (get_text(buf), get_positions()) == after


def test_unsaved_buffer(buf):
    states = []
    buf.undo_sequence.connect(
        "checkpointed", lambda sequence, buf, saved: states.append(saved))
    edit(buf, 0, 2, "a\n")
    buf.undo_sequence.undo()
    assert states == [False, True]

    # Now there's no version on the disk that this could be the same as
    buf.undo_sequence.clear()
    buf.undo_sequence.forget_checkpoint(buf)
    states.clear()
    edit(buf, 0, 2, "a\n")
    buf.undo_sequence.undo()
    assert states == []

    buf.undo_sequence.checkpoint(buf)
    edit(buf, 0, 2, "a\n")
    buf.undo_sequence.undo()
    assert states == [True, False, True]


def test_has_actions_for(buf):
    with mock.patch("meld.meldbuffer.bind_settings", mock.DEFAULT):
        other = MeldBuffer()
    sequence = buf.undo_sequence
    assert not sequence.has_actions_for(buf)
    sequence.begin_group()
    sequence.begin_group()
    buf.insert(buf.get_start_iter(), "a")
    sequence.end_group()
    buf.insert(buf.get_start_iter(), "b")
    sequence.end_group()
    assert sequence.has_actions_for(buf)
    assert not sequence.has_actions_for(other)
