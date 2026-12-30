

import collections
from unittest import mock

import pytest


def filter_names(folder, names, num_panes, hidden):
    # Importing these needs the fixture for resources
    from meld.dirdiff import DirDiff

    roots = [str(folder / str(pane)) for pane in range(num_panes)]
    view = mock.Mock(
        spec=DirDiff, num_panes=num_panes, text_filters=[],
        state_filters=list(DirDiff.state_actions),
        _num_hidden=collections.Counter())
    view._get_only_in_action.side_effect = (
        lambda pane: DirDiff._get_only_in_action(view, pane))
    view.get_action_state.side_effect = lambda name: name not in hidden
    view.file_compare = mock.Mock(return_value=0)
    rows = DirDiff._filter_on_state(
        view, roots, [(name,) * num_panes for name in names])
    return {row[0] for row in rows}, {
        roots.index(root): n for root, n in view._num_hidden.items()}


@pytest.mark.parametrize("num_panes, hidden, shown, num_hidden", [
    (2, [], {"0", "1", "01", "folder"}, {}),
    (2, ["folder-only-left"], {"1", "01"}, {0: 2}),
    (2, ["folder-only-right"], {"0", "01", "folder"}, {1: 1}),
    (2, ["folder-only-left", "folder-only-right"], {"01"}, {0: 2, 1: 1}),
    # With two panes, there's no middle
    (2, ["folder-only-middle"], {"0", "1", "01", "folder"}, {}),
    # Files that are missing in just one of three folders stay
    (3, ["folder-only-left"], {"1", "01", "02"}, {0: 2}),
    (3, ["folder-only-middle"], {"0", "01", "02", "folder"}, {1: 1}),
])
def test_only_on_one_side(tmp_path, num_panes, hidden, shown, num_hidden):
    names = ["0", "1", "01", "folder"] + ["02"] * (num_panes == 3)
    for pane in range(num_panes):
        (tmp_path / str(pane)).mkdir()
        for name in names:
            if str(pane) in name:
                (tmp_path / str(pane) / name).write_text("")
    (tmp_path / "0" / "folder").mkdir()

    assert filter_names(tmp_path, names, num_panes, hidden) == (
        shown, num_hidden)
