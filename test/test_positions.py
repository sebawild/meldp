
import random

import pytest

OLD = ["a", "", "one two three", "b", "", "c", "d"]


@pytest.mark.parametrize("new, position, expected", [
    # Nothing has changed
    (OLD, (3, 1), (3, 1)),
    # New or missing lines further up, and further down
    (["x", "y", *OLD], (3, 1), (5, 1)),
    (OLD[1:], (3, 1), (2, 1)),
    ([*OLD, "x"], (3, 1), (3, 1)),
    (OLD[:4], (3, 1), (3, 1)),
    # The line itself has changed, before or after the cursor
    (["x", *OLD[:2], "one two four", *OLD[3:]], (2, 5), (3, 5)),
    ([*OLD[:2], "zero one two three", *OLD[3:]], (2, 9), (2, 14)),
    ([*OLD[:2], "one", *OLD[3:]], (2, 9), (2, 3)),
    # It's gone
    ([*OLD[:2], *OLD[3:]], (2, 9), (2, 1)),
    (OLD[:3], (6, 1), (2, 1)),
    # Someone has moved it
    ([*OLD[3:], *OLD[:3]], (2, 9), (6, 9)),
    ([""], (3, 1), (0, 0)),
])
def test_find(new, position, expected):
    from meld.positions import PositionMap

    assert PositionMap(OLD, new).find(position) == expected


@pytest.mark.parametrize("seed", range(20))
def test_find_in_random_texts(seed):
    """Every result exists, and lines that are still there are found"""
    from meld.positions import PositionMap

    rand = random.Random(seed)
    words = ["", "a", "b b", "c c c", "one two three"]
    old = [rand.choice(words) + "!" * (i % 3) for i in range(40)]
    new = []
    for line in old:
        choice = rand.random()
        if choice < 0.2:
            new.append(rand.choice(words))
        if choice > 0.1:
            new.append(line if choice > 0.2 else line + " more")
    new = new or [""]
    positions = PositionMap(old, new)
    lines = [positions.find_line(i) for i in range(len(old))]
    assert lines == sorted(lines)
    for i, line in enumerate(old):
        for column in range(len(line) + 1):
            found, new_column = positions.find((i, column))
            assert 0 <= found < len(new)
            assert 0 <= new_column <= len(new[found])
    marked = [*old[:20], "a unique line", *old[20:]]
    changed = [*new, "a unique line", *new]
    found, column = PositionMap(marked, changed).find((20, 3))
    assert changed[found] == "a unique line" and column == 3
