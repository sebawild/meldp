
import os

import pytest
from gi.repository import Gio

from meld.meldbuffer import MeldBufferData, MeldBufferState
from meld.textformat import TextFormat


@pytest.fixture
def paths(tmp_path):
    result = {}
    for name in ("base", "merged"):
        result[name] = tmp_path / name
        result[name].write_text(f"{name}\n")
    result["new"] = tmp_path / "new"
    return result


def load(data, path, text=None):
    data.reset(Gio.File.new_for_path(str(path)), MeldBufferState.LOADING)
    data.state = MeldBufferState.LOAD_FINISHED
    data.set_loaded(path.read_text()[:-1] if text is None else text)


def replace_silently(path, content):
    """Change a file in a way that its size and time stamp don't tell"""
    info = path.stat()
    assert len(content) == info.st_size
    path.write_text(content)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


def test_changes_by_others_are_noticed(paths):
    data = MeldBufferData()
    load(data, paths["base"])
    assert data.current_on_disk()
    replace_silently(paths["base"], "BASE\n")
    assert not data.current_on_disk()
    assert not data.is_gone()


def test_missing_files_are_noticed(paths):
    data = MeldBufferData()
    load(data, paths["base"])
    paths["base"].unlink()
    assert not data.current_on_disk()
    assert data.is_gone()


def test_changes_by_others_are_noticed_when_merging(paths):
    data = MeldBufferData()
    load(data, paths["base"])
    data.savefile = Gio.File.new_for_path(str(paths["merged"]))
    paths["base"].write_text("this doesn't matter\n")
    assert data.current_on_disk()
    replace_silently(paths["merged"], "MERGED\n")
    assert not data.current_on_disk()


def test_new_file_that_exists_by_now(paths):
    data = MeldBufferData()
    data.savefile = Gio.File.new_for_path(str(paths["new"]))
    assert data.current_on_disk()
    assert not data.is_gone()
    paths["new"].write_text("someone was faster\n")
    assert not data.current_on_disk()


def test_own_changes_are_fine(paths):
    data = MeldBufferData()
    load(data, paths["base"])
    paths["base"].write_text("edited\n")
    data.set_saved(TextFormat(b"edited\n"))
    assert data.current_on_disk()


def test_reloading_keeps_the_place_to_save(paths):
    """Otherwise, a merge would end up in a temporary file"""
    data = MeldBufferData()
    merged = Gio.File.new_for_path(str(paths["merged"]))
    load(data, paths["base"])
    data.savefile = merged
    load(data, paths["base"])
    assert data.gfiletarget.equal(merged)
    load(data, paths["merged"])
    assert data.savefile is None


@pytest.mark.parametrize("state, writable", [
    (MeldBufferState.LOADING, False),
    (MeldBufferState.LOAD_ERROR, False),
    (MeldBufferState.LOAD_FINISHED, True),
])
def test_only_complete_files_can_be_saved(paths, state, writable):
    data = MeldBufferData()
    load(data, paths["base"])
    data.state = state
    assert data.writable == writable


def test_file_that_changes_while_loading(paths):
    data = MeldBufferData()
    load(data, paths["base"], text="another version")
    assert data.format is None
