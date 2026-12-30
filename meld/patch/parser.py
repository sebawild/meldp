# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 2 of the License, or (at
# your option) any later version.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Read a unified diff into a simple structure

This module only reads patch files. It never looks at, let alone changes,
the files that a patch is about; see `meld.patch.session` for that.

It understands what `git diff`, `git format-patch`, `git show`, `diff -u`,
`diff -ruN` and `svn diff` produce, and forgives the usual damage: patches
saved with Windows line endings or as UTF-16 (PowerShell), context lines
that lost their leading blank, and hunk headers whose line counts are wrong
because someone edited the patch by hand.

Everything is kept as bytes, because a patch can touch files in several
encodings.
"""

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

#: One line of a hunk: how it is marked (" ", "-" or "+") and its text. The
#: text includes the line's newline, so that a line without one can only be
#: the last line of a file that doesn't end in a newline.
HunkLine = Tuple[str, bytes]

HUNK_HEADER = re.compile(
    rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$", re.DOTALL)

# Timestamps after file names. Normally there's a tab in front of them, but
# that is easily lost when a patch gets pasted somewhere.
TIMESTAMP = re.compile(
    rb"\s+(?:\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d(?:\.\d+)?)?(?: [-+]\d{4})?"
    rb"|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug"
    rb"|Sep|Oct|Nov|Dec) [ \d]\d \d\d:\d\d:\d\d \d{4})\s*$")

# How `git format-patch` and `git show` start each commit
COMMIT = re.compile(rb"(?:From|commit) [0-9a-f]{40,}\b")

# How `diff -N` says that a file doesn't exist: with a timestamp at the
# epoch, in whatever time zone the patch was made.
EPOCH = re.compile(rb"\s(?:1970-01-01|1969-12-31) |\sThu Jan  1 .* 1970")

C_ESCAPES = {
    ord("a"): 7, ord("b"): 8, ord("t"): 9, ord("n"): 10, ord("v"): 11,
    ord("f"): 12, ord("r"): 13, ord('"'): ord('"'), ord("\\"): ord("\\"),
}


class PatchError(ValueError):
    """The file isn't a patch that we can read"""


@dataclass
class Hunk:
    """A block of changed lines with its surrounding context"""

    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: List[HunkLine]
    #: What follows the second @@, normally the enclosing section
    heading: bytes = b""
    #: Line of the patch file at which this hunk starts, counted from 1
    patch_line: int = 0
    #: Whether the line counts in the header didn't fit the hunk
    recounted: bool = False

    @property
    def old(self) -> List[bytes]:
        """The lines this hunk expects to find"""
        return [text for op, text in self.lines if op != "+"]

    @property
    def new(self) -> List[bytes]:
        """The lines that should be there afterwards"""
        return [text for op, text in self.lines if op != "-"]

    @property
    def old_index(self) -> int:
        """Where the old lines start in the file, counted from 0"""
        # A hunk without old lines names the line *after* which to insert
        return self.old_start - 1 if self.old_len else self.old_start

    def reversed(self) -> "Hunk":
        swap = {" ": " ", "-": "+", "+": "-"}
        # Removals conventionally come before additions
        lines: List[HunkLine] = []
        minus: List[HunkLine] = []
        plus: List[HunkLine] = []
        for op, text in self.lines:
            if op == " ":
                lines += minus + plus
                minus, plus = [], []
                lines.append((op, text))
            elif op == "+":
                minus.append((swap[op], text))
            else:
                plus.append((swap[op], text))
        lines += minus + plus
        return Hunk(
            old_start=self.new_start, old_len=self.new_len,
            new_start=self.old_start, new_len=self.old_len,
            lines=lines, heading=self.heading, patch_line=self.patch_line,
            recounted=self.recounted,
        )


@dataclass
class FilePatch:
    """What a patch does to one file"""

    #: File names as written in the patch, or None if there's no such file
    old_name: Optional[bytes]
    new_name: Optional[bytes]
    hunks: List[Hunk] = field(default_factory=list)
    #: One of "modify", "add", "delete", "rename" and "copy"
    kind: str = "modify"
    old_mode: Optional[int] = None
    new_mode: Optional[int] = None
    #: Git's (abbreviated) object names of the old and the new content
    old_blob: Optional[bytes] = None
    new_blob: Optional[bytes] = None
    #: The lines of a "GIT binary patch" section
    binary: Optional[List[bytes]] = None
    #: Whether to use that section backwards
    binary_reversed: bool = False
    #: Set if the patch says that a file differs but doesn't say how
    content_missing: bool = False
    #: Set for merge commits, which have a format of their own
    combined: bool = False
    #: Whether the names start with a folder that isn't really there, such as
    #: the a/ and b/ that Git adds; None if there's no telling
    has_prefix: Optional[bool] = None
    #: Which commit this belongs to, if the patch has several
    commit: int = 0
    patch_line: int = 0

    @property
    def names(self) -> List[bytes]:
        """All the different names that the patch uses for this file"""
        names = [n for n in (self.old_name, self.new_name) if n is not None]
        return list(dict.fromkeys(names))

    def reversed(self) -> "FilePatch":
        kind = {"add": "delete", "delete": "add"}.get(self.kind, self.kind)
        if self.kind == "copy":
            # Undoing a copy means to get rid of it
            kind = "delete"
        return FilePatch(
            old_name=self.new_name,
            new_name=self.old_name if self.kind != "copy" else None,
            hunks=[h.reversed() for h in self.hunks],
            kind=kind,
            old_mode=self.new_mode, new_mode=self.old_mode,
            old_blob=self.new_blob, new_blob=self.old_blob,
            binary=self.binary,
            binary_reversed=not self.binary_reversed,
            content_missing=self.content_missing,
            combined=self.combined,
            has_prefix=self.has_prefix,
            commit=-self.commit,
            patch_line=self.patch_line,
        )


@dataclass
class PatchSet:
    """A parsed patch file"""

    files: List[FilePatch] = field(default_factory=list)
    #: Text in front of the changes, such as a commit message
    message: str = ""
    #: Things the user should know about the patch file itself
    notes: List[str] = field(default_factory=list)

    def reversed(self) -> "PatchSet":
        return PatchSet(
            files=[f.reversed() for f in reversed(self.files)],
            message=self.message,
            notes=self.notes,
        )


def parse_patch(data: bytes) -> PatchSet:
    """Parse the contents of a patch file

    :raises PatchError: if there is nothing in it that we can use
    """
    return _Parser(data).parse()


def unquote(name: bytes) -> bytes:
    """Undo the C-style quoting that Git uses for unusual file names"""
    if len(name) < 2 or name[:1] != b'"' or name[-1:] != b'"':
        return name
    out = bytearray()
    body = name[1:-1]
    i = 0
    while i < len(body):
        char = body[i]
        i += 1
        if char != ord("\\") or i >= len(body):
            out.append(char)
            continue
        octal = re.match(rb"[0-3][0-7]{2}", body[i:i + 3])
        if octal:
            out.append(int(octal.group(), 8))
            i += 3
        else:
            out.append(C_ESCAPES.get(body[i], body[i]))
            i += 1
    return bytes(out)


def _read_name(text: bytes) -> Tuple[Optional[bytes], bool]:
    """Read the file name from a "---" or "+++" line

    Returns the name, which is None for /dev/null, and whether a timestamp
    says that the file doesn't exist.
    """
    text = text.rstrip(b"\r")
    nonexistent = bool(EPOCH.search(text))
    if text[:1] == b'"':
        end = re.match(rb'"(?:[^"\\]|\\.)*"', text)
        name = unquote(end.group()) if end else text
    else:
        name = text.split(b"\t", 1)[0]
        name = TIMESTAMP.sub(b"", name)
        name = name.rstrip(b" ") if b"\t" not in text else name
    if name == b"/dev/null":
        return None, True
    return name, nonexistent


def _split_git_header(
    rest: bytes, source: bytes = b"", target: bytes = b"",
) -> Tuple[Optional[bytes], Optional[bytes]]:
    """Split the "a/x b/y" of a "diff --git" line

    There's no telling where the first name ends if names contain blanks. So
    this needs to know the names from the "rename from" and "rename to"
    lines, which don't have prefixes; without these, both names are the same.
    """
    quoted = rb'"(?:[^"\\]|\\.)*"'
    first = re.match(quoted, rest)
    if first:
        return unquote(first.group()), unquote(rest[first.end() + 1:])
    second = re.search(rb" (" + quoted + rb")$", rest)
    if second:
        return rest[:second.start()], unquote(second.group(1))

    def is_split(old: bytes, new: bytes) -> bool:
        if source and target:
            return all(
                full == name or full.endswith(b"/" + name)
                for full, name in ((old, source), (new, target)))
        return old == new or (
            b"/" in old and b"/" in new and
            old.split(b"/", 1)[1] == new.split(b"/", 1)[1])

    for blank in re.finditer(b" ", rest):
        old, new = rest[:blank.start()], rest[blank.end():]
        if is_split(old, new):
            return old, new
    return source or None, target or None


class _Parser:

    def __init__(self, data: bytes):
        self.notes: List[str] = []
        self.lines = self._read_lines(data)
        self.files: List[FilePatch] = []
        self.preamble: List[bytes] = []
        self.only_in: List[bytes] = []
        self.commit = 0

    def _read_lines(self, data: bytes) -> List[bytes]:
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            try:
                data = data.decode("utf-16").encode("utf-8")
            except UnicodeDecodeError as err:
                raise PatchError(f"Broken UTF-16 text: {err}") from err
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        lines = data.split(b"\n")
        if lines[-1] == b"":
            lines.pop()
        # If even the headers have Windows line endings, then these come from
        # how the patch file was saved, not from the files that it's about.
        headers = [
            line for line in lines
            if line.startswith((b"--- ", b"+++ ", b"@@ -", b"diff --git "))
        ]
        if headers and all(line.endswith(b"\r") for line in headers):
            lines = [line[:-1] if line.endswith(b"\r") else line
                     for line in lines]
        return lines

    def parse(self) -> PatchSet:
        lines = self.lines
        current: Optional[FilePatch] = None
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith(b"diff --git "):
                current, i = self._read_git_header(i)
                self.files.append(current)
            elif self._is_file_header(i):
                current = self._read_plain_header(i)
                self.files.append(current)
                i += 2
            elif HUNK_HEADER.match(line):
                if current is None:
                    # Only hunks, as if copied from the middle of a patch
                    current = FilePatch(
                        None, None, commit=self.commit, patch_line=i + 1)
                    self.files.append(current)
                hunk, i = self._read_hunk(i)
                current.hunks.append(hunk)
            elif line.startswith((b"diff --cc ", b"diff --combined ")):
                name = unquote(line.split(b" ", 2)[2].rstrip(b"\r"))
                self.files.append(FilePatch(
                    name, name, combined=True, commit=self.commit,
                    patch_line=i + 1))
                current = None
                i += 1
                while i < len(lines) and not lines[i].startswith(b"diff "):
                    i += 1
            elif line.startswith(b"Binary files "):
                self._read_binary_note(line, i)
                i += 1
            else:
                if line.startswith(b"Only in "):
                    self.only_in.append(line[len(b"Only in "):].rstrip(b"\r"))
                elif COMMIT.match(line):
                    self.commit += 1
                    current = None
                if not self.files:
                    self.preamble.append(line)
                i += 1

        if not self.files:
            raise PatchError(self._explain_failure())
        for patch in self.files:
            self._finish(patch)
        if self.only_in:
            names = b", ".join(self.only_in[:5]).decode("utf-8", "replace")
            if len(self.only_in) > 5:
                names += ", …"
            self.notes.append(
                "The patch mentions files without including their contents "
                f"({names}). Use “diff -N” to include new files.")
        return PatchSet(self.files, self._read_message(), self.notes)

    def _is_file_header(self, i: int) -> bool:
        lines = self.lines
        return (
            lines[i].startswith(b"--- ") and i + 1 < len(lines) and
            lines[i + 1].startswith(b"+++ ")
        )

    def _read_plain_header(self, i: int) -> FilePatch:
        old_name, old_missing = _read_name(self.lines[i][4:])
        new_name, new_missing = _read_name(self.lines[i + 1][4:])
        patch = FilePatch(
            old_name, new_name, commit=self.commit, patch_line=i + 1)
        if old_missing and not new_missing:
            patch.kind = "add"
        elif new_missing and not old_missing:
            patch.kind = "delete"
        return patch

    def _read_git_header(self, i: int) -> Tuple[FilePatch, int]:
        """Read "diff --git" and the lines that belong to it, up to a hunk"""
        rest = self.lines[i][len(b"diff --git "):].rstrip(b"\r")
        patch = FilePatch(None, None, commit=self.commit, patch_line=i + 1)
        source = target = b""
        have_names = False
        i += 1
        while i < len(self.lines):
            line = self.lines[i].rstrip(b"\r")
            word, _, value = line.partition(b" ")
            if self._is_file_header(i):
                patch.old_name, _ = _read_name(self.lines[i][4:])
                patch.new_name, _ = _read_name(self.lines[i + 1][4:])
                have_names = True
                i += 2
                break
            elif line.startswith(b"old mode "):
                patch.old_mode = int(line.split()[2], 8)
            elif line.startswith(b"new mode "):
                patch.new_mode = int(line.split()[2], 8)
            elif line.startswith(b"new file mode "):
                patch.kind = "add"
                patch.new_mode = int(line.split()[3], 8)
            elif line.startswith(b"deleted file mode "):
                patch.kind = "delete"
                patch.old_mode = int(line.split()[3], 8)
            elif line.startswith((b"rename from ", b"copy from ")):
                patch.kind = word.decode()
                source = unquote(value[len(b"from "):])
            elif line.startswith((b"rename to ", b"copy to ")):
                patch.kind = word.decode()
                target = unquote(value[len(b"to "):])
            elif word == b"index":
                blobs = re.match(rb"([0-9a-f]+)\.\.([0-9a-f]+)(?: (\d+))?$", value)
                if blobs:
                    patch.old_blob, patch.new_blob = blobs.group(1, 2)
                    if blobs.group(3):
                        mode = int(blobs.group(3), 8)
                        patch.old_mode = patch.new_mode = mode
            elif line.startswith((b"similarity index ", b"dissimilarity index ")):
                pass
            elif line.startswith(b"Binary files "):
                patch.content_missing = True
                i += 1
                break
            elif line == b"GIT binary patch":
                i += 1
                start = i
                # Data comes in blocks: a header, encoded lines, a blank line
                while i < len(self.lines) and re.match(
                        rb"(?:literal|delta) \d+$", self.lines[i].rstrip(b"\r")):
                    while i < len(self.lines) and self.lines[i].strip():
                        i += 1
                    i += 1
                patch.binary = [
                    raw.rstrip(b"\r") for raw in self.lines[start:i]]
                break
            else:
                break
            i += 1

        old_name, new_name = _split_git_header(rest, source, target)
        if source and target or not have_names:
            patch.old_name, patch.new_name = old_name, new_name
        if old_name and new_name:
            patch.has_prefix = (
                old_name not in (source, new_name) and
                old_name.split(b"/")[0] != new_name.split(b"/")[0])
        if patch.kind == "add":
            patch.old_name = None
        elif patch.kind == "delete":
            patch.new_name = None
        return patch, i

    def _read_binary_note(self, line: bytes, i: int) -> None:
        names = re.match(rb"Binary files (.*) and (.*) differ\r?$", line)
        if not names:
            return
        old, new = (
            None if n == b"/dev/null" else unquote(n) for n in names.groups())
        kind = "modify"
        if old is None:
            kind = "add"
        elif new is None:
            kind = "delete"
        self.files.append(FilePatch(
            old, new, kind=kind, content_missing=True, commit=self.commit,
            patch_line=i + 1))

    def _read_hunk(self, i: int) -> Tuple[Hunk, int]:
        header = HUNK_HEADER.match(self.lines[i])
        assert header
        old_start, old_len, new_start, new_len = (
            int(n) if n is not None else 1 for n in header.group(1, 2, 3, 4))
        body, end = self._read_counted_body(i + 1, old_len, new_len)
        recounted = body is None
        if body is None:
            body, end = self._read_uncounted_body(i + 1)
            old_len = sum(1 for op, _ in body if op != "+")
            new_len = sum(1 for op, _ in body if op != "-")
        return Hunk(
            old_start, old_len, new_start, new_len, body,
            heading=header.group(5).rstrip(b"\r"),
            patch_line=i + 1, recounted=recounted,
        ), end

    def _read_line(self, i: int) -> Optional[HunkLine]:
        raw = self.lines[i]
        op = raw[:1]
        if op in (b" ", b"-", b"+"):
            return op.decode(), raw[1:] + b"\n"
        if raw in (b"", b"\r") or op == b"\t":
            # The blank that marks a context line got lost on the way
            return " ", raw + b"\n"
        return None

    def _read_counted_body(
        self, i: int, old_len: int, new_len: int,
    ) -> Tuple[Optional[List[HunkLine]], int]:
        """Read as many lines as the hunk header promises, if they're there"""
        body: List[HunkLine] = []
        while old_len > 0 or new_len > 0:
            if i >= len(self.lines):
                return None, i
            if self.lines[i].startswith(b"\\") and body:
                self._drop_newline(body)
                i += 1
                continue
            line = self._read_line(i)
            if line is None:
                return None, i
            old_len -= line[0] != "+"
            new_len -= line[0] != "-"
            body.append(line)
            i += 1
        if old_len or new_len:
            return None, i
        if i < len(self.lines) and self.lines[i].startswith(b"\\"):
            self._drop_newline(body)
            i += 1
        if i < len(self.lines) and self._continues_hunk(i):
            return None, i
        return body, i

    def _continues_hunk(self, i: int) -> bool:
        """Whether a line looks like part of the hunk that should be over"""
        line = self.lines[i]
        if line[:1] not in (b" ", b"+", b"-"):
            return False
        # The mail signature that `git format-patch` puts at the end
        is_signature = line.rstrip(b"\r") in (b"-- ", b"--")
        return not is_signature and not self._is_file_header(i)

    def _read_uncounted_body(self, i: int) -> Tuple[List[HunkLine], int]:
        """Read a hunk of which we don't know the length"""
        body: List[HunkLine] = []
        while i < len(self.lines):
            if self.lines[i].startswith(b"\\") and body:
                self._drop_newline(body)
                i += 1
                continue
            if self.lines[i][:1] in (b" ", b"+", b"-"):
                if not self._continues_hunk(i):
                    break
            line = self._read_line(i)
            if line is None:
                break
            body.append(line)
            i += 1
        # Empty lines at the end are more likely to separate hunks than to be
        # context lines that lost their marker
        while body and body[-1] == (" ", b"\n") and not self.lines[i - 1]:
            body.pop()
            i -= 1
        return body, i

    @staticmethod
    def _drop_newline(body: List[HunkLine]) -> None:
        op, text = body[-1]
        if text.endswith(b"\n"):
            body[-1] = (op, text[:-1])

    def _finish(self, patch: FilePatch) -> None:
        """Work out what plain `diff` doesn't say explicitly"""
        for hunk in patch.hunks:
            if hunk.recounted:
                name = (patch.names or [b"?"])[-1].decode("utf-8", "replace")
                self.notes.append(
                    f"Line {hunk.patch_line} of the patch announces a "
                    f"different number of lines than follow it ({name}). It "
                    "was probably edited by hand, or is incomplete.")
        only = patch.hunks[0] if len(patch.hunks) == 1 else None
        if patch.kind == "add" and only and only.old_len:
            patch.kind = "modify"
            patch.old_name = patch.old_name or patch.new_name
        elif patch.kind == "delete" and only and only.new_len:
            patch.kind = "modify"
            patch.new_name = patch.new_name or patch.old_name

    def _read_message(self) -> str:
        """Tidy up the text in front of the patch for display"""
        text = b"\n".join(self.preamble).decode("utf-8", "replace")
        text = text.replace("\r\n", "\n").strip()
        # Leave out what's of no interest for a human reader
        text = re.sub(r"^From [0-9a-f]{40} .*\n", "", text)
        text = re.sub(r"\n---\n(?: .*\n?)*$", "\n", text)
        boring = re.compile(
            r"^(?:Index: .*|=+|diff (?:-\S+ )*\S+ \S+|\s*)$")
        if all(boring.match(line) for line in text.split("\n")):
            return ""
        return _decode_mail_headers(text.strip())

    def _explain_failure(self) -> str:
        lines = self.lines
        if any(re.match(rb"\*{15}", line) for line in lines):
            return (
                "This is a “context diff”. Only unified diffs are supported "
                "(“diff -u”, or “git diff”). “filterdiff --format=unified” "
                "from the patchutils package can convert it.")
        if any(re.match(rb"\d+(?:,\d+)?[acd]\d+(?:,\d+)?\r?$", line)
               for line in lines):
            return (
                "This is a diff without context lines or file names. Only "
                "unified diffs are supported (“diff -u”, or “git diff”).")
        if not any(line.strip() for line in lines):
            return "The patch is empty."
        return "There are no changes in unified diff format in this file."


def _decode_mail_headers(text: str) -> str:
    """Decode the encoded words that mails use for umlauts in headers"""
    if "=?" not in text:
        return text
    from email.header import decode_header, make_header
    head, sep, body = text.partition("\n\n")
    head = re.sub(r"\n[ \t]+", " ", head)
    decoded = []
    for line in head.split("\n"):
        try:
            decoded.append(str(make_header(decode_header(line))))
        except (LookupError, UnicodeDecodeError, ValueError):
            decoded.append(line)
    return "\n".join(decoded) + sep + body
