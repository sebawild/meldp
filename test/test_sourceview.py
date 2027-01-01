
import pytest


@pytest.mark.parametrize("parts, expected", [
    ([], []),
    ([(13, 20)], [(13, 20)]),
    # It's hard to see just one or two characters
    ([(12, 28)], [(10, 30)]),
    ([(13, 15), (17, 20)], [(13, 20)]),
    ([(13, 15), (18, 20)], [(13, 15), (18, 20)]),
    # In any order, and also within each other
    ([(22, 24), (14, 20), (15, 16)], [(14, 24)]),
    ([(10, 30), (15, 16)], [(10, 30)]),
    ([(11, 12), (14, 15)], [(10, 15)]),
])
def test_join_close_parts(parts, expected):
    from meld.sourceview import join_close_parts

    assert join_close_parts(parts, (10, 30)) == expected


@pytest.mark.parametrize("tagged, expected", [
    ([], []),
    ([(3, 5)], [(3, 5)]),
    ([(0, 4), (6, 10)], [(2, 4), (6, 8)]),
    ([(0, 2), (8, 10)], []),
    ([(0, 10)], [(2, 8)]),
    ([(2, 3), (7, 8)], [(2, 3), (7, 8)]),
])
def test_get_tagged_parts(tagged, expected):
    from gi.repository import Gtk

    from meld.sourceview import get_tagged_parts

    buf = Gtk.TextBuffer()
    buf.set_text("0123456789")
    tag = buf.create_tag("some-tag")
    for part in tagged:
        buf.apply_tag(tag, *(buf.get_iter_at_offset(x) for x in part))
    bounds = (buf.get_iter_at_offset(x) for x in (2, 8))
    assert get_tagged_parts(tag, *bounds) == expected
