
import random
import unittest
from unittest import mock

import pytest

from meld.matchers import myers
from meld.matchers.helpers import CachedSequenceMatcher


class MatchersTests(unittest.TestCase):

    def test_basic_matcher(self):
        a = list('abcbdefgabcdefg')
        b = list('gfabcdefcd')
        r = [(0, 2, 3), (4, 5, 3), (10, 8, 2), (15, 10, 0)]
        matcher = myers.MyersSequenceMatcher(None, a, b)
        blocks = matcher.get_matching_blocks()
        self.assertEqual(blocks, r)

    def test_postprocessing_cleanup(self):
        a = list('abcfabgcd')
        b = list('afabcgabgcabcd')
        r = [(0, 2, 3), (4, 6, 3), (7, 12, 2), (9, 14, 0)]
        matcher = myers.MyersSequenceMatcher(None, a, b)
        blocks = matcher.get_matching_blocks()
        self.assertEqual(blocks, r)

    def test_inline_matcher(self):
        a = 'red, blue, yellow, white'
        b = 'black green, hue, white'
        r = [(17, 16, 7), (24, 23, 0)]
        matcher = myers.InlineMyersSequenceMatcher(None, a, b)
        blocks = matcher.get_matching_blocks()
        self.assertEqual(blocks, r)

    def test_sync_point_matcher0(self):
        a = list('012a3456c789')
        b = list('0a3412b5678')
        r = [(0, 0, 1), (3, 1, 3), (6, 7, 2), (9, 9, 2), (12, 11, 0)]
        matcher = myers.SyncPointMyersSequenceMatcher(None, a, b)
        blocks = matcher.get_matching_blocks()
        self.assertEqual(blocks, r)

    def test_sync_point_matcher2(self):
        a = list('012a3456c789')
        b = list('0a3412b5678')
        r = [(0, 0, 1), (1, 4, 2), (6, 7, 2), (9, 9, 2), (12, 11, 0)]
        matcher = myers.SyncPointMyersSequenceMatcher(None, a, b, [(3, 6)])
        blocks = matcher.get_matching_blocks()
        self.assertEqual(blocks, r)

    def test_sync_point_matcher3(self):
        a = list('012a3456c789')
        b = list('02a341b5678')
        r = [(0, 0, 1), (2, 1, 1), (3, 2, 3), (9, 9, 2), (12, 11, 0)]
        matcher = myers.SyncPointMyersSequenceMatcher(
            None, a, b, [(3, 2), (8, 6)])
        blocks = matcher.get_matching_blocks()
        self.assertEqual(blocks, r)


def test_nothing_happens_after_stopping():
    scheduler = mock.Mock()
    matcher = CachedSequenceMatcher(scheduler)
    callback = mock.Mock()
    matcher.enqueue_task(("a", "b"), callback)
    matcher.stop()
    matcher.enqueue_task(("a", "c"), callback)
    assert not matcher.check_results()
    assert scheduler.add_task.call_count == 1


def get_marked(a, b):
    chunks = myers.WordMyersSequenceMatcher(None, a, b).get_opcodes()
    return [
        (a[chunk.start_a:chunk.end_a], b[chunk.start_b:chunk.end_b])
        for chunk in chunks if chunk.tag != "equal"]


@pytest.mark.parametrize("a, b, marked", [
    ("uses three lemmas", "uses two lemmas", [("three", "two")]),
    # Nothing to mark on one side
    ("a stable sort", "a stable, sort", [("", ",")]),
    (r"\cite{Knuth98}", r"\cite{Knuth1998}", [("Knuth98", "Knuth1998")]),
    (r"by \cref{a}", r"by \Cref{a}", [(r"\cref", r"\Cref")]),
    (r"$n \log n$", r"$n \log_2 n$", [("", "_2")]),
    (r"a\\b", r"a\\c", [("b", "c")]),
    (r"5\% a", r"5\_ a", [(r"\%", r"\_")]),
    ("I don't", "I can't", [("don't", "can't")]),
    ("the naïve way", "the nai\u0308ve way", [("naïve", "nai\u0308ve")]),
    ("漢字仮名", "漢語仮名", [("字", "語")]),
    # Spaces don't count as much as words
    ("we refer the reader to the survey for a detailed account of the history",
     "for a detailed account of the history, we refer to the survey",
     [("we refer the reader to the survey ", ""),
      ("", ", we refer to the survey")]),
    ("a  b", "a b", [(" ", "")]),
    (" ", "\n", [(" ", "\n")]),
    ("one\r\ntwo", "one\ntwo", [("\r\n", "\n")]),
    ("", "new", [("", "new")]),
    ("same", "same", []),
])
def test_word_matcher(a, b, marked):
    assert get_marked(a, b) == marked


def test_word_matcher_is_complete():
    rand = random.Random(1)
    pieces = [
        "a", "b", "ab", " ", " ", "\n", "\r\n", "\\", "_", "'", ",", "1", "é",
        "e\u0301", "\u0301", "漢", "😀"]
    for _ in range(3000):
        a, b = (
            "".join(rand.choices(pieces, k=rand.randrange(25)))
            for _ in range(2))
        assert "".join(myers.WordMyersSequenceMatcher.split(a)) == a
        end_a = end_b = 0
        for chunk in myers.WordMyersSequenceMatcher(None, a, b).get_opcodes():
            # Together, the parts are the texts, and equal parts are equal
            assert (chunk.start_a, chunk.start_b) == (end_a, end_b)
            _, start_a, end_a, start_b, end_b = chunk
            assert end_a > start_a or end_b > start_b
            if chunk.tag == "equal":
                assert a[start_a:end_a] == b[start_b:end_b]
        assert (end_a, end_b) == (len(a), len(b))


def test_letters_and_words_are_cached_separately():
    matcher = CachedSequenceMatcher(mock.Mock())
    matcher.cache["a", "b", False] = ["letters", 0]
    matcher.cache["a", "b", True] = ["words", 0]
    callback = mock.Mock()
    with mock.patch(
            "meld.matchers.helpers.GLib.idle_add", lambda func: func()):
        matcher.match("a", "b", callback)
        matcher.match("a", "b", callback, whole_words=True)
    assert callback.mock_calls == [mock.call("letters"), mock.call("words")]
