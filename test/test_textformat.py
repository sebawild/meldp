
import random
import re

import pytest
from gi.repository import GLib

from meld.textformat import TextFormat


@pytest.mark.parametrize("content, text", [
    (b"a\nb\n", "a\nb"),
    (b"a\nb", "a\nb"),
    (b"a\r\nb\r\n", "a\nb"),
    (b"a\nb\r\nc\n", "a\nb\nc"),
    (b"a\rb\r", "a\nb"),
    (b"\n", ""),
    (b"", ""),
    ("a\u2029b\n".encode(), "a\u2029b"),
])
def test_nothing_changes(content, text):
    text_format = TextFormat(content)
    assert text_format.text == text
    assert text_format.with_text(text).content == content
    # The editor still has the original line endings
    assert text_format.with_text(
        re.sub("(\r\n|\r|\n)$", "", content.decode())).content == content


@pytest.mark.parametrize("before, text, after", [
    # Lines keep their line endings, and new ones do it like the line above
    (b"a\nb\r\nc\n", "a\nb\nnew\nc", b"a\nb\r\nnew\r\nc\n"),
    (b"a\r\nb", "a\nnew\nb", b"a\r\nnew\r\nb"),
    # These two mustn't become one
    (b"a\rb\n\nc\n", "a\n\nc", b"a\r\rc\n"),
    # An empty line at the end is how to add a newline
    (b"a", "a\n", b"a\n"),
    (b"a\n", "a\n", b"a\n\n"),
    (b"a\nb\n", "", b""),
    # New files
    (b"", "a", b"a\n"),
    (b"", "a\n", b"a\n"),
])
def test_changes(before, text, after):
    assert TextFormat(before).with_text(text).content == after


def test_charset():
    text_format = TextFormat("Grüße\n".encode("latin-1"), "ISO-8859-15")
    assert text_format.text == "Grüße"
    assert text_format.with_text("Größe").content == "Größe\n".encode("latin-1")
    with pytest.raises(GLib.Error):
        text_format.with_text("Größe – oder nicht")


@pytest.mark.parametrize("content, charset", [
    (b"\xe4", "UTF-8"), (b"\xe4x", "UTF-8"), (b"abc", "UTF-16")])
def test_wrong_charset(content, charset):
    with pytest.raises(GLib.Error):
        TextFormat(content, charset)


@pytest.mark.parametrize("seed", range(200))
def test_other_lines_stay(seed):
    rand = random.Random(seed)
    kinds = rand.choice([["\n"], ["\r\n"], ["\n", "\r\n"], ["\n", "\r"]])
    lines = [f"line {i}" + rand.choice(kinds) for i in range(12)]
    number = rand.randrange(12)
    text_format = TextFormat("".join(lines).encode())
    text = text_format.text.split("\n")
    text[number] = "changed"
    result = text_format.with_text("\n".join(text)).content.decode()
    result = re.findall("[^\r\n]*(?:\r\n|\r|\n)", result)
    assert result[:number] == lines[:number]
    assert result[number + 1:] == lines[number + 1:]
    assert result[number].strip() == "changed"
