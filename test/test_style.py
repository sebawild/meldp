
from pathlib import Path
from xml.etree import ElementTree

import pytest
from gi.repository import Gdk, GtkSource

from meld import style

STYLES = Path(__file__).parent.parent / "data" / "styles"


def parse(text):
    colour = Gdk.RGBA()
    assert colour.parse(text)
    return colour


def get_luminance(colour):
    red, green, blue = (
        value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        for value in (colour.red, colour.green, colour.blue))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def get_contrast(*colours):
    """Get the contrast of two colours as defined by the WCAG, from 1 to 21"""
    dark, bright = sorted(map(get_luminance, colours))
    return (bright + 0.05) / (dark + 0.05)


@pytest.mark.parametrize("line, word", [
    ("meld:replace", "meld:inline"), ("meld:conflict", "meld:inline-conflict")])
def test_changed_words_in_the_dark(line, word):
    tree = ElementTree.parse(STYLES / "meld-dark.style-scheme.xml.in")
    styles = {node.get("name"): node for node in tree.iter("style")}
    line = parse(styles[line].get("background"))
    background = parse(styles[word].get("background"))
    text = parse(styles[word].get("foreground"))

    # It's a rule of thumb that 3 is what it takes to tell two areas apart, and
    # 4.5 for text
    assert get_contrast(line, background) >= 3
    assert get_contrast(text, background) >= 4.5

    # The change with the cursor gets a different background
    overlay = parse(
        styles["meld:current-chunk-highlight"].get("background").lstrip("#"))
    current = Gdk.RGBA(*(
        overlay.alpha * getattr(overlay, name)
        + (1 - overlay.alpha) * getattr(line, name)
        for name in ("red", "green", "blue")))
    assert get_contrast(current, background) >= 2.75


@pytest.fixture
def set_schemes(monkeypatch, tmp_path):
    def set_schemes(**schemes):
        for name, styles in schemes.items():
            (tmp_path / f"{name}.xml").write_text(
                f'<style-scheme id="{name}" name="{name}" version="1.0">'
                f'{styles}</style-scheme>')
        manager = GtkSource.StyleSchemeManager()
        manager.set_search_path([str(tmp_path)])
        monkeypatch.setattr(style, "style_scheme", manager.get_scheme("user"))
        monkeypatch.setattr(
            style, "base_style_scheme", manager.get_scheme("base"))
    return set_schemes


BASE = (
    '<style name="meld:inline" background="#000001" foreground="#000002"/>'
    '<style name="meld:inline-conflict" background="#000003"'
    ' foreground="#000004"/>')


@pytest.mark.parametrize("user, words, conflicts", [
    ("", ("#000001", "#000002"), ("#000003", "#000004")),
    # If a scheme has its own colours, then these belong together
    ('<style name="meld:inline" background="#0000f1"/>',
     ("#0000f1", None), ("#0000f1", None)),
    ('<style name="meld:inline" background="#0000f1" foreground="#0000f2"/>'
     '<style name="meld:inline-conflict" background="#0000f3"/>',
     ("#0000f1", "#0000f2"), ("#0000f3", None)),
])
def test_text_colours(set_schemes, user, words, conflicts):
    set_schemes(user=user, base=BASE)
    for names, expected in (
            (["meld:inline"], words),
            (["meld:inline-conflict", "meld:inline"], conflicts)):
        colours = style.get_text_colours(*names)
        assert [colour and colour.to_string() for colour in colours] == [
            text and parse(text).to_string() for text in expected]
