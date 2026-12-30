
import os

import pytest

from meld.misc import copy2, copytree


@pytest.fixture(autouse=True)
def trash(tmp_path_factory, monkeypatch):
    data = tmp_path_factory.mktemp("data")
    monkeypatch.setenv("XDG_DATA_HOME", str(data))

    def list_trash():
        folder = data / "Trash" / "files"
        return sorted(
            path.read_text() for path in folder.iterdir()
        ) if folder.exists() else []
    return list_trash


@pytest.fixture
def folders(tmp_path):
    left, right = tmp_path / "left", tmp_path / "right"
    for folder in (left, right):
        (folder / "sub").mkdir(parents=True)
        (folder / "sub" / "both").write_text(f"{folder.name} both")
        (folder / "sub" / f"only {folder.name}").write_text(folder.name)
    return left, right


def test_file(folders, trash):
    left, right = folders
    copy2(str(left / "sub" / "both"), str(right / "sub"))
    assert (right / "sub" / "both").read_text() == "left both"
    assert trash() == ["right both"]


def test_link_replaces_file(folders, trash):
    left, right = folders
    (left / "link").symlink_to("sub/both")
    (right / "link").write_text("precious")
    copy2(str(left / "link"), str(right))
    assert os.readlink(right / "link") == "sub/both"
    assert trash() == ["precious"]


def test_folder(folders, trash):
    left, right = folders
    (left / "sub" / "link").symlink_to("both")
    (right / "sub" / "link").symlink_to("only right")
    copytree(str(left / "sub"), str(right / "sub"))
    assert {path.name for path in (right / "sub").iterdir()} == {
        "both", "link", "only left", "only right"}
    assert os.readlink(right / "sub" / "link") == "both"
    assert (right / "sub" / "only right").read_text() == "right"
    assert trash() == ["right both"]
