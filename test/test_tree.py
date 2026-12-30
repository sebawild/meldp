
from unittest import mock

from gi.repository import Gdk


def test_update_colours():
    # Importing this needs the fixture for resources
    from meld import tree

    def scheme(brightness):
        return mock.patch(
            "meld.tree.colour_lookup_with_fallback",
            lambda name, attribute: Gdk.RGBA(brightness, 0, 0, 1))

    with scheme(0.25):
        store = tree.DiffTreeStore(2, [])
        root = store.add_entries(None, ["/a", "/b"])
        store.set_path_state(root, 0, tree.STATE_NORMAL, isdir=True)
        store.set_path_state(root, 1, tree.STATE_NEW, isdir=True)
        child = store.add_entries(root, ["/a/x", "/b/x"])
        store.set_path_state(child, 0, tree.STATE_MODIFIED)
        # The second pane has no state yet

    with scheme(0.75):
        store.update_colours()

    def colours(it):
        values = [
            store.get_value(it, store.column_index(col, pane))
            for pane in range(2) for col in (tree.COL_FG, tree.COL_TINT)]
        return [colour and colour.red for colour in values]

    assert colours(root) == [None, None, 0.75, None]
    assert colours(child) == [0.75, 0.75, None, None]
    assert store.get_value(child, store.column_index(tree.COL_TEXT, 0)) == "x"
