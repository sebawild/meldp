# Copyright (C) 2002-2006 Stephen Kennedy <stevek@gnome.org>
# Copyright (C) 2009-2013 Kai Willadsen <kai.willadsen@gmail.com>
#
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

import enum
import logging
import os
from typing import Any, List, Optional, Sequence, Tuple

from gi.repository import Gio, GLib, GObject, Gtk, GtkSource

from meld.conf import _
from meld.settings import bind_settings
from meld.textformat import TextFormat
from meld.ui.pictograms import Origin
from meld.vc.staging import StagedFile

log = logging.getLogger(__name__)


class MeldBuffer(GtkSource.Buffer):

    __gtype_name__ = "MeldBuffer"

    __gsettings_bindings__ = (
        ('highlight-syntax', 'highlight-syntax'),
    )

    def __init__(self):
        super().__init__()
        bind_settings(self)
        self.data = MeldBufferData()
        self.undo_sequence = None
        #: Marks that get back to their places if a deletion around them is
        #: undone. Others stay where the text was.
        self.anchors: Sequence[Gtk.TextMark] = ()
        #: Where they have to go once the text is back
        self.displaced_anchors: Sequence[Tuple[Gtk.TextMark, int]] = ()
        # This comes before everyone else who wants to know about the text
        self.connect_after("insert-text", _restore_anchors)

    def do_begin_user_action(self, *args):
        if self.undo_sequence:
            self.undo_sequence.begin_group()

    def do_end_user_action(self, *args):
        if self.undo_sequence:
            self.undo_sequence.end_group()

    def get_iter_at_line_or_eof(self, line):
        """Return a Gtk.TextIter at the given line, or the end of the buffer.

        This method is like get_iter_at_line, but if asked for a position past
        the end of the buffer, this returns the end of the buffer; the
        get_iter_at_line behaviour is to return the start of the last line in
        the buffer.
        """
        if line >= self.get_line_count():
            return self.get_end_iter()
        return self.get_iter_at_line(line)

    def get_newline(self, default: str = "\n") -> str:
        """Get the kind of line break that the first line has

        :param default: The result if there is just one line
        """
        end = self.get_start_iter()
        if not end.ends_line():
            end.forward_to_line_end()
        next_line = end.copy()
        next_line.forward_line()
        return self.get_text(end, next_line, False) or default

    def insert_at_line(self, line, text, newline="\n"):
        """Insert text at the given line, or the end of the buffer.

        This method is like insert, but if asked to insert something past the
        last line in the buffer, this will insert at the end, and will add a
        linebreak before the inserted text. The last line in a Gtk.TextBuffer
        is guaranteed never to have a newline, so we need to handle this.

        :param newline: What to add in this case if there is no other line here
            that shows which kind of newline to use
        """
        if line >= self.get_line_count():
            text = self.get_newline(newline) + text
        it = self.get_iter_at_line_or_eof(line)
        self.insert(it, text)
        return it


def _restore_anchors(buf: MeldBuffer, *args: Any) -> None:
    for mark, offset in buf.displaced_anchors:
        buf.move_mark(mark, buf.get_iter_at_offset(offset))
    buf.displaced_anchors = ()


class MeldBufferState(enum.Enum):
    EMPTY = "EMPTY"
    LOADING = "LOADING"
    LOAD_FINISHED = "LOAD_FINISHED"
    LOAD_ERROR = "LOAD_ERROR"


def get_local_path(gfile: Optional[Gio.File]) -> Optional[str]:
    """Get the path if this is a file that we can read and write ourselves

    That's any regular file in some mounted folder, whether it exists yet or
    not, but no pipe or device, and nothing that only Gio has access to.
    """
    path = gfile.get_path() if gfile and gfile.is_native() else None
    if path and (os.path.isfile(path) or not os.path.exists(path)):
        return path
    return None


def read_if_exists(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


class MeldBufferData(GObject.GObject):

    state: MeldBufferState
    #: How to turn the text back into a file. None if there's no local file,
    #: or if it can't be read; that's when we rely on GtkSourceView.
    format: Optional[TextFormat]
    #: Whether saving replaces something that isn't on the screen, and that the
    #: user may not know about
    hides_target: bool

    @GObject.Signal('file-changed')
    def file_changed_signal(self) -> None:
        ...

    encoding = GObject.Property(
        type=GtkSource.Encoding,
        nick="The file encoding of the linked GtkSourceFile",
        default=GtkSource.Encoding.get_utf8(),
    )

    def __init__(self):
        super().__init__()
        self._gfile = None
        self._savefile = None
        self._label = None
        self._monitor = None
        self._sourcefile = None
        self._mtime = self._disk_mtime = None
        self._known_content = None
        #: What this text is, if that's something special
        self.origin: Optional[Origin] = None
        #: Where it goes instead of into a file, if it's for the next commit
        self.staged_file: Optional[StagedFile] = None
        self.reset(gfile=None, state=MeldBufferState.EMPTY)

    def reset(self, gfile: Optional[Gio.File], state: MeldBufferState):
        same_file = gfile and self._gfile and gfile.equal(self._gfile)
        if not same_file:
            # Reloading a file doesn't change where the result has to go
            self._savefile = None
            self.hides_target = False
            self.origin = None
            self.staged_file = None
        self.gfile = gfile
        if same_file:
            self.label = self._label
        else:
            self.label = gfile.get_parse_name() if gfile else None
        self.state = state
        self.format = None

    def __del__(self):
        self.disconnect_monitor()

    @property
    def label(self):
        # TRANSLATORS: This is the label of a new, currently-unnamed file.
        return self._label or _("<unnamed>")

    @label.setter
    def label(self, value):
        if not value:
            return
        if not isinstance(value, str):
            log.warning('Invalid label ignored "%r"', value)
            return
        self._label = value

    def connect_monitor(self):
        if not self._gfile:
            return
        monitor = self._gfile.monitor_file(Gio.FileMonitorFlags.NONE, None)
        handler_id = monitor.connect('changed', self._handle_file_change)
        self._monitor = monitor, handler_id

    def disconnect_monitor(self):
        if not self._monitor:
            return
        monitor, handler_id = self._monitor
        monitor.disconnect(handler_id)
        monitor.cancel()
        self._monitor = None

    def _query_mtime(self, gfile):
        try:
            time_query = ",".join((Gio.FILE_ATTRIBUTE_TIME_MODIFIED,
                                   Gio.FILE_ATTRIBUTE_TIME_MODIFIED_USEC))
            info = gfile.query_info(time_query, 0, None)
        except GLib.GError:
            return None
        mtime = info.get_modification_time()
        return (mtime.tv_sec, mtime.tv_usec)

    def _handle_file_change(self, monitor, f, other_file, event_type):
        mtime = self._query_mtime(f)
        if self._disk_mtime and mtime and mtime > self._disk_mtime:
            self.file_changed_signal.emit()
        self._disk_mtime = mtime or self._disk_mtime

    @property
    def gfile(self):
        return self._gfile

    @gfile.setter
    def gfile(self, value):
        self.disconnect_monitor()
        self._gfile = value
        self._sourcefile = GtkSource.File()
        self._sourcefile.set_location(value)
        self._sourcefile.bind_property(
            'encoding', self, 'encoding', GObject.BindingFlags.DEFAULT)

        self.update_mtime()
        self.connect_monitor()
        if not self._savefile:
            self._remember_target()

    @property
    def savefile(self) -> Optional[Gio.File]:
        """Where to save the text, if that's not where it comes from"""
        return self._savefile

    @savefile.setter
    def savefile(self, value: Optional[Gio.File]) -> None:
        self._savefile = value
        self._remember_target()
        self.hides_target = bool(value and self._known_content)

    @property
    def sourcefile(self):
        return self._sourcefile

    @property
    def gfiletarget(self):
        return self.savefile or self.gfile

    @property
    def target_content(self) -> Optional[bytes]:
        """What was in the file that we save to when we last looked at it"""
        return self._known_content

    @property
    def is_special(self):
        try:
            info = self._gfile.query_info(
                Gio.FILE_ATTRIBUTE_STANDARD_TYPE, 0, None)
            return info.get_file_type() == Gio.FileType.SPECIAL
        except (AttributeError, GLib.GError):
            return False

    @property
    def file_id(self) -> Optional[str]:
        try:
            info = self._gfile.query_info(Gio.FILE_ATTRIBUTE_ID_FILE, 0, None)
            return info.get_attribute_string(Gio.FILE_ATTRIBUTE_ID_FILE)
        except (AttributeError, GLib.GError):
            return None

    @property
    def writable(self):
        if self.state in (MeldBufferState.LOADING, MeldBufferState.LOAD_ERROR):
            # We may only have the first half of the file, and saving that
            # would destroy the other half
            return False
        try:
            info = self.gfiletarget.query_info(
                Gio.FILE_ATTRIBUTE_ACCESS_CAN_WRITE, 0, None)
        except GLib.GError as err:
            if err.code == Gio.IOErrorEnum.NOT_FOUND:
                return True
            return False
        except AttributeError:
            return False
        return info.get_attribute_boolean(Gio.FILE_ATTRIBUTE_ACCESS_CAN_WRITE)

    def update_mtime(self):
        if self._gfile:
            self._disk_mtime = self._query_mtime(self._gfile)
            self._mtime = self._disk_mtime

    def _remember_target(self) -> None:
        """Take note of the contents of the file that we save to"""
        path = get_local_path(self.gfiletarget)
        try:
            self._known_content = read_if_exists(path) if path else None
        except OSError:
            self._known_content = None

    def current_on_disk(self) -> bool:
        """Whether the file that we save to is still as we know it"""
        path = get_local_path(self.gfiletarget)
        if not path:
            return self._mtime == self._disk_mtime
        try:
            return read_if_exists(path) == self._known_content
        except OSError:
            # Then saving fails, and that's a problem with its own message
            return True

    def is_gone(self) -> bool:
        """Whether the file that we save to doesn't exist any more"""
        path = get_local_path(self.gfiletarget)
        return bool(path) and self._known_content is not None and (
            not os.path.exists(path))

    def set_loaded(self, text: str) -> None:
        """Find out how the text that was loaded corresponds to the file"""
        self.format = None
        path = get_local_path(self.gfile)
        if not path:
            return
        try:
            content = (
                read_if_exists(path) if self._savefile
                else self._known_content)
            format = TextFormat(content or b"", self.encoding.get_charset())
        except (OSError, GLib.Error):
            return
        # Otherwise, the file was changed while we were loading it
        if format.with_text(text) is format:
            self.format = format

    def set_saved(self, format: TextFormat) -> None:
        """Take note of what the file contains now"""
        self.format = format
        self.hides_target = False
        self._known_content = format.content
        self.encoding = GtkSource.Encoding.get_from_charset(format.charset)
        self.update_mtime()


class BufferLines:
    """Gtk.TextBuffer shim with line-based access and optional filtering

    This class allows a Gtk.TextBuffer to be treated as a list of lines of
    possibly-filtered text. If no filter is given, the raw output from the
    Gtk.TextBuffer is used.
    """

    #: Cached copy of the (possibly filtered) text in a single line,
    #: where an entry of None indicates that there is no cached result
    #: available.
    lines: List[Optional[str]]

    def __init__(self, buf, textfilter=None, *, cache_debug: bool = False):
        self.buf = buf
        if textfilter is not None:
            self.textfilter = textfilter
        else:
            self.textfilter = lambda x, buf, start_iter, end_iter: x

        self.lines = [None] * self.buf.get_line_count()
        self.mark = buf.create_mark(
            "bufferlines-insert", buf.get_start_iter(), True,
        )

        buf.connect("insert-text", self.on_insert_text),
        buf.connect("delete-range", self.on_delete_range),
        buf.connect_after("insert-text", self.after_insert_text),
        if cache_debug:
            buf.connect_after("insert-text", self._check_cache_invariant)
            buf.connect_after("delete-range", self._check_cache_invariant)

    def _check_cache_invariant(self, *args: Any) -> None:
        if len(self.lines) != len(self):
            log.error(
                "Cache line count does not match buffer line count: "
                f"{len(self.lines)} != {len(self)}",
            )

    def clear_cache(self) -> None:
        self.lines = [None] * self.buf.get_line_count()

    def on_insert_text(self, buf, it, text, textlen):
        buf.move_mark(self.mark, it)

    def after_insert_text(self, buf, it, newtext, textlen):
        start_idx = buf.get_iter_at_mark(self.mark).get_line()
        end_idx = it.get_line() + 1
        # Replace the insertion-point cache line with a list of empty
        # lines. In the single-line case this will be a single element
        # substitution; for multi-line inserts, we will replace the
        # single insertion point line with several empty cache lines.
        self.lines[start_idx:start_idx + 1] = [None] * (end_idx - start_idx)

    def on_delete_range(self, buf, it0, it1):
        start_idx = it0.get_line()
        end_idx = it1.get_line() + 1
        self.lines[start_idx:end_idx] = [None]

    def __getitem__(self, key):
        if isinstance(key, slice):
            lo, hi, _ = key.indices(self.buf.get_line_count())

            for idx in range(lo, hi):
                if self.lines[idx] is None:
                    self.lines[idx] = self[idx]

            return self.lines[lo:hi]

        elif isinstance(key, int):
            if key >= len(self):
                raise IndexError

            if self.lines[key] is None:
                line_start = self.buf.get_iter_at_line_or_eof(key)
                line_end = line_start.copy()
                if not line_end.ends_line():
                    line_end.forward_to_line_end()
                txt = self.buf.get_text(line_start, line_end, False)
                txt = self.textfilter(txt, self.buf, line_start, line_end)
                self.lines[key] = txt

            return self.lines[key]

    def __len__(self):
        return self.buf.get_line_count()


class BufferAction:
    """A helper to undo/redo text insertion/deletion into/from a text buffer"""

    def __init__(self, buf, offset, text):
        self.buffer = buf
        self.offset = offset
        self.text = text

    def delete(self):
        start = self.buffer.get_iter_at_offset(self.offset)
        end = self.buffer.get_iter_at_offset(self.offset + len(self.text))
        self.buffer.delete(start, end)
        self.buffer.place_cursor(end)
        return [self]

    def insert(self):
        start = self.buffer.get_iter_at_offset(self.offset)
        self.buffer.place_cursor(start)
        self.buffer.insert(start, self.text)
        return [self]


class BufferInsertionAction(BufferAction):
    undo = BufferAction.delete
    redo = BufferAction.insert


class BufferDeletionAction(BufferAction):
    redo = BufferAction.delete

    def __init__(self, buf, offset, text):
        super().__init__(buf, offset, text)
        positions = [
            (mark, buf.get_iter_at_mark(mark).get_offset())
            for mark in buf.anchors]
        self.anchors = [
            (mark, position) for mark, position in positions
            if offset <= position <= offset + len(text)]

    def undo(self):
        self.buffer.displaced_anchors = self.anchors
        return self.insert()
