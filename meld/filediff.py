# Copyright (C) 2002-2006 Stephen Kennedy <stevek@gnome.org>
# Copyright (C) 2009-2019 Kai Willadsen <kai.willadsen@gmail.com>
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

import contextlib
import copy
import functools
import logging
import math
import os
import re
from enum import Enum
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    Type,
)

from gi.repository import Gdk, Gio, GLib, GObject, Gtk, GtkSource

# TODO: Don't from-import whole modules
from meld import automerge, misc, safewrite
from meld.conf import _, ngettext
from meld.const import (
    NEWLINES,
    TEXT_FILTER_ACTION_FORMAT,
    ActionMode,
    ChunkAction,
    FileComparisonMode,
    FileLoadError,
)
from meld.externalhelpers import open_files_external
from meld.gitversions import View, update_lists
from meld.gutterrendererchunk import GutterRendererChunkLines
from meld.iohelpers import find_shared_parent_path, prompt_save_filename
from meld.matchers.diffutil import Differ, merged_chunk_order
from meld.matchers.helpers import CachedSequenceMatcher
from meld.matchers.merge import Merger
from meld.matchers.myers import DiffChunk
from meld.meldbuffer import (
    BufferDeletionAction,
    BufferInsertionAction,
    BufferLines,
    MeldBuffer,
    MeldBufferState,
    get_local_path,
)
from meld.melddoc import ComparisonState, MeldDoc
from meld.menuhelpers import replace_menu_section
from meld.misc import user_critical, with_focused_pane
from meld.patch.creator import Creation, create_file_patch
from meld.patchdialog import PatchDialog, PatchInfo, Scope
from meld.patchpaste import PatchPaster
from meld.positions import PositionMap, ViewState
from meld.recent import RecentType
from meld.refine import (
    MAX_TEXT,
    Piece,
    find_line_cut,
    map_line,
    map_lines,
    map_words,
)
from meld.settings import bind_settings, get_meld_settings
from meld.sourceview import (
    LanguageManager,
    MeldSourceView,
    TextviewLineAnimationType,
    get_custom_encoding_candidates,
)
from meld.splitting import (
    Anchor,
    ChangeSplitter,
    Position,
    get_lines,
    make_chunk,
)
from meld.textformat import TextFormat
from meld.ui.filebutton import MenuEntry
from meld.ui.findbar import FindBar
from meld.ui.pictograms import Origin
from meld.ui.util import (
    make_multiobject_property_action,
    map_widgets_into_lists,
)
from meld.undo import UndoSequence
from meld.vc.staging import StagingError

log = logging.getLogger(__name__)

#: Where `git difftool` puts versions of a file
GIT_BLOB = re.compile(r"/git-blob-\w+/")


def with_scroll_lock(lock_attr):
    """Decorator for locking a callback based on an instance attribute

    This is used when scrolling panes. Since a scroll event in one pane
    causes us to set the scroll position in other panes, we need to
    stop these other panes re-scrolling the initial one.

    Unlike a threading-style lock, this decorator discards any calls
    that occur while the lock is held, rather than queuing them.

    :param lock_attr: The instance attribute used to lock access
    """
    def wrap(function):
        @functools.wraps(function)
        def wrap_function(locked, *args, **kwargs):
            force_locked = locked.props.lock_scrolling
            if getattr(locked, lock_attr, False) or force_locked:
                return

            try:
                setattr(locked, lock_attr, True)
                return function(locked, *args, **kwargs)
            finally:
                setattr(locked, lock_attr, False)
        return wrap_function
    return wrap


MASK_SHIFT, MASK_CTRL = 1, 2
PANE_LEFT, PANE_RIGHT = -1, +1

LOAD_PROGRESS_MARK = "meld-load-progress"
#: Line length at which we'll cancel loads because of potential hangs
LINE_LENGTH_LIMIT = 16 * 1024

class CurrentPiece(NamedTuple):
    """A part of a change, or several ones, that is next to be copied"""

    #: Where it is in the first and the second text, and then in the second and
    #: the third one. There's nothing if it's the same in both of them.
    pieces: Tuple[Optional[Piece], ...]
    #: Whether this is what the user has selected, rather than a word
    is_selection: bool = False
    #: The lines, for those pieces that are about complete lines
    lines: Tuple[Optional[Piece], ...] = (None, None)

    def get_range(self, pane: int) -> Optional[Tuple[int, int]]:
        """Get the characters in one of the texts"""
        return self._find_range(self.pieces, pane)

    def get_lines(self, pane: int) -> Optional[Tuple[int, int]]:
        return self._find_range(self.lines, pane)

    @staticmethod
    def _find_range(
        pieces: Sequence[Optional[Piece]], pane: int,
    ) -> Optional[Tuple[int, int]]:
        # The one in the middle belongs to both
        ranges = [
            piece.get_range(pane - pair) for pair, piece in enumerate(pieces)
            if piece and pane in (pair, pair + 1)]
        if not ranges:
            return None
        return min(x for x, _y in ranges), max(y for _x, y in ranges)


def adapt_last_newline(
    source: MeldBuffer, target: MeldBuffer, chunk: DiffChunk, text: str,
) -> str:
    """Only the last line of a text has no line break, so add or remove it

    :param text: The text of some lines of `source`, which is going to replace
        lines in `target`
    """
    is_last = chunk.end_b >= target.get_line_count()
    if chunk.start_a == chunk.end_a or (
            is_last == (chunk.end_a >= source.get_line_count())):
        return text
    if not is_last:
        return text + target.get_newline(source.get_newline())
    end = source.get_iter_at_line(chunk.end_a - 1)
    if not end.ends_line():
        end.forward_to_line_end()
    start = source.get_iter_at_line(chunk.start_a)
    return source.get_text(start, end, False)


class Pin(NamedTuple):
    """What's the current change, if the place of the cursor can't tell

    That's the case for small changes, as several of them may have nothing but
    a line number on one side, and it's the same one.
    """

    pane: int
    pos: int
    #: An item of Differ.all_changes(), or None if the cursor is right between
    #: the last change and the next one
    chunks: Optional[Tuple]
    next_chunks: Optional[Tuple] = None
    #: The same for words
    word: Optional[Piece] = None
    next_word: Optional[Piece] = None


class CursorDetails:
    __slots__ = (
        "pane", "pos", "line", "chunk", "prev", "next",
        "prev_conflict", "next_conflict",
    )

    def __init__(self):
        for var in self.__slots__:
            setattr(self, var, None)


@Gtk.Template(resource_path='/org/gnome/meld/ui/filediff.ui')
class FileDiff(Gtk.Box, MeldDoc):
    """Two or three way comparison of text files"""

    __gtype_name__ = "FileDiff"

    close_signal = MeldDoc.close_signal
    create_diff_signal = MeldDoc.create_diff_signal
    file_changed_signal = MeldDoc.file_changed_signal
    label_changed = MeldDoc.label_changed
    move_diff = MeldDoc.move_diff
    tab_state_changed = MeldDoc.tab_state_changed

    __gsettings_bindings_view__ = (
        ('ignore-blank-lines', 'ignore-blank-lines'),
        ('show-overview-map', 'show-overview-map'),
        ('overview-map-style', 'overview-map-style'),
        ('mark-whole-words', 'mark-whole-words'),
    )

    ignore_blank_lines = GObject.Property(
        type=bool,
        nick="Ignore blank lines",
        blurb="Whether to ignore blank lines when comparing file contents",
        default=False,
    )
    show_overview_map = GObject.Property(type=bool, default=True)
    mark_whole_words = GObject.Property(type=bool, default=False)
    overview_map_style = GObject.Property(type=str, default='chunkmap')

    actiongutter0 = Gtk.Template.Child()
    actiongutter1 = Gtk.Template.Child()
    actiongutter2 = Gtk.Template.Child()
    actiongutter3 = Gtk.Template.Child()
    chunkmap0 = Gtk.Template.Child()
    chunkmap1 = Gtk.Template.Child()
    chunkmap2 = Gtk.Template.Child()
    chunkmap_hbox = Gtk.Template.Child()
    dummy_toolbar_actiongutter0 = Gtk.Template.Child()
    dummy_toolbar_actiongutter1 = Gtk.Template.Child()
    dummy_toolbar_actiongutter2 = Gtk.Template.Child()
    dummy_toolbar_actiongutter3 = Gtk.Template.Child()
    dummy_toolbar_linkmap0 = Gtk.Template.Child()
    dummy_toolbar_linkmap1 = Gtk.Template.Child()
    file_open_button0 = Gtk.Template.Child()
    file_open_button1 = Gtk.Template.Child()
    file_open_button2 = Gtk.Template.Child()
    file_save_button0 = Gtk.Template.Child()
    file_save_button1 = Gtk.Template.Child()
    file_save_button2 = Gtk.Template.Child()
    file_toolbar0 = Gtk.Template.Child()
    file_toolbar1 = Gtk.Template.Child()
    file_toolbar2 = Gtk.Template.Child()
    filelabel0 = Gtk.Template.Child()
    filelabel1 = Gtk.Template.Child()
    filelabel2 = Gtk.Template.Child()
    grid = Gtk.Template.Child()
    msgarea_mgr0 = Gtk.Template.Child()
    msgarea_mgr1 = Gtk.Template.Child()
    msgarea_mgr2 = Gtk.Template.Child()
    patch_bar: Gtk.Box = Gtk.Template.Child()
    versions_bar: Gtk.Box = Gtk.Template.Child()
    readonlytoggle0 = Gtk.Template.Child()
    readonlytoggle1 = Gtk.Template.Child()
    readonlytoggle2 = Gtk.Template.Child()
    scrolledwindow0 = Gtk.Template.Child()
    scrolledwindow1 = Gtk.Template.Child()
    scrolledwindow2 = Gtk.Template.Child()
    sourcemap_revealer = Gtk.Template.Child()
    sourcemap0 = Gtk.Template.Child()
    sourcemap1 = Gtk.Template.Child()
    sourcemap2 = Gtk.Template.Child()
    sourcemap_hbox = Gtk.Template.Child()
    statusbar0 = Gtk.Template.Child()
    statusbar1 = Gtk.Template.Child()
    statusbar2 = Gtk.Template.Child()
    statusbar_sourcemap_revealer = Gtk.Template.Child()
    linkmap0 = Gtk.Template.Child()
    linkmap1 = Gtk.Template.Child()
    textview0 = Gtk.Template.Child()
    textview1 = Gtk.Template.Child()
    textview2 = Gtk.Template.Child()
    toolbar_sourcemap_revealer = Gtk.Template.Child()
    vbox0 = Gtk.Template.Child()
    vbox1 = Gtk.Template.Child()
    vbox2 = Gtk.Template.Child()

    differ: Type[Differ]
    comparison_mode: FileComparisonMode

    keylookup = {
        Gdk.KEY_Shift_L: MASK_SHIFT,
        Gdk.KEY_Shift_R: MASK_SHIFT,
        Gdk.KEY_Control_L: MASK_CTRL,
        Gdk.KEY_Control_R: MASK_CTRL,
    }

    # Identifiers for MsgArea messages
    (MSG_SAME, MSG_SLOW_HIGHLIGHT, MSG_SYNCPOINTS, MSG_LINE_TOO_LONG,
     MSG_CONFLICTS) = list(range(5))
    # Transient messages that should be removed if any file in the
    # comparison gets reloaded.
    TRANSIENT_MESSAGES = {MSG_SAME, MSG_SLOW_HIGHLIGHT}

    __gsignals__ = {
        'next-conflict-changed': (
            GObject.SignalFlags.RUN_FIRST, None, (bool, bool)),
    }

    action_mode = GObject.Property(
        type=int,
        nick='Action mode for chunk change actions',
        default=ActionMode.Replace,
    )

    lock_scrolling = GObject.Property(
        type=bool,
        nick='Lock scrolling of all panes',
        default=False,
    )

    def __init__(
        self,
        num_panes,
        *,
        comparison_mode: FileComparisonMode = FileComparisonMode.Compare,
    ):
        super().__init__()
        # FIXME:
        # This unimaginable hack exists because GObject (or GTK+?)
        # doesn't actually correctly chain init calls, even if they're
        # not to GObjects. As a workaround, we *should* just be able to
        # put our class first, but because of Gtk.Template we can't do
        # that if it's a GObject, because GObject doesn't support
        # multiple inheritance and we need to inherit from our Widget
        # parent to make Template work.
        MeldDoc.__init__(self)
        bind_settings(self)

        widget_lists = [
            "sourcemap", "file_save_button", "file_toolbar",
            "linkmap", "msgarea_mgr", "readonlytoggle",
            "scrolledwindow", "textview", "vbox",
            "dummy_toolbar_linkmap", "filelabel",
            "file_open_button", "statusbar",
            "actiongutter", "dummy_toolbar_actiongutter",
            "chunkmap",
        ]
        map_widgets_into_lists(self, widget_lists)

        self.comparison_mode = comparison_mode
        if comparison_mode == FileComparisonMode.AutoMerge:
            self.differ = automerge.MergeDiffer
        else:
            self.differ = Differ

        self.warned_bad_comparison = False
        self._keymask = 0
        self.meta = {}
        #: Where to go back to after reloading a file
        self._kept_view: Optional[ViewState] = None
        #: Whether to go to the first change as soon as the files are loaded
        self._is_new = True
        #: Panes that are being loaded, and how to load something else there
        #: after that, if somebody has asked for it in the meantime
        self._loading: Dict[int, Optional[Callable[[], None]]] = {}
        #: What gets the focus when the user switches to this tab
        self._focus_later: Optional[MeldSourceView] = None
        self.lines_removed = 0
        self.focus_pane = None
        self.textbuffer = [v.get_buffer() for v in self.textview]
        self.buffer_texts = [BufferLines(b) for b in self.textbuffer]
        self.undosequence = UndoSequence(self.textbuffer)
        self.text_filters = []
        meld_settings = get_meld_settings()
        self.settings_handlers = [
            meld_settings.connect(
                "text-filters-changed", self.on_text_filters_changed)
        ]
        self.buffer_filtered = [
            BufferLines(b, self._filter_text) for b in self.textbuffer
        ]
        for (i, w) in enumerate(self.scrolledwindow):
            w.get_vadjustment().connect("value-changed", self._sync_vscroll, i)
            w.get_hadjustment().connect("value-changed", self._sync_hscroll)
        self._connect_buffer_handlers()
        self._sync_vscroll_lock = False
        self._sync_hscroll_lock = False
        self.linediffer = self.differ()
        self.linediffer.splitter = self._split_chunks
        self._pin: Optional[Pin] = None
        self._current: Optional[CurrentPiece] = None
        #: The lines that have a frame in each pane, if there are any
        self._frames: List[Optional[Tuple[int, int]]] = []
        #: Whether it's marked at the wrong place, because the text has changed
        self._has_old_marks = False
        self._is_text_changing = False
        #: What was selected most recently in each text.
        #: GTK only allows one selection at a time.
        self._last_selection: List[Optional[Tuple[int, int]]] = [None] * 3
        #: The three files of an automatic merge, unless nothing is merged yet
        self._merged_versions: Optional[List[TextFormat]] = None
        self._conflicts: List[automerge.ConflictState] = []
        #: How many of them are open, and how many of these have a part of a
        #: version, according to the message about it
        self._shown_conflicts = (0, 0)
        #: The text in the middle, before the user has changed anything
        self._start_text = ""
        self.force_highlight = False
        self.force_load = False

        def get_mark_line(pane, mark):
            return self.textbuffer[pane].get_iter_at_mark(mark).get_line()

        self.syncpoints = Syncpoints(num_panes, get_mark_line)
        self.splits = ChangeSplitter(
            self.textbuffer, self.undosequence, self._get_other_positions)
        self.in_nested_textview_gutter_expose = False
        self._cached_match = CachedSequenceMatcher(self.scheduler)
        self.connect("notify::mark-whole-words", self._mark_words_again)

        # Set up property actions for statusbar toggles
        sourceview_prop_actions = [
            'draw-spaces-bool',
            'highlight-current-line-local',
            'show-line-numbers',
            'wrap-mode-bool',
        ]

        prop_action_group = Gio.SimpleActionGroup()
        for prop in sourceview_prop_actions:
            action = make_multiobject_property_action(self.textview, prop)
            prop_action_group.add_action(action)
        self.insert_action_group('view-local', prop_action_group)

        # Set up per-view action group for top-level menu insertion
        self.view_action_group = Gio.SimpleActionGroup()

        property_actions = (
            ('show-overview-map', self, 'show-overview-map'),
            ('lock-scrolling', self, 'lock_scrolling'),
        )
        for action_name, obj, prop_name in property_actions:
            action = Gio.PropertyAction.new(action_name, obj, prop_name)
            self.view_action_group.add_action(action)

        # Manually handle GAction additions
        actions = (
            ('stage-changes', self.action_stage_changes),
            ('split-change', self.action_split_change),
            ('split-change-into-words', self.action_split_change_into_words),
            ('join-change', self.action_join_change),
            ('add-sync-point', self.add_sync_point),
            ('remove-sync-point', self.remove_sync_point),
            ('clear-sync-point', self.clear_sync_points),
            ('copy', self.action_copy),
            ('copy-full-path', self.action_copy_full_path),
            ('cut', self.action_cut),
            ('file-previous-conflict', self.action_previous_conflict),
            ('file-next-conflict', self.action_next_conflict),
            ('file-finish-conflict', self.action_finish_conflict),
            ('file-push-left', self.action_push_change_left),
            ('file-push-right', self.action_push_change_right),
            ('file-pull-left', self.action_pull_change_left),
            ('file-pull-right', self.action_pull_change_right),
            ('file-copy-left-up', self.action_copy_change_left_up),
            ('file-copy-right-up', self.action_copy_change_right_up),
            ('file-copy-left-down', self.action_copy_change_left_down),
            ('file-copy-right-down', self.action_copy_change_right_down),
            ('file-delete', self.action_delete_change),
            ('find', self.action_find),
            ('find-next', self.action_find_next),
            ('find-previous', self.action_find_previous),
            ('find-replace', self.action_find_replace),
            ('format-as-patch', self.action_format_as_patch),
            ('go-to-line', self.action_go_to_line),
            ('merge-all-left', self.action_pull_all_changes_left),
            ('merge-all-right', self.action_pull_all_changes_right),
            ('merge-all', self.action_merge_all_changes),
            ('next-change', self.action_next_change),
            ('next-pane', self.action_next_pane),
            ('open-external', self.action_open_external),
            ('open-folder', self.action_open_folder),
            ('paste', self.action_paste),
            ('previous-change', self.action_previous_change),
            ('previous-pane', self.action_prev_pane),
            ('redo', self.action_redo),
            ('refresh', self.action_refresh),
            ('revert', self.action_revert),
            ('save', self.action_save),
            ('save-all', self.action_save_all),
            ('save-as', self.action_save_as),
            ('undo', self.action_undo),
            ('swap-2-panes', self.action_swap),
        )
        for name, callback in actions:
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', callback)
            self.view_action_group.add_action(action)
        # That's only for merging
        self.set_action_enabled('file-finish-conflict', False)

        state_actions = (
            ("text-filter", None, GLib.Variant.new_boolean(False)),
        )
        for (name, callback, state) in state_actions:
            action = Gio.SimpleAction.new_stateful(name, None, state)
            if callback:
                action.connect("change-state", callback)
            self.view_action_group.add_action(action)

        builder = Gtk.Builder.new_from_resource(
            '/org/gnome/meld/ui/filediff-menus.ui')
        self.popup_menu_model = builder.get_object('filediff-context-menu')
        self.popup_menu = Gtk.Menu.new_from_model(self.popup_menu_model)
        self.popup_menu.attach_to_widget(self)

        builder = Gtk.Builder.new_from_resource(
            '/org/gnome/meld/ui/filediff-actions.ui')
        self.toolbar_actions = builder.get_object('view-toolbar')
        self.copy_action_button = builder.get_object('copy_action_button')

        self.create_text_filters()

        # Handle overview map visibility binding. Because of how we use
        # grid packing, we need three revealers here instead of the
        # more obvious one.
        revealers = (
            self.toolbar_sourcemap_revealer,
            self.sourcemap_revealer,
            self.statusbar_sourcemap_revealer,
        )
        for revealer in revealers:
            self.bind_property(
                'show-overview-map', revealer, 'reveal-child',
                (
                    GObject.BindingFlags.DEFAULT |
                    GObject.BindingFlags.SYNC_CREATE
                ),
            )

        # Handle overview map style mapping manually
        self.connect(
            'notify::overview-map-style', self.on_overview_map_style_changed)
        self.on_overview_map_style_changed()

        for buf in self.textbuffer:
            buf.create_mark(LOAD_PROGRESS_MARK, buf.get_start_iter(), True)
            buf.undo_sequence = self.undosequence
            buf.connect(
                'notify::has-selection', self.update_text_actions_sensitivity)
            buf.data.file_changed_signal.connect(self.notify_file_changed)
            buf.connect("paste-done", self.on_paste_done)
        self._filled_buffer = None
        self._after_saving: Optional[Tuple[int, Callable[[], None]]] = None
        self.update_text_actions_sensitivity()

        self.patch_paster = PatchPaster(self, self.patch_bar)
        if self.comparison_mode != FileComparisonMode.AutoMerge:
            for button in self.file_open_button:
                button.get_menu_entries = functools.partial(
                    self._get_file_menu_entries, button.pane)

        self.findbar = FindBar(self.grid)
        self.grid.attach(self.findbar, 0, 2, 10, 1)

        self.set_num_panes(num_panes)
        self.cursor = CursorDetails()
        for t in self.textview:
            t.connect("focus-in-event", self.on_current_diff_changed)
            t.connect("focus-out-event", self.on_current_diff_changed)
            t.connect("paste-clipboard", self.on_textview_paste_clipboard)
            t.connect(
                "drag_data_received", self.on_textview_drag_data_received)

        for label in self.filelabel:
            label.connect(
                "drag_data_received", self.on_textview_drag_data_received
            )

        # Bind all overwrite properties together, so that toggling
        # overwrite mode is per-FileDiff.
        for t in self.textview[1:]:
            t.bind_property(
                'overwrite', self.textview[0], 'overwrite',
                GObject.BindingFlags.BIDIRECTIONAL)

        for gutter in self.actiongutter:
            self.bind_property('action_mode', gutter, 'action_mode')
            gutter.connect(
                'chunk_action_activated', self.on_chunk_action_activated)

        self.linediffer.connect("diffs-changed", self.on_diffs_changed)
        self.undosequence.connect("checkpointed", self.on_undo_checkpointed)
        self.undosequence.connect("can-undo", self.on_can_undo)
        self.undosequence.connect("can-redo", self.on_can_redo)
        self.connect("next-conflict-changed", self.on_next_conflict_changed)

        # TODO: If UndoSequence expose can_undo and can_redo as
        # GProperties instead, this would be much, much nicer.
        self.set_action_enabled('redo', self.undosequence.can_redo())
        self.set_action_enabled('undo', self.undosequence.can_undo())

        for statusbar, buf in zip(self.statusbar, self.textbuffer):
            buf.bind_property(
                'cursor-position', statusbar, 'cursor_position',
                GObject.BindingFlags.DEFAULT,
                self.bind_adapt_cursor_position,
            )

            buf.bind_property(
                'language', statusbar, 'source-language',
                GObject.BindingFlags.BIDIRECTIONAL)

            buf.data.bind_property(
                'encoding', statusbar, 'source-encoding',
                GObject.BindingFlags.DEFAULT)

            def reload_with_encoding(widget, encoding, pane):
                buffer = self.textbuffer[pane]
                if not self.check_unsaved_changes([buffer]):
                    return
                self.set_file(pane, buffer.data.gfile, encoding)

            def go_to_line(widget, line, pane):
                if self.cursor.pane == pane and self.cursor.line == line:
                    return
                self.move_cursor(pane, line, focus=False)

            pane = self.statusbar.index(statusbar)
            statusbar.connect('encoding-changed', reload_with_encoding, pane)
            statusbar.connect('go-to-line', go_to_line, pane)

        # Prototype implementation
        for pane, t in enumerate(self.textview):
            # FIXME: set_num_panes will break this good
            direction = t.get_direction()

            # TODO: This renderer handling should all be part of
            # MeldSourceView, but our current diff-chunk-handling makes
            # this difficult.
            window = Gtk.TextWindowType.LEFT
            if direction == Gtk.TextDirection.RTL:
                window = Gtk.TextWindowType.RIGHT
            renderer = GutterRendererChunkLines(
                pane, pane - 1, self.linediffer)
            gutter = t.get_gutter(window)
            gutter.insert(renderer, -30)
            t.line_renderer = renderer

        self.connect("notify::ignore-blank-lines", self.refresh_comparison)

    def do_realize(self):
        Gtk.Box().do_realize(self)

        builder = Gtk.Builder.new_from_resource(
            '/org/gnome/meld/ui/filediff-menus.ui')
        filter_menu = builder.get_object('file-copy-actions-menu')

        self.copy_action_button.set_popover(
            Gtk.Popover.new_from_model(self.copy_action_button, filter_menu))

    def get_keymask(self):
        return self._keymask

    def set_keymask(self, value):
        if value & MASK_SHIFT:
            mode = ActionMode.Delete
        elif value & MASK_CTRL:
            mode = ActionMode.Insert
        else:
            mode = ActionMode.Replace
        self._keymask = value
        self.action_mode = mode

    keymask = property(get_keymask, set_keymask)

    @Gtk.Template.Callback()
    def on_key_event(self, object, event):
        keymap = Gdk.Keymap.get_default()
        ok, keyval, group, lvl, consumed = keymap.translate_keyboard_state(
            event.hardware_keycode, 0, event.group)
        mod_key = self.keylookup.get(keyval, 0)
        if event.type == Gdk.EventType.KEY_PRESS:
            self.keymask |= mod_key
            if event.keyval == Gdk.KEY_Escape:
                self.findbar.hide()
        elif event.type == Gdk.EventType.KEY_RELEASE:
            self.keymask &= ~mod_key

    def on_overview_map_style_changed(self, *args):
        style = self.props.overview_map_style
        self.chunkmap_hbox.set_visible(style == 'chunkmap')
        self.sourcemap_hbox.set_visible(
            style in ('compact-sourcemap', 'full-sourcemap'))
        for sourcemap in self.sourcemap:
            sourcemap.props.compact_view = style == 'compact-sourcemap'

    def get_filter_visibility(self) -> Tuple[bool, bool, bool]:
        return True, False, False

    def get_conflict_visibility(self) -> bool:
        return self.num_panes == 3

    def on_text_filters_changed(self, app):
        relevant_change = self.create_text_filters()
        if relevant_change:
            self.refresh_comparison()

    def _update_text_filter(self, action, state):
        self._action_text_filter_map[action].active = state.get_boolean()
        action.set_state(state)
        self.refresh_comparison()

    def create_text_filters(self):
        meld_settings = get_meld_settings()

        # In contrast to file filters, ordering of text filters can matter
        old_active = [f.filter_string for f in self.text_filters if f.active]
        new_active = [
            f.filter_string for f in meld_settings.text_filters if f.active
        ]
        active_filters_changed = old_active != new_active

        # TODO: Rework text_filters to use a map-like structure so that we
        # don't need _action_text_filter_map.
        self._action_text_filter_map = {}
        self.text_filters = [copy.copy(f) for f in meld_settings.text_filters]
        for i, filt in enumerate(self.text_filters):
            action = Gio.SimpleAction.new_stateful(
                name=TEXT_FILTER_ACTION_FORMAT.format(i),
                parameter_type=None,
                state=GLib.Variant.new_boolean(filt.active),
            )
            action.connect('change-state', self._update_text_filter)
            action.set_enabled(filt.filter is not None)
            self.view_action_group.add_action(action)
            self._action_text_filter_map[action] = filt

        return active_filters_changed

    def _disconnect_buffer_handlers(self):
        for textview in self.textview:
            textview.set_sensitive(False)
        for buf in self.textbuffer:
            for h in buf.handlers:
                buf.disconnect(h)
            buf.handlers = []

    def _connect_buffer_handlers(self):
        for textview in self.textview:
            textview.set_sensitive(True)
        for buf in self.textbuffer:
            # Disconnect any leftover handlers. This can happen if comparisons
            # overlap (e.g., the comparison is refreshed before it has
            # finished running).
            for h in getattr(buf, "handlers", []):
                buf.disconnect(h)
            id0 = buf.connect("insert-text", self.on_text_insert_text)
            id1 = buf.connect("delete-range", self.on_text_delete_range)
            id2 = buf.connect_after("insert-text", self.after_text_insert_text)
            id3 = buf.connect_after(
                "delete-range", self.after_text_delete_range)
            id4 = buf.connect(
                "notify::cursor-position", self.on_cursor_position_changed)
            id5 = buf.connect(
                "notify::has-selection", self._on_selection_changed)
            id6 = buf.connect("mark-set", self._on_mark_set)
            buf.handlers = id0, id1, id2, id3, id4, id5, id6

        if self.comparison_mode == FileComparisonMode.AutoMerge:
            self.textview[0].set_editable(0)
            self.textview[2].set_editable(0)

    def bind_adapt_cursor_position(self, binding, from_value):
        buf = binding.get_source()
        textview = self.textview[self.textbuffer.index(buf)]

        cursor_it = buf.get_iter_at_offset(from_value)
        offset = textview.get_visual_column(cursor_it)
        line = cursor_it.get_line()

        return (line, offset)

    def on_cursor_position_changed(self, buf, pspec, force=False):

        # Avoid storing cursor changes for non-focused panes. These
        # happen when we e.g., copy a chunk between panes.
        if not self.focus_pane or self.focus_pane.get_buffer() != buf:
            return
        if self._is_text_changing:
            # The comparison doesn't match the text right now. This is going to
            # be called again when it does.
            return

        pane = self.textbuffer.index(buf)
        pos = buf.props.cursor_position
        if pane == self.cursor.pane and pos == self.cursor.pos and not force:
            return
        self.cursor.pane, self.cursor.pos = pane, pos
        if self._pin and (self._pin.pane, self._pin.pos) != (pane, pos):
            self._pin = None
            force = True

        cursor_it = buf.get_iter_at_offset(pos)
        line = cursor_it.get_line()

        if line != self.cursor.line or force:
            chunk, prev, next_ = self._locate_current_chunk(pane, line)
            if chunk != self.cursor.chunk or force:
                self.cursor.chunk = chunk
                self.on_current_diff_changed()
            if prev != self.cursor.prev or next_ != self.cursor.next or force:
                self.set_action_enabled("previous-change", prev is not None)
                self.set_action_enabled("next-change", next_ is not None)

            prev_conflict, next_conflict = None, None
            for conflict in self.linediffer.conflicts:
                if prev is not None and conflict <= prev:
                    prev_conflict = conflict
                if next_ is not None and conflict >= next_:
                    next_conflict = conflict
                    break
            if prev_conflict != self.cursor.prev_conflict or \
               next_conflict != self.cursor.next_conflict or force:
                self.emit("next-conflict-changed", prev_conflict is not None,
                          next_conflict is not None)

            self.cursor.prev, self.cursor.next = prev, next_
            self.cursor.prev_conflict = prev_conflict
            self.cursor.next_conflict = next_conflict

        self.cursor.line = line
        self._update_current_piece()

    def _locate_current_chunk(self, pane: int, line: int) -> Tuple[
            Optional[int], Optional[int], Optional[int]]:
        """Get the index of the current, the previous and the next change"""
        if self._pin:
            last = self.linediffer.diff_count() - 1
            index = self.linediffer.find_index(self._pin.chunks)
            if index is not None:
                return (
                    index, index - 1 if index else None,
                    index + 1 if index < last else None)
            next_ = self.linediffer.find_index(self._pin.next_chunks)
            if not self._pin.chunks and (
                    next_ is not None or not self._pin.next_chunks):
                prev = last if next_ is None else next_ - 1
                return None, prev if prev >= 0 else None, next_
            self._pin = None

        chunk, prev, next_ = self.linediffer.locate_chunk(pane, line)
        if chunk is None and (
                line == self.textbuffer[pane].get_line_count() - 1):
            # If there's something missing after the last line, then this is as
            # close as the cursor can get
            chunk, prev, next_ = self.linediffer.locate_chunk(pane, line + 1)
        return chunk, prev, next_

    # Parts of changes. Splitting them is only for comparisons of two files: in
    # a merge, every conflict has to remain in one piece. What the user selects
    # can be anything.

    def _split_chunks(self, chunks: Sequence[DiffChunk]) -> Sequence[DiffChunk]:
        return self.splits.split_chunks(chunks)

    def _get_raw_chunk(self, pane: int = 1) -> Optional[DiffChunk]:
        """Get the current change, the way that the comparison has it"""
        if self.num_panes != 2 or self.cursor.chunk is None:
            return None
        return self.linediffer.get_chunk(self.cursor.chunk, pane)

    def _get_current_words(self) -> Optional[Tuple[
            List[Piece], Optional[int], Optional[int], Optional[int]]]:
        """Get all words, and the current, previous and next one

        Gives nothing if the current change isn't split into words.
        """
        chunk = self._get_raw_chunk()
        if chunk is None or not self.splits.has_words(chunk):
            return None
        words = self.splits.get_words(chunk)
        pane, pos = self.cursor.pane, self.cursor.pos
        if self._pin and self._pin.word in words:
            current = words.index(self._pin.word)
        elif self._pin and self._pin.next_word:
            current = None
            if self._pin.next_word in words:
                next_ = words.index(self._pin.next_word)
                return words, None, next_ - 1 if next_ else None, next_
        else:
            touched = [
                i for i, word in enumerate(words)
                if word.get_range(pane)[0] <= pos <= word.get_range(pane)[1]]
            starting = [
                i for i in touched if words[i].get_range(pane)[0] == pos]
            current = next(iter(starting or touched), None)
        if current is not None:
            return (
                words, current, current - 1 if current else None,
                current + 1 if current + 1 < len(words) else None)
        before = [
            i for i, word in enumerate(words) if word.get_range(pane)[1] < pos]
        after = [
            i for i, word in enumerate(words) if word.get_range(pane)[0] > pos]
        return (
            words, None, before[-1] if before else None,
            after[0] if after else None)

    def _on_selection_changed(self, buf: Gtk.TextBuffer, *args) -> None:
        if not self._is_text_changing and (
                self.focus_pane and self.focus_pane.get_buffer() == buf):
            self._update_current_piece()

    def _on_mark_set(
        self, buf: Gtk.TextBuffer, _it: Gtk.TextIter, mark: Gtk.TextMark,
    ) -> None:
        # This is for selecting more or less text without moving the cursor:
        # with Ctrl+A, it's at the start
        if mark == buf.get_selection_bound() and (
                buf.props.cursor_position == self.cursor.pos):
            self._on_selection_changed(buf)

    def _update_current_piece(self) -> None:
        """Find out which part of a change would be copied, and mark it"""
        current = None
        can_go_on = [False, False]
        if self.num_panes > 1 and self.cursor.pane in range(self.num_panes):
            current = self._get_selected_piece()
            words = self._get_current_words()
            if words:
                if not current and words[1] is not None:
                    current = CurrentPiece((words[0][words[1]],))
                can_go_on = [i is not None for i in words[2:]]
        self.set_action_enabled(
            "previous-change", self.cursor.prev is not None or can_go_on[0])
        self.set_action_enabled(
            "next-change", self.cursor.next is not None or can_go_on[1])
        frames = self._get_frames(current)
        if (current, frames) == (self._current, self._frames) and (
                not self._has_old_marks):
            return
        has_changed = current != self._current
        self._current, self._frames = current, frames
        self._has_old_marks = False
        for pane, frame in enumerate(frames):
            self.textview[pane].mark_piece(
                current.get_range(pane) if current else None, frame)
        self._mark_changed_parts()
        if has_changed:
            self.on_current_diff_changed()

    def _get_frames(
        self, current: Optional[CurrentPiece],
    ) -> List[Optional[Tuple[int, int]]]:
        """Get the lines that the current change has in each text, if any"""
        if current:
            return [current.get_lines(pane) for pane in range(self.num_panes)]
        index = self.cursor.chunk
        chunk = self._get_raw_chunk()
        if index is None or chunk and self.splits.has_words(chunk):
            return [None] * self.num_panes
        chunks = [
            self.linediffer.get_chunk(index, pane)
            for pane in range(self.num_panes)]
        return [chunk and (chunk.start_a, chunk.end_a) for chunk in chunks]

    def _mark_changed_parts(self) -> None:
        """Show which parts of the marked text have really changed"""
        current = self._current
        if not current:
            return
        new_parts: List[List[Tuple[int, int]]] = [
            [] for _pane in range(self.num_panes)]
        for pair, selected in enumerate(current.pieces):
            if not selected or not current.is_selection:
                continue
            for lines in self._get_changes(pair):
                if lines.is_one_sided:
                    piece = self.splits.get_offsets(lines, pair)
                    for side in range(2):
                        start, end = piece.get_range(side)
                        if start < end:
                            new_parts[pair + side].append((start, end))
        for pane, parts in enumerate(new_parts):
            bounds = current.get_range(pane)
            is_selected = (
                current.is_selection
                and self.textbuffer[pane].get_has_selection())
            if bounds and (is_selected or not current.get_lines(pane)):
                self.textview[pane].mark_changed_parts(
                    bounds, parts, is_selected)

    def _get_changes(self, pair: int) -> List[Piece]:
        """Get the lines of all changes between two texts

        :param pair: The first one of the two panes. That's for all methods
            here that have it.
        """
        if self.num_panes == 2:
            # Where these are split doesn't matter for a selection
            return [get_lines(chunk) for chunk in self.linediffer.diffs[0]]
        return [
            Piece(*chunk[1:])
            for chunk in self.linediffer.pair_changes(pair, pair + 1)]

    def _get_selected_piece(self) -> Optional[CurrentPiece]:
        """Get the selected text with its counterparts in the other texts

        Gives nothing if there's nothing selected, or no difference.
        """
        pane = self.cursor.pane
        buf = self.textbuffer[pane]
        bounds = buf.get_selection_bounds()
        if not bounds and self._last_selection[pane] and (
                self.cursor.pos not in self._last_selection[pane]):
            # It's not just getting shorter. Start again, without what has been
            # selected in the other texts.
            self._last_selection = [None] * 3
        if not bounds or self.findbar.found == (
                buf, bounds[0].get_offset(), bounds[1].get_offset()):
            # Something that was found is selected, too, but that isn't meant
            # for copying
            return None

        start, end = bounds
        self._last_selection[pane] = start.get_offset(), end.get_offset()
        first, last = start.get_line(), end.get_line()
        is_lines = start.starts_line() and (
            end.starts_line() or end.ends_line())
        if not (is_lines and end.starts_line() and last > first):
            last += 1

        pairs = range(self.num_panes - 1)
        pieces: List[Optional[Piece]] = [None for _pair in pairs]
        lines: List[Optional[Piece]] = [None for _pair in pairs]
        for pair in pairs:
            if pane in (pair, pair + 1):
                pieces[pair], lines[pair] = self._find_counterpart(
                    pair, pane - pair, (first, last), is_lines)
        if not any(pieces):
            return None
        return CurrentPiece(tuple(pieces), True, tuple(lines))

    def _find_counterpart(
        self, pair: int, side: int, selected: Tuple[int, int], is_lines: bool,
    ) -> Tuple[Optional[Piece], Optional[Piece]]:
        """Get the selected text with its counterpart in another text

        That's nothing if there's no difference.

        :param side: Whether the selection is in the first or in the second
            text
        :param selected: The lines that it's in
        :param is_lines: Whether it's about these complete lines
        :returns: The characters, and the lines if it's about these
        """
        def make_piece(ours: Sequence[int], theirs: Sequence[int]) -> Piece:
            return Piece(*ours, *theirs) if side == 0 else Piece(*theirs, *ours)

        offsets = self._last_selection[pair + side]
        is_all = offsets == (
            0, self.textbuffer[pair + side].get_char_count())
        if is_all:
            # Even if there's more at the start or the end of the other text
            regions = [Piece(*(
                x for buf in self.textbuffer[pair:pair + 2]
                for x in (0, buf.get_line_count())))] * 2
            selected = regions[0].get_range(side)
        else:
            # What's in between belongs to it anyway
            regions = [
                self._get_changed_lines(pair, side, line)
                for line in (selected[0], selected[1] - 1)]
        lines = None
        whole = self.splits.get_offsets(Piece(
            regions[0].start_a, regions[1].end_a,
            regions[0].start_b, regions[1].end_b), pair)
        limits = whole.get_range(1 - side)
        other_offsets = self._last_selection[pair + 1 - side]
        if other_offsets and not is_all and (
                limits[0] <= other_offsets[0]
                and other_offsets[1] <= limits[1]):
            # With a selection on both sides, there's nothing to find out. But
            # don't take one that has been forgotten somewhere else.
            piece = make_piece(offsets, other_offsets)
        elif is_lines:
            lines = make_piece(selected, self._map_range(
                pair, side, regions, selected, self._map_lines)[1])
            piece = self.splits.get_offsets(lines, pair)
        else:
            regions = [
                self.splits.get_offsets(region, pair) for region in regions]
            if any(len(self.splits.get_text(i, region, pair)) > MAX_TEXT // 2
                   for i in range(2) for region in regions):
                return None, None
            piece = make_piece(*self._map_range(
                pair, side, regions, offsets, self._map_words))

        texts = [self.splits.get_text(i, piece, pair) for i in range(2)]
        if lines:
            texts = [text.rstrip("\r\n") for text in texts]
        if texts[0] == texts[1] and not (lines and lines.is_one_sided):
            return None, None
        return piece, lines

    def _get_changed_lines(self, pair: int, side: int, line: int) -> Piece:
        """Get the change that has a line, or else just the line"""
        shift = 0
        for lines in self._get_changes(pair):
            start, end = lines.get_range(side)
            if line < start:
                break
            if line < end:
                return lines
            shift = lines.get_range(1 - side)[1] - end
        shifts = (0, shift) if side == 0 else (shift, 0)
        return Piece(line, line + 1, line, line + 1).shift(*shifts)

    @staticmethod
    def _map_range(
        pair: int, side: int, regions: Sequence[Piece],
        selected: Tuple[int, int],
        map_function: Callable[[int, int, Piece, int, int], Piece],
    ) -> Tuple[Sequence[int], Sequence[int]]:
        """Get what's selected in both texts

        :param regions: The changes where the selection starts, and where it
            ends. That can be the same one.
        """
        parts = [selected, selected]
        if regions[0] != regions[1]:
            parts = [
                (selected[0], regions[0].get_range(side)[1]),
                (regions[1].get_range(side)[0], selected[1])]
        first, last = (
            region if part == region.get_range(side)
            else map_function(pair, side, region, *part)
            for region, part in zip(regions, parts))
        ours, theirs = (
            (first.get_range(i)[0], last.get_range(i)[1])
            for i in (side, 1 - side))
        return ours, theirs

    def _map_lines(
        self, pair: int, side: int, region: Piece, start: int, end: int,
    ) -> Piece:
        texts = [
            self.buffer_texts[pair + i][slice(*region.get_range(i))]
            for i in (side, 1 - side)]
        shift, other_shift = (region.get_range(i)[0] for i in (side, 1 - side))
        theirs = [
            line + other_shift
            for line in map_lines(*texts, start - shift, end - shift)]
        return Piece(start, end, *theirs) if side == 0 else (
            Piece(*theirs, start, end))

    def _map_words(
        self, pair: int, side: int, region: Piece, start: int, end: int,
    ) -> Piece:
        texts = [
            self.splits.get_text(i, region, pair) for i in (side, 1 - side)]
        shift, other_shift = (region.get_range(i)[0] for i in (side, 1 - side))
        piece = map_words(*texts, start - shift, end - shift).shift(
            shift, other_shift)
        return piece if side == 0 else Piece(*piece[2:], *piece[:2])

    def _go_to_word(self, word: Piece, pane: Optional[int] = None) -> None:
        """Make this the current word, and show it on both sides

        :param pane: Where the cursor goes, if that's not where it is now
        """
        if pane is None:
            pane = self.cursor.pane
        buf = self.textbuffer[pane]
        pos = word.get_range(pane)[0]
        chunks = self.linediffer.get_merged_chunk(self.cursor.chunk)
        self._pin = Pin(pane, pos, chunks, word=word)
        buf.place_cursor(buf.get_iter_at_offset(pos))
        for i, view in enumerate(self.textview[:2]):
            view.scroll_to_iter(view.get_buffer().get_iter_at_offset(
                word.get_range(i)[0]), 0.1, False, 0, 0)
        self.on_cursor_position_changed(buf, None, True)

    def _can_split(self) -> bool:
        if self._get_raw_chunk() is None:
            self.error_bell()
            return False
        return True

    def action_split_change(self, *args) -> None:
        """Split the current change, and go to the first part

        If the cursor is further down in the change, it's split right there.
        """
        if not self._can_split():
            return
        chunk = self._get_raw_chunk()
        if not (
                self._split_current_word(chunk)
                if self.splits.has_words(chunk) else
                self._split_lines(chunk) or self._split_into_words(chunk)):
            self.error_bell()

    def action_split_change_into_words(self, *args) -> None:
        """Split the current change into blocks of words, and these into words

        This goes to the first part.
        """
        if not self._can_split():
            return
        chunk = self._get_raw_chunk()
        if not (
                self._split_current_word(chunk)
                if self.splits.has_words(chunk) else
                self._split_into_words(chunk)
                # There are no words to compare, but fewer lines are possible
                or chunk.tag != "replace" and self._split_lines(chunk)):
            self.error_bell()

    def _split_current_word(self, chunk: DiffChunk) -> bool:
        words, current, _prev, _next = self._get_current_words()
        if current is None:
            return False
        word = words[current]
        if not self.splits.split_words(chunk, word):
            return False
        self._go_to_word(next(
            part for part in self.splits.get_words(chunk) if part.is_in(word)))
        return True

    def _split_lines(self, chunk: DiffChunk) -> bool:
        """Split the current change between two lines"""
        lines = get_lines(chunk)
        texts = [
            self.buffer_texts[pane][slice(*lines.get_range(pane))]
            for pane in range(2)]
        pane = self.cursor.pane
        index = self.cursor.chunk
        line = self.cursor.line - lines.get_range(pane)[0]
        if 0 < line < len(texts[pane]):
            other = map_line(texts[pane], texts[1 - pane], line)
            cut = (line, other) if pane == 0 else (other, line)
            index += 1
        else:
            cut = find_line_cut(*texts)
        if not cut:
            return False
        self.splits.cut_lines(lines.start_a + cut[0], lines.start_b + cut[1])
        self.linediffer.update_splits(self.buffer_filtered)
        self.go_to_chunk(index, pane)
        return True

    def _split_into_words(self, chunk: DiffChunk) -> bool:
        if not self.splits.split_into_words(chunk):
            return False
        words, current, _prev, next_ = self._get_current_words()
        if current is None:
            current = next_ or 0
        self._go_to_word(words[current])
        return True

    def action_join_change(self, *args) -> None:
        """Undo splitting, one level at a time

        That's from words to blocks, lines, and the complete change.
        """
        if not self._can_split():
            return
        chunk = self._get_raw_chunk()
        words = self._get_current_words()
        if words and words[1] is not None:
            block = self.splits.join_words(chunk, words[0][words[1]])
            if block:
                self._go_to_word(block)
                return
        whole = next(
            c for c in self.linediffer.diffs[0]
            if c.start_a <= chunk.start_a and chunk.end_a <= c.end_a
            and c.start_b <= chunk.start_b and chunk.end_b <= c.end_b)
        pane = self.cursor.pane
        if not self.splits.join(chunk, whole):
            self.error_bell()
            return
        self._pin = None
        self.linediffer.update_splits(self.buffer_filtered)
        index = next(
            i for i, (c, _none) in enumerate(self.linediffer.all_changes())
            if c.start_a <= chunk.start_a and chunk.end_a <= c.end_a
            and c.start_b <= chunk.start_b and chunk.end_b <= c.end_b)
        self.go_to_chunk(index, pane)

    def push_current(self, src: int, dst: int) -> None:
        """Copy the current change, or just the part of it that is marked"""
        if not self._current:
            self.replace_chunk(src, dst, self.get_action_chunk(src, dst))
            return
        current = self._current
        pair = min(src, dst)
        piece, lines = current.pieces[pair], current.lines[pair]
        if not current.is_selection:
            self.replace_words(src, dst, piece, is_selection=False)
            return
        with self._copying_selection(dst):
            if lines:
                self.replace_chunk(src, dst, make_chunk(
                    *lines.get_range(src - pair),
                    *lines.get_range(dst - pair)))
            else:
                self.replace_words(src, dst, piece, is_selection=True)

    def copy_current(self, src: int, dst: int, copy_up: bool) -> None:
        """Copy the current change or the selection, and don't replace anything

        :param copy_up: Whether it goes above what it would replace, rather
            than below that
        """
        if not self._current:
            self.copy_chunk(
                src, dst, self.get_action_chunk(src, dst), copy_up)
            return
        pair = min(src, dst)
        piece = self._current.pieces[pair]
        lines = self._current.lines[pair]
        with self._copying_selection(dst):
            if lines:
                self.copy_chunk(src, dst, make_chunk(
                    *lines.get_range(src - pair),
                    *lines.get_range(dst - pair)), copy_up)
                return
            ours, theirs = (piece.get_range(i - pair) for i in (src, dst))
            theirs = (theirs[0] if copy_up else theirs[1], ) * 2
            self.replace_words(
                src, dst, Piece(*ours, *theirs) if src < dst
                else Piece(*theirs, *ours), is_selection=True)

    @contextlib.contextmanager
    def _copying_selection(self, dst: int) -> Iterator[None]:
        pane = self.cursor.pane
        # What comes next depends on the cursor, and not on what's left of the
        # selection
        buf = self.textbuffer[pane]
        buf.place_cursor(
            buf.get_iter_at_offset(self._current.get_range(pane)[0]))
        conflicts = [
            conflict for conflict in self._conflicts
            if dst == 1 and conflict.is_open]
        yield
        has_partial = False
        for conflict in conflicts:
            if not conflict.is_partial and not conflict.is_open:
                # It's just a part of it, unless this is all of a version
                conflict.is_partial = True
                conflict.is_partial = conflict.is_open
                has_partial |= conflict.is_partial
        if has_partial:
            self._compare_after_moving_marks()
            self._remember_positions()

    def _stay_between_changes(
        self, src: int, src_end: int, dst: int, dst_end: int,
    ) -> None:
        """Don't make another part the current one just because it's here

        :param src_end: Right after the text that has been copied
        :param dst_end: Right after the copy
        """
        if self.num_panes != 2 or self.cursor.pane is None:
            return
        pane = self.cursor.pane
        buf = self.textbuffer[pane]
        ends = (src_end, dst_end) if src == 0 else (dst_end, src_end)
        next_ = word = None
        for chunks in self.linediffer.all_changes():
            piece = self.splits.get_offsets(get_lines(chunks[0]))
            if piece.end_a < ends[0] or piece.end_b < ends[1] or (
                    (piece.end_a, piece.end_b) == ends):
                continue
            if self.splits.has_words(chunks[0]):
                word = next((
                    word for word in self.splits.get_words(chunks[0])
                    if word.start_a >= ends[0] and word.start_b >= ends[1]),
                    None)
                if not word:
                    continue
            next_ = chunks
            break
        pos = buf.props.cursor_position
        if word:
            self._pin = Pin(pane, pos, next_, next_word=word)
        else:
            self._pin = Pin(pane, pos, None, next_)
        self.on_cursor_position_changed(buf, None, True)

    def on_current_diff_changed(self, *args):
        try:
            pane = self.textview.index(self.focus_pane)
        except ValueError:
            pane = -1

        if pane != -1:
            # While this *should* be redundant, it's possible for focus pane
            # and cursor pane to be different in several situations.
            pane = self.cursor.pane
            chunk_id = self.cursor.chunk

        if pane == -1 or chunk_id is None:
            push_left, push_right, pull_left, pull_right, delete, \
                copy_left, copy_right = (False,) * 7
        else:
            push_left, push_right, pull_left, pull_right, delete, \
                copy_left, copy_right = (True,) * 7

            three_way = self.num_panes == 3

            # Push and Delete are active if the current pane has something to
            # act on, and the target pane exists and is editable. Pull is
            # sensitive if the source pane has something to get, and the
            # current pane is editable. Copy actions are sensitive if the
            # conditions for push are met, *and* there is some content in the
            # target pane.
            editable = self.textview[pane].get_editable()
            # editable_left is relative to current pane and it is False for the
            # leftmost frame. The same logic applies to editable_right.
            editable_left = pane > 0 and self.textview[pane - 1].get_editable()
            editable_right = (
                pane < self.num_panes - 1 and
                self.textview[pane + 1].get_editable()
            )
            if pane == 0 or pane == 2:
                chunk = self.linediffer.get_chunk(chunk_id, pane)
                is_insert = chunk[1] == chunk[2]
                is_delete = chunk[3] == chunk[4]
                push_left = editable_left
                push_right = editable_right
                pull_left = pane == 2 and editable and not is_delete
                pull_right = pane == 0 and editable and not is_delete
                delete = editable and not is_insert
                copy_left = editable_left and not (is_insert or is_delete)
                copy_right = editable_right and not (is_insert or is_delete)
                if not (editable_left or editable_right):
                    # Only this pane can change, so pushing towards the edge
                    # means to bring the change here, as with two panes
                    push_left = pane == 0 and editable
                    push_right = pane == 2 and editable
                    copy_left = pull_right and not is_insert
                    copy_right = pull_left and not is_insert
            elif pane == 1:
                chunk0 = self.linediffer.get_chunk(chunk_id, 1, 0)
                chunk2 = None
                if three_way:
                    chunk2 = self.linediffer.get_chunk(chunk_id, 1, 2)
                left_mid_exists = bool(chunk0 and chunk0[1] != chunk0[2])
                left_exists = bool(chunk0 and chunk0[3] != chunk0[4])
                right_mid_exists = bool(chunk2 and chunk2[1] != chunk2[2])
                right_exists = bool(chunk2 and chunk2[3] != chunk2[4])
                push_left = editable_left and bool(not three_way or chunk0)
                push_right = editable_right and bool(not three_way or chunk2)
                pull_left = editable and left_exists
                pull_right = editable and right_exists
                delete = editable and (left_mid_exists or right_mid_exists)
                copy_left = editable_left and left_mid_exists and left_exists
                copy_right = (
                    editable_right and right_mid_exists and right_exists)
                if three_way and not (editable_left or editable_right):
                    # See above
                    push_left = editable and bool(chunk2)
                    push_right = editable and bool(chunk0)
                    copy_left = pull_right and right_mid_exists
                    copy_right = pull_left and left_mid_exists

            # If there is chunk and there are only two panes (#25)
            if self.num_panes == 2:
                pane0_editable = self.textview[0].get_editable()
                pane1_editable = self.textview[1].get_editable()
                push_left = pane0_editable
                push_right = pane1_editable

        current = self._current
        if pane != -1 and current:
            def can_copy(src: int, dst: int) -> bool:
                return (
                    min(src, dst) >= 0 and max(src, dst) < self.num_panes
                    and current.pieces[min(src, dst)] is not None
                    and self.textview[dst].get_editable())

            def can_add(src: int, dst: int) -> bool:
                if not current.is_selection or not can_copy(src, dst):
                    return False
                pair = min(src, dst)
                start, end = current.pieces[pair].get_range(src - pair)
                return start < end

            panes = [
                self._find_action_panes(pane, direction)
                for direction in (PANE_LEFT, PANE_RIGHT)]
            push_left, push_right = (can_copy(*pair) for pair in panes)
            copy_left, copy_right = (can_add(*pair) for pair in panes)
            if self.num_panes == 2:
                # The cursor doesn't matter for these
                push_left, push_right = can_copy(1, 0), can_copy(0, 1)
            pull_left = can_copy(pane - 1, pane)
            pull_right = can_copy(pane + 1, pane)
            # It can still be the one from another pane; then this comes again
            start, end = current.get_range(pane) or (0, 0)
            delete = start < end and self.textview[pane].get_editable()
        elif pane != -1 and self.num_panes == 2:
            if chunk_id is not None and self.splits.is_active and (
                    self.splits.has_words(self._get_raw_chunk())):
                # It's split into words, but the cursor isn't at any of them
                push_left, push_right, pull_left, pull_right, delete, \
                    copy_left, copy_right = (False,) * 7

        self.set_action_enabled('file-push-left', push_left)
        self.set_action_enabled('file-push-right', push_right)
        self.set_action_enabled('file-pull-left', pull_left)
        self.set_action_enabled('file-pull-right', pull_right)
        self.set_action_enabled('file-delete', delete)
        self.set_action_enabled('file-copy-left-up', copy_left)
        self.set_action_enabled('file-copy-left-down', copy_left)
        self.set_action_enabled('file-copy-right-up', copy_right)
        self.set_action_enabled('file-copy-right-down', copy_right)
        self.set_action_enabled('previous-pane', pane > 0)
        self.set_action_enabled('next-pane', pane < self.num_panes - 1)
        self.set_action_enabled('swap-2-panes', self.num_panes == 2)

        self.update_text_actions_sensitivity()

        # FIXME: don't queue_draw() on everything... just on what changed
        self.queue_draw()

    def on_next_conflict_changed(self, doc, have_prev, have_next):
        self.set_action_enabled('file-previous-conflict', have_prev)
        self.set_action_enabled('file-next-conflict', have_next)

    def scroll_to_chunk_index(self, chunk_index, tolerance):
        """Scrolls chunks with the given index on screen in all panes"""
        starts = self.linediffer.get_chunk_starts(chunk_index)
        for pane, start in enumerate(starts):
            if start is None:
                continue
            buf = self.textbuffer[pane]
            it = buf.get_iter_at_line(start)
            self.textview[pane].scroll_to_iter(it, tolerance, True, 0.5, 0.5)

    def go_to_chunk(self, target, pane=None, centered=False):
        if target is None:
            self.error_bell()
            return

        if pane is None:
            pane = self._get_focused_pane()
            if pane == -1:
                pane = 1 if self.num_panes > 1 else 0

        chunk = self.linediffer.get_chunk(target, pane)
        if not chunk:
            self.error_bell()
            return

        # Warp the cursor to the first line of the chunk
        self._last_selection = [None] * 3
        buf = self.textbuffer[pane]
        if self.cursor.line != chunk[1]:
            buf.place_cursor(buf.get_iter_at_line(chunk[1]))
        if self.num_panes == 2:
            self._pin = Pin(
                pane, buf.props.cursor_position,
                self.linediffer.get_merged_chunk(target))
            self.on_cursor_position_changed(buf, None, True)

        # Scroll all panes to the given chunk, and then ensure that the newly
        # placed cursor is definitely on-screen.
        tolerance = 0.0 if centered else 0.2
        self.scroll_to_chunk_index(target, tolerance)
        self.textview[pane].scroll_to_mark(
            buf.get_insert(), tolerance, True, 0.5, 0.5)

        # If we've moved to a valid chunk (or stayed in the first/last chunk)
        # then briefly highlight the chunk for better visual orientation.
        chunk_start = buf.get_iter_at_line_or_eof(chunk[1])
        chunk_end = buf.get_iter_at_line_or_eof(chunk[2])
        mark0 = buf.create_mark(None, chunk_start, True)
        mark1 = buf.create_mark(None, chunk_end, True)
        self.textview[pane].add_fading_highlight(
            mark0, mark1, 'focus-highlight', 400000, starting_alpha=0.3,
            anim_type=TextviewLineAnimationType.stroke)

    @Gtk.Template.Callback()
    def on_linkmap_scroll_event(self, linkmap, event):
        self.next_diff(event.direction, use_viewport=True)

    def _is_chunk_in_area(
            self, chunk_id: Optional[int], pane: int, area: Gdk.Rectangle):

        if chunk_id is None:
            return False

        chunk = self.linediffer.get_chunk(chunk_id, pane)
        target_iter = self.textbuffer[pane].get_iter_at_line(chunk.start_a)
        target_y, _height = self.textview[pane].get_line_yrange(target_iter)
        return area.y <= target_y <= area.y + area.height

    def next_diff(self, direction, centered=False, use_viewport=False):
        # use_viewport: seek next and previous diffes based on where
        # the user is currently scrolling at.
        scroll_down = direction == Gdk.ScrollDirection.DOWN
        if not use_viewport:
            words = self._get_current_words()
            word = words and words[3 if scroll_down else 2]
            if word is not None:
                self._go_to_word(words[0][word])
                return
        target = self.cursor.next if scroll_down else self.cursor.prev

        if use_viewport:
            pane = self.cursor.pane
            text_area = self.textview[pane].get_visible_rect()

            # Only do viewport-relative calculations if the chunk we'd
            # otherwise scroll to is *not* on screen. This avoids 3-way
            # comparison cases where scrolling won't go past a chunk
            # because the scroll doesn't go past 50% of the screen.
            if not self._is_chunk_in_area(target, pane, text_area):
                halfscreen = text_area.y + text_area.height / 2
                halfline = self.textview[pane].get_line_at_y(
                    halfscreen).target_iter.get_line()

                _, prev, next_ = self.linediffer.locate_chunk(1, halfline)
                target = next_ if scroll_down else prev

        self.go_to_chunk(target, centered=centered)
        words = self._get_current_words()
        if words and words[0] and target == self.cursor.chunk:
            self._go_to_word(words[0][0 if scroll_down else -1])

    def action_previous_change(self, *args):
        self.next_diff(Gdk.ScrollDirection.UP)

    def action_next_change(self, *args):
        self.next_diff(Gdk.ScrollDirection.DOWN)

    def action_previous_conflict(self, *args):
        self.go_to_chunk(self.cursor.prev_conflict, self.cursor.pane)

    def action_next_conflict(self, *args):
        self.go_to_chunk(self.cursor.next_conflict, self.cursor.pane)

    def action_previous_diff(self, *args):
        self.go_to_chunk(self.cursor.prev)

    def action_next_diff(self, *args):
        self.go_to_chunk(self.cursor.next)

    def get_action_chunk(self, src, dst):
        valid_panes = list(range(0, self.num_panes))
        if src not in valid_panes or dst not in valid_panes:
            raise ValueError("Action was taken on invalid panes")
        if self.cursor.chunk is None:
            raise ValueError("Action was taken without chunk")

        chunk = self.linediffer.get_chunk(self.cursor.chunk, src, dst)
        if chunk is None:
            raise ValueError("Action was taken on a missing chunk")
        return chunk

    def get_action_panes(self, direction, reverse=False):
        return self._find_action_panes(
            self._get_focused_pane(), direction, reverse)

    def _find_action_panes(
        self, pane: int, direction: int, reverse: bool = False,
    ) -> Tuple[int, int]:
        src = pane
        dst = src + direction
        if not reverse and not any(
                self.textview[pane].get_editable()
                for pane in (src - 1, src + 1) if 0 <= pane < self.num_panes):
            # See on_current_diff_changed() for when this is possible
            src, dst = src - direction, src
        return (dst, src) if reverse else (src, dst)

    def on_chunk_action_activated(
            self, gutter, action, from_view, to_view, chunk):

        try:
            chunk_action = ChunkAction(action)
        except ValueError:
            log.error('Invalid chunk action %s', action)
            return

        # TODO: There's no reason the replace_chunk(), etc. calls should take
        # an index instead of just taking the views themselves.
        from_pane = self.textview.index(from_view)
        to_pane = self.textview.index(to_view)

        if chunk_action == ChunkAction.replace:
            self.replace_chunk(from_pane, to_pane, chunk)
        elif chunk_action == ChunkAction.delete:
            self.delete_chunk(from_pane, chunk)
        elif chunk_action == ChunkAction.copy_up:
            self.copy_chunk(from_pane, to_pane, chunk, copy_up=True)
        elif chunk_action == ChunkAction.copy_down:
            self.copy_chunk(from_pane, to_pane, chunk, copy_up=False)

    def action_push_change_left(self, *args):
        if self.num_panes == 2:
            src, dst = 1, 0
        else:
            src, dst = self.get_action_panes(PANE_LEFT)
        self.push_current(src, dst)

    def action_push_change_right(self, *args):
        if self.num_panes == 2:
            src, dst = 0, 1
        else:
            src, dst = self.get_action_panes(PANE_RIGHT)
        self.push_current(src, dst)

    def action_pull_change_left(self, *args):
        src, dst = self.get_action_panes(PANE_LEFT, reverse=True)
        self.push_current(src, dst)

    def action_pull_change_right(self, *args):
        src, dst = self.get_action_panes(PANE_RIGHT, reverse=True)
        self.push_current(src, dst)

    def action_copy_change_left_up(self, *args):
        src, dst = self.get_action_panes(PANE_LEFT)
        self.copy_current(src, dst, copy_up=True)

    def action_copy_change_right_up(self, *args):
        src, dst = self.get_action_panes(PANE_RIGHT)
        self.copy_current(src, dst, copy_up=True)

    def action_copy_change_left_down(self, *args):
        src, dst = self.get_action_panes(PANE_LEFT)
        self.copy_current(src, dst, copy_up=False)

    def action_copy_change_right_down(self, *args):
        src, dst = self.get_action_panes(PANE_RIGHT)
        self.copy_current(src, dst, copy_up=False)

    def pull_all_non_conflicting_changes(self, src, dst):
        merger = Merger()
        merger.differ = self.linediffer
        merger.texts = self.buffer_texts
        for mergedfile in merger.merge_2_files(src, dst):
            pass
        self._sync_vscroll_lock = True
        self.textbuffer[dst].begin_user_action()
        self.textbuffer[dst].set_text(mergedfile)
        self.textbuffer[dst].end_user_action()

        def resync():
            self._sync_vscroll_lock = False
            self._sync_vscroll(self.scrolledwindow[src].get_vadjustment(), src)
        self.scheduler.add_task(resync)

    def action_pull_all_changes_left(self, *args):
        src, dst = self.get_action_panes(PANE_LEFT, reverse=True)
        self.pull_all_non_conflicting_changes(src, dst)

    def action_pull_all_changes_right(self, *args):
        src, dst = self.get_action_panes(PANE_RIGHT, reverse=True)
        self.pull_all_non_conflicting_changes(src, dst)

    def action_merge_all_changes(self, *args):
        dst = 1
        merger = Merger()
        merger.differ = self.linediffer
        merger.texts = self.buffer_texts
        for mergedfile in merger.merge_3_files(False):
            pass
        self._sync_vscroll_lock = True
        self.textbuffer[dst].begin_user_action()
        self.textbuffer[dst].set_text(mergedfile)
        self.textbuffer[dst].end_user_action()

        def resync():
            self._sync_vscroll_lock = False
            self._sync_vscroll(self.scrolledwindow[0].get_vadjustment(), 0)
        self.scheduler.add_task(resync)

    @with_focused_pane
    def action_delete_change(self, pane, *args):
        if self._current and pane == self.cursor.pane:
            buf = self.textbuffer[pane]
            start, end = self._current.get_range(pane)
            self._remember_positions()
            buf.delete(buf.get_iter_at_offset(start), buf.get_iter_at_offset(end))
            return
        if self.cursor.chunk is None:
            return

        chunk = self.linediffer.get_chunk(self.cursor.chunk, pane)
        if chunk is None:
            return

        self.delete_chunk(pane, chunk)

    def _synth_chunk(self, pane0, pane1, line):
        """Returns the Same chunk that would exist at
           the given location if we didn't remove Same chunks"""

        # This method is a hack around our existing diffutil data structures;
        # getting rid of the Same chunk removal is difficult, as several places
        # have baked in the assumption of only being given changed blocks.

        buf0, buf1 = self.textbuffer[pane0], self.textbuffer[pane1]
        start0, end0 = 0, buf0.get_line_count() - 1
        start1, end1 = 0, buf1.get_line_count() - 1

        # This hack is required when pane0's prev/next chunk doesn't exist
        # (i.e., is Same) between pane0 and pane1.
        prev_chunk0, prev_chunk1, next_chunk0, next_chunk1 = (None,) * 4
        _, prev, next_ = self.linediffer.locate_chunk(pane0, line)
        if prev is not None:
            while prev >= 0:
                prev_chunk0 = self.linediffer.get_chunk(prev, pane0, pane1)
                prev_chunk1 = self.linediffer.get_chunk(prev, pane1, pane0)
                if None not in (prev_chunk0, prev_chunk1):
                    start0 = prev_chunk0[2]
                    start1 = prev_chunk1[2]
                    break
                prev -= 1

        if next_ is not None:
            while next_ < self.linediffer.diff_count():
                next_chunk0 = self.linediffer.get_chunk(next_, pane0, pane1)
                next_chunk1 = self.linediffer.get_chunk(next_, pane1, pane0)
                if None not in (next_chunk0, next_chunk1):
                    end0 = next_chunk0[1]
                    end1 = next_chunk1[1]
                    break
                next_ += 1

        # TODO: Move myers.DiffChunk to a more general place, update
        # this to use it, and update callers to use nice attributes.
        return "Same", start0, end0, start1, end1

    def _corresponding_chunk_line(self, chunk, line, pane, new_pane):
        """Approximates the corresponding line between panes"""

        new_buf = self.textbuffer[new_pane]

        # Special-case cross-pane jumps
        if (pane == 0 and new_pane == 2) or (pane == 2 and new_pane == 0):
            proxy = self._corresponding_chunk_line(chunk, line, pane, 1)
            return self._corresponding_chunk_line(chunk, proxy, 1, new_pane)

        # Either we are currently in a identifiable chunk, or we are in a Same
        # chunk; if we establish the start/end of that chunk in both panes, we
        # can figure out what our new offset should be.
        cur_chunk = None
        if chunk is not None:
            cur_chunk = self.linediffer.get_chunk(chunk, pane, new_pane)

        if cur_chunk is None:
            cur_chunk = self._synth_chunk(pane, new_pane, line)
        cur_start, cur_end, new_start, new_end = cur_chunk[1:5]

        # If the new buffer's current cursor is already in the correct chunk,
        # assume that we have in-progress editing, and don't move it.
        cursor_it = new_buf.get_iter_at_mark(new_buf.get_insert())
        cursor_line = cursor_it.get_line()

        cursor_chunk, _, _ = self.linediffer.locate_chunk(
            new_pane, cursor_line)
        if cursor_chunk is not None:
            already_in_chunk = cursor_chunk == chunk
        else:
            cursor_chunk = self._synth_chunk(pane, new_pane, cursor_line)
            already_in_chunk = (
                cursor_chunk[3] == new_start and cursor_chunk[4] == new_end)

        if already_in_chunk:
            new_line = cursor_line
        else:
            # Guess where to put the cursor: in the same chunk, at about the
            # same place within the chunk, calculated proportionally by line.
            # Insert chunks and one-line chunks are placed at the top.
            if cur_end == cur_start:
                chunk_offset = 0.0
            else:
                chunk_offset = (line - cur_start) / float(cur_end - cur_start)
            new_line = new_start + int(chunk_offset * (new_end - new_start))

        return new_line

    def move_cursor(self, pane, line, focus=True):
        buf, view = self.textbuffer[pane], self.textview[pane]
        if focus:
            view.grab_focus()
        buf.place_cursor(buf.get_iter_at_line(line))
        view.scroll_to_mark(buf.get_insert(), 0.1, True, 0.5, 0.5)

    def move_cursor_pane(self, pane, new_pane):
        chunk, line = self.cursor.chunk, self.cursor.line
        pin, current = self._get_pin(), self._current
        new_line = self._corresponding_chunk_line(chunk, line, pane, new_pane)
        self.move_cursor(new_pane, new_line)
        buf = self.textbuffer[new_pane]
        bounds = current and current.get_range(new_pane)
        if bounds and not bounds[0] <= buf.props.cursor_position <= bounds[1]:
            buf.place_cursor(buf.get_iter_at_offset(bounds[0]))
        if not pin:
            return
        # The same part remains the current one, even if it has no text here
        self._pin = pin._replace(pane=new_pane, pos=buf.props.cursor_position)
        self._update_current_change()

    def action_prev_pane(self, *args):
        pane = self._get_focused_pane()
        new_pane = (pane - 1) % self.num_panes
        self.move_cursor_pane(pane, new_pane)

    def action_next_pane(self, *args):
        pane = self._get_focused_pane()
        new_pane = (pane + 1) % self.num_panes
        self.move_cursor_pane(pane, new_pane)

    def _set_external_action_sensitivity(self):
        # FIXME: This sensitivity is very confused. Essentially, it's always
        # enabled because we don't unset focus_pane, but the action uses the
        # current pane focus (i.e., _get_focused_pane) instead of focus_pane.
        have_file = self.focus_pane is not None
        self.set_action_enabled("open-external", have_file)

    def on_textview_drag_data_received(
            self, widget, context, x, y, selection_data, info, time):
        uris = selection_data.get_uris()
        if uris:
            gfiles = [Gio.File.new_for_uri(uri) for uri in uris]

            if len(gfiles) == self.num_panes:
                if self.check_unsaved_changes():
                    self._forget_versions()
                    self.set_files(gfiles)
            elif len(gfiles) == 1:
                if widget in self.textview:
                    pane = self.textview.index(widget)
                elif widget in self.filelabel:
                    pane = self.filelabel.index(widget)
                else:
                    log.error("Unrecognised drag destination")
                    return True
                buffer = self.textbuffer[pane]
                if self.check_unsaved_changes([buffer]):
                    self._forget_versions()
                    self.set_file(pane, gfiles[0])
            return True

    @Gtk.Template.Callback()
    def on_textview_focus_in_event(self, view, event):
        self.focus_pane = view
        self.findbar.set_text_view(self.focus_pane)
        self.on_cursor_position_changed(view.get_buffer(), None, True)
        self._set_save_action_sensitivity()
        self._set_merge_action_sensitivity()
        self._set_external_action_sensitivity()

    @Gtk.Template.Callback()
    def on_textview_focus_out_event(self, view, event):
        self.keymask = 0
        self._set_merge_action_sensitivity()
        self._set_external_action_sensitivity()

    def _after_text_modified(self, buf, startline, sizechange):
        self._is_text_changing = False
        self._has_old_marks = True
        if self.num_panes > 1:
            pane = self.textbuffer.index(buf)
            self.linediffer.change_sequence(
                pane, startline, sizechange, self.buffer_filtered)
            self._last_selection = [None] * 3
            # TODO: We should have a diff-changed signal for the
            # current buffer instead of passing everything through
            # cursor change logic.
            self._update_current_change()
            self._update_conflict_message()

    def _filter_text(self, txt, buf, txt_start_iter, txt_end_iter):
        dimmed_tag = buf.get_tag_table().lookup("dimmed")
        buf.remove_tag(dimmed_tag, txt_start_iter, txt_end_iter)

        def highlighter(start, end):
            start_iter = txt_start_iter.copy()
            start_iter.forward_chars(start)
            end_iter = txt_start_iter.copy()
            end_iter.forward_chars(end)
            buf.apply_tag(dimmed_tag, start_iter, end_iter)

        try:
            regexes = [f.filter for f in self.text_filters if f.active]
            txt = misc.apply_text_filters(txt, regexes, apply_fn=highlighter)
        except AssertionError:
            if not self.warned_bad_comparison:
                misc.error_dialog(
                    primary=_("Comparison results will be inaccurate"),
                    secondary=_(
                        "A filter changed the number of lines in the "
                        "file, which is unsupported. The comparison will "
                        "not be accurate."),
                )
                self.warned_bad_comparison = True

        return txt

    def after_text_insert_text(self, buf, it, newtext, textlen):
        start_mark = buf.get_mark("insertion-start")
        starting_at = buf.get_iter_at_mark(start_mark).get_line()
        buf.delete_mark(start_mark)
        lines_added = it.get_line() - starting_at
        self._after_text_modified(buf, starting_at, lines_added)

    def after_text_delete_range(self, buf, it0, it1):
        starting_at = it0.get_line()
        self._after_text_modified(buf, starting_at, -self.lines_removed)
        self.lines_removed = 0

    def check_save_modified(self, buffers=None):
        response = Gtk.ResponseType.OK
        buffers = buffers or self.textbuffer[:self.num_panes]
        if any(b.get_modified() for b in buffers):
            builder = Gtk.Builder.new_from_resource(
                '/org/gnome/meld/ui/save-confirm-dialog.ui')
            dialog = builder.get_object('save-confirm-dialog')
            dialog.set_transient_for(self.get_toplevel())
            message_area = dialog.get_message_area()

            buttons = []
            for buf in buffers:
                button = Gtk.CheckButton.new_with_label(buf.data.label)
                needs_save = buf.get_modified()
                button.set_sensitive(needs_save)
                button.set_active(needs_save)
                message_area.pack_start(
                    button, expand=False, fill=True, padding=0)
                buttons.append(button)
            message_area.show_all()

            response = dialog.run()
            try_save = [b.get_active() for b in buttons]
            dialog.destroy()

            if response == Gtk.ResponseType.OK:
                for i, buf in enumerate(buffers):
                    if try_save[i]:
                        self.save_file(self.textbuffer.index(buf))

                # We return an APPLY instead of OK here to indicate that other
                # closing logic shouldn't run. Instead, the file-saved callback
                # from save_file() handles closing files and setting state.
                return Gtk.ResponseType.APPLY
            elif response == Gtk.ResponseType.DELETE_EVENT:
                response = Gtk.ResponseType.CANCEL
            elif response == Gtk.ResponseType.CLOSE:
                response = Gtk.ResponseType.OK

        if response == Gtk.ResponseType.OK and self.meta:
            self.prompt_resolve_conflict()
        elif response == Gtk.ResponseType.CANCEL:
            self.state = ComparisonState.Normal

        return response

    def prompt_resolve_conflict(self):
        parent = self.meta.get('parent', None)
        saved = self.meta.get('middle_saved', False)
        prompt_resolve = self.meta.get('prompt_resolve', False)
        if prompt_resolve and saved and parent.has_command('resolve'):
            primary = _("Mark conflict as resolved?")
            secondary = _(
                "If the conflict was resolved successfully, you may mark "
                "it as resolved now.")
            buttons = (
                (_("Cancel"), Gtk.ResponseType.CANCEL, None),
                (_("Mark _Resolved"), Gtk.ResponseType.OK, None),
            )
            resolve_response = misc.modal_dialog(
                primary, secondary, buttons, parent=self,
                messagetype=Gtk.MessageType.QUESTION)

            if resolve_response == Gtk.ResponseType.OK:
                bufdata = self.textbuffer[1].data
                conflict_gfile = bufdata.savefile or bufdata.gfile
                # It's possible that here we're in a quit callback,
                # so we can't schedule the resolve action to an
                # idle loop; it might never happen.
                parent.command(
                    'resolve', [conflict_gfile.get_path()], sync=True)

    def on_delete_event(self):
        self.state = ComparisonState.Closing
        response = self.check_save_modified()
        if (response == Gtk.ResponseType.APPLY
                and self.state == ComparisonState.Normal):
            # There are conflicts left, so this has to stay open
            response = Gtk.ResponseType.CANCEL
        if response == Gtk.ResponseType.OK:
            meld_settings = get_meld_settings()
            for h in self.settings_handlers:
                meld_settings.disconnect(h)

            # This is a workaround for cleaning up file monitors.
            for buf in self.textbuffer:
                buf.data.disconnect_monitor()

            try:
                self._cached_match.stop()
                self._cached_match = None
            except Exception:
                # Ignore any cross-process exceptions that happen when
                # shutting down our matcher process.
                log.exception('Failed to shut down matcher process')
            # TODO: Base the return code on something meaningful for VC tools
            self.close_signal.emit(0)
        elif response == Gtk.ResponseType.CANCEL:
            self.state = ComparisonState.Normal
        elif response == Gtk.ResponseType.APPLY:
            # We have triggered an async save, and need to let it finish
            ...

        return response

    def _scroll_to_actions(self, actions):
        """Scroll all views affected by *actions* to the current cursor"""

        affected_buffers = set(a.buffer for a in actions)
        for buf in affected_buffers:
            buf_index = self.textbuffer.index(buf)
            view = self.textview[buf_index]
            view.scroll_mark_onscreen(buf.get_insert())

    def action_undo(self, *args):
        if self.undosequence.can_undo():
            actions = self.undosequence.undo()
            self._after_undo()
            self._scroll_to_actions(actions)

    def action_redo(self, *args):
        if self.undosequence.can_redo():
            actions = self.undosequence.redo()
            self._after_undo()
            self._scroll_to_actions(actions)

    def _remember_positions(self) -> None:
        """Remember where we are, so that undo leads back to it"""
        self.splits.remember((self._get_pin(), [
            conflict for conflict in self._conflicts if conflict.is_partial]))

    def _get_pin(self) -> Optional[Pin]:
        """Get the current part of a change, for going back to it later"""
        if self._pin or self.num_panes != 2 or self.cursor.chunk is None:
            return self._pin
        words = self._get_current_words()
        has_word = words and words[1] is not None
        return Pin(
            self.cursor.pane, self.cursor.pos,
            self.linediffer.get_merged_chunk(self.cursor.chunk),
            word=words[0][words[1]] if has_word else None)

    def _after_undo(self) -> None:
        pin, partial_conflicts = self.splits.restore() or (None, None)
        self._pin = None
        if partial_conflicts is not None:
            for conflict in self._conflicts:
                conflict.is_partial = conflict in partial_conflicts
        self._compare_after_moving_marks()
        if pin and pin.pane == self.cursor.pane:
            buf = self.textbuffer[pin.pane]
            self._pin = pin
            buf.place_cursor(buf.get_iter_at_offset(pin.pos))
        self._update_current_change()

    def on_text_insert_text(self, buf, it, text, textlen):
        self._is_text_changing = True
        self.undosequence.add_action(
            BufferInsertionAction(buf, it.get_offset(), text))
        buf.create_mark("insertion-start", it, True)

    def on_text_delete_range(self, buf, it0, it1):
        self._is_text_changing = True
        text = buf.get_text(it0, it1, False)
        self.lines_removed = it1.get_line() - it0.get_line()
        self.undosequence.add_action(
            BufferDeletionAction(buf, it0.get_offset(), text))

    def on_undo_checkpointed(self, undosequence, buf, checkpointed):
        buf.set_modified(not checkpointed)
        self.recompute_label()

    def on_can_undo(self, undosequence, can_undo):
        self.set_action_enabled('undo', can_undo)

    def on_can_redo(self, undosequence, can_redo):
        self.set_action_enabled('redo', can_redo)

    @with_focused_pane
    def action_copy_full_path(self, pane, *args):
        gfile = self.textbuffer[pane].data.gfile
        if not gfile:
            return

        path = gfile.get_path() or gfile.get_uri()
        clip = Gtk.Clipboard.get_default(Gdk.Display.get_default())
        clip.set_text(path, -1)
        clip.store()

    @with_focused_pane
    def action_open_folder(self, pane, *args):
        gfile = self.textbuffer[pane].data.gfile
        if not gfile:
            return

        parent = gfile.get_parent()
        if parent:
            open_files_external(gfiles=[parent])

    @with_focused_pane
    def action_open_external(self, pane, *args):
        if not self.textbuffer[pane].data.gfile:
            return
        pos = self.textbuffer[pane].props.cursor_position
        cursor_it = self.textbuffer[pane].get_iter_at_offset(pos)
        line = cursor_it.get_line() + 1
        gfiles = [self.textbuffer[pane].data.gfile]
        open_files_external(gfiles=gfiles, line=line)

    def update_text_actions_sensitivity(self, *args):
        widget = self.focus_pane
        if not widget:
            cut, copy, paste = False, False, False
        else:
            cut = copy = widget.get_buffer().get_has_selection()
            paste = widget.get_editable()

        for action, enabled in zip(
                ('cut', 'copy', 'paste'), (cut, copy, paste)):
            self.set_action_enabled(action, enabled)

    @with_focused_pane
    def get_selected_text(self, pane):
        """Returns selected text of active pane"""
        buf = self.textbuffer[pane]
        sel = buf.get_selection_bounds()
        if sel:
            return buf.get_text(sel[0], sel[1], False)

    def action_find(self, *args):
        selected_text = self.get_selected_text()
        self.findbar.start_find(
            textview=self.focus_pane, replace=False, text=selected_text)

    def action_find_replace(self, *args):
        selected_text = self.get_selected_text()
        self.findbar.start_find(
            textview=self.focus_pane, replace=True, text=selected_text)

    def action_find_next(self, *args):
        self.findbar.start_find_next(self.focus_pane)

    def action_find_previous(self, *args):
        self.findbar.start_find_previous(self.focus_pane)

    @with_focused_pane
    def action_go_to_line(self, pane, *args):
        self.statusbar[pane].emit('start-go-to-line')

    @Gtk.Template.Callback()
    def on_scrolledwindow_size_allocate(self, scrolledwindow, allocation):
        index = self.scrolledwindow.index(scrolledwindow)
        if index == 0 or index == 1:
            self.linkmap[0].queue_draw()
        if index == 1 or index == 2:
            self.linkmap[1].queue_draw()

    @Gtk.Template.Callback()
    def on_textview_popup_menu(self, textview):
        buffer = textview.get_buffer()
        cursor_it = buffer.get_iter_at_mark(buffer.get_insert())
        location = textview.get_iter_location(cursor_it)

        rect = Gdk.Rectangle()
        rect.x, rect.y = textview.buffer_to_window_coords(
            Gtk.TextWindowType.WIDGET, location.x, location.y)

        pane = self.textview.index(textview)
        self.set_syncpoint_menuitem(pane)

        self.popup_menu.popup_at_rect(
            Gtk.Widget.get_window(textview),
            rect,
            Gdk.Gravity.SOUTH_EAST,
            Gdk.Gravity.NORTH_WEST,
            None,
        )
        return True

    @Gtk.Template.Callback()
    def on_textview_button_press_event(self, textview, event):
        if event.button == 3:
            textview.grab_focus()
            pane = self.textview.index(textview)
            self.set_syncpoint_menuitem(pane)
            self.popup_menu.popup_at_pointer(event)
            return True
        return False

    def set_syncpoint_menuitem(self, pane):
        menu_actions = {
            SyncpointAction.ADD: [
                _("Add Synchronization Point"),
                "view.add-sync-point"
            ],
            SyncpointAction.DELETE: [
                _("Remove Synchronization Point"),
                "view.remove-sync-point"
            ],
            SyncpointAction.MOVE: [
                _("Move Synchronization Point"),
                "view.add-sync-point"
            ],
            SyncpointAction.MATCH: [
                _("Match Synchronization Point"),
                "view.add-sync-point"
            ],
            SyncpointAction.DISABLED: [
                _("Add Synchronization Point"),
                "view.add-sync-point"
            ],
        }

        def get_mark():
            return self.textbuffer[pane].get_insert()

        action = self.syncpoints.action(pane, get_mark)

        self.set_action_enabled(
            "add-sync-point",
            action != SyncpointAction.DISABLED
        )

        label, action_id = menu_actions[action]

        syncpoint_menu = Gio.Menu()
        syncpoint_menu.append(label=label, detailed_action=action_id)
        syncpoint_menu.append(
            label=_("Clear Synchronization Points"),
            detailed_action='view.clear-sync-point',
        )
        section = Gio.MenuItem.new_section(None, syncpoint_menu)
        section.set_attribute([("id", "s", "syncpoint-section")])
        replace_menu_section(self.popup_menu_model, section)

        self.popup_menu = Gtk.Menu.new_from_model(self.popup_menu_model)
        self.popup_menu.attach_to_widget(self)

    def set_labels(self, labels):
        labels = labels[:self.num_panes]
        for label, buf, flabel in zip(labels, self.textbuffer, self.filelabel):
            if label:
                buf.data.label = label
                flabel.props.custom_label = label

    def set_merge_output_file(self, gfile):
        if self.num_panes < 2:
            return
        buf = self.textbuffer[1]
        buf.data.savefile = gfile
        buf.data.label = gfile.get_path()
        self.update_buffer_writable(buf)
        self.filelabel[1].props.gfile = gfile
        self.recompute_label()

    def _find_pane_to_save(self, pane: int) -> int:
        """Get the pane that is meant if the user wants to save something

        After staging a change, the cursor is still in the file.
        """
        if not self.textbuffer[pane].get_modified():
            for other, buf in enumerate(self.textbuffer[:self.num_panes]):
                if buf.data.staged_file and buf.get_modified():
                    return other
        return pane

    def _set_save_action_sensitivity(self):
        pane = self._get_focused_pane()
        modified_panes = [b.get_modified() for b in self.textbuffer]
        self.set_action_enabled(
            'save', pane != -1 and modified_panes[self._find_pane_to_save(pane)])
        self.set_action_enabled('save-all', any(modified_panes))

    def recompute_label(self):
        self._set_save_action_sensitivity()
        buffers = self.textbuffer[:self.num_panes]
        filenames = [b.data.label for b in buffers]
        shortnames = misc.shorten_names(*filenames)

        for i, buf in enumerate(buffers):
            if buf.get_modified():
                shortnames[i] += "*"
            self.file_save_button[i].set_sensitive(buf.get_modified())
            self.file_save_button[i].get_child().props.icon_name = (
                'document-save-symbolic' if buf.data.writable else
                'document-save-as-symbolic')

        # It doesn't matter where the temporary file with a patch is
        parent_path = find_shared_parent_path([
            None if self.patch_paster.is_showing(pane) else b.data.gfiletarget
            for pane, b in enumerate(buffers)])
        for pathlabel in self.filelabel:
            pathlabel.props.parent_gfile = parent_path

        self._update_origins()

        label = self.meta.get("tablabel", "")
        if label:
            self.label_text = label
            tooltip_names = [label]
        else:
            self.label_text = " — ".join(shortnames)
            tooltip_names = filenames
        self.tooltip_text = "\n".join((_("File comparison:"), *tooltip_names))
        self.label_changed.emit(self.label_text, self.tooltip_text)

    @staticmethod
    def _unmark_words(
        buf: Gtk.TextBuffer, start: Gtk.TextIter, end: Gtk.TextIter,
    ) -> None:
        for name in MeldSourceView.INLINE_STYLES:
            buf.remove_tag_by_name(name, start, end)

    def _mark_words_again(self, *args) -> None:
        chunks = list(self.linediffer.all_changes())
        if not self._cached_match or not chunks:
            return
        for buf in self.textbuffer:
            self._unmark_words(buf, *buf.get_bounds())
        self.on_diffs_changed(self.linediffer, ((), chunks, ()))

    def pre_comparison_init(self):
        self._disconnect_buffer_handlers()
        self.linediffer.clear()
        for bufferlines in self.buffer_filtered:
            bufferlines.clear_cache()

        for buf in self.textbuffer:
            self._unmark_words(buf, *buf.get_bounds())

        for mgr in self.msgarea_mgr:
            if mgr.get_msg_id() in self.TRANSIENT_MESSAGES:
                mgr.clear()

    def set_files(self, gfiles, encodings=None):
        """Load the given files

        If an element is None, the text of a pane is left as is.
        """
        if len(gfiles) != self.num_panes:
            return

        # In a merge, this means starting again
        self._keep_view(
            gfiles, self.comparison_mode != FileComparisonMode.AutoMerge)
        self.pre_comparison_init()
        self._clear_undo()

        encodings = encodings or ((None,) * len(gfiles))

        files = []
        for pane, (gfile, encoding) in enumerate(zip(gfiles, encodings)):
            if gfile:
                files.append((pane, gfile, encoding))
            else:
                self.textbuffer[pane].data.state = MeldBufferState.LOAD_FINISHED

        if not files:
            self.scheduler.add_task(self._compare_files_internal())

        for pane, gfile, encoding in files:
            self.load_file_in_pane(pane, gfile, encoding)

    def _clear_undo(self) -> None:
        """Start over with undo, but don't forget about unsaved changes"""
        self.undosequence.clear()
        for buf in self.textbuffer:
            if buf.get_modified():
                self.undosequence.forget_checkpoint(buf)

    def replace_versions(
        self,
        files: Dict[int, Tuple[Gio.File, Optional[GtkSource.Encoding]]],
        keep_view: bool,
    ) -> None:
        """Load other versions of what's in some of the panes

        :param files: A file and its encoding for each pane
        :param keep_view: Whether to stay at the same place. Otherwise, go to
            the first change.
        """
        self._keep_view([None], keep_view)
        self._load_some_files(files)

    def _keep_view(
        self, gfiles: Sequence[Optional[Gio.File]], is_same: bool = True,
    ) -> None:
        """Take note of all positions before loading files

        It's only worth it if these are the same files as before.

        :param gfiles: The file for each pane, or None if it doesn't change
        """
        is_same = is_same and all(
            not gfile or (buf.data.gfile and gfile.equal(buf.data.gfile))
            for gfile, buf in zip(gfiles, self.textbuffer))
        if not is_same:
            self._kept_view = None
            self._is_new = True
            return
        buffers = self.textbuffer[:self.num_panes]
        if self._kept_view or any(
                buf.data.state is not MeldBufferState.LOAD_FINISHED
                for buf in buffers):
            # Either it's the first time, or we are still on the way back
            return

        def get_position(
            buf: MeldBuffer, mark: Gtk.TextMark,
        ) -> Tuple[int, int]:
            it = buf.get_iter_at_mark(mark)
            return it.get_line(), it.get_line_offset()

        pane = self.cursor.pane
        if pane is None:
            pane = self.meta.get('focus_pane', min(1, self.num_panes - 1))
        view, buf = self.textview[pane], buffers[pane]
        area = view.get_visible_rect()
        it = buf.get_iter_at_mark(buf.get_insert())
        y, line_height = view.get_line_yrange(it)
        if not area.y <= y <= area.y + area.height - line_height:
            # The user has scrolled away from the cursor
            it, y = view.get_line_at_y(area.y)
        self._kept_view = ViewState(
            pane, [list(self.buffer_texts[i][:]) for i in range(len(buffers))],
            [(get_position(buf, buf.get_insert()),
              get_position(buf, buf.get_selection_bound()))
             for buf in buffers],
            [(mark, i, get_position(buf, mark)[0])
             for i, buf in enumerate(buffers)
             for mark in self.syncpoints.points(i)],
            it.get_line(), max(y - area.y, 0),
            view.get_hadjustment().get_value())

    def _restore_positions(self, view: ViewState) -> None:
        """Go back to what the user was looking at

        This moves cursors and synchronization points to where they belong now.
        """
        maps = []
        for pane, lines in enumerate(view.lines):
            buf = self.textbuffer[pane]
            position_map = PositionMap(lines, self.buffer_texts[pane][:])
            maps.append(position_map)
            buf.select_range(*(
                buf.get_iter_at_line_offset(*position_map.find(position))
                for position in view.cursors[pane]))
        for mark, pane, line in view.marks:
            buf = self.textbuffer[pane]
            buf.move_mark(
                mark, buf.get_iter_at_line(maps[pane].find_line(line)))
        line, _column = maps[view.pane].find((view.line, 0))
        self.scheduler.add_task(
            lambda: self._restore_scrolling(view, line), True)

    def _restore_scrolling(self, view: ViewState, line: int) -> None:
        buf, textview = self.textbuffer[view.pane], self.textview[view.pane]
        it = buf.get_iter_at_line(line)
        mark = buf.create_mark(None, it, True)
        _y, line_height = textview.get_line_yrange(it)
        space = textview.get_visible_rect().height - line_height
        textview.scroll_to_mark(
            mark, 0, True, 0, min(view.top / max(space, 1), 1))
        buf.delete_mark(mark)
        textview.get_hadjustment().set_value(view.left)

    def set_file(
            self,
            pane: int,
            gfile: Gio.File,
            encoding: GtkSource.Encoding = None):
        self._keep_view([
            gfile if i == pane else None for i in range(self.num_panes)])
        self._load_some_files({pane: (gfile, encoding)})

    def _load_some_files(
        self, files: Dict[int, Tuple[Gio.File, Optional[GtkSource.Encoding]]],
    ) -> None:
        """Load files, and leave the other panes alone"""
        self.pre_comparison_init()
        if self.comparison_mode == FileComparisonMode.AutoMerge or any(
                self.undosequence.has_actions_for(self.textbuffer[pane])
                for pane in files):
            self._clear_undo()
        for pane, (gfile, encoding) in files.items():
            # Nothing can start before all of them are there
            self.textbuffer[pane].data.state = MeldBufferState.LOADING
        for pane, (gfile, encoding) in files.items():
            self.load_file_in_pane(pane, gfile, encoding)

    def load_file_in_pane(
            self,
            pane: int,
            gfile: Gio.File,
            encoding: GtkSource.Encoding = None):
        """Load a file into the given pane

        Don't call this directly; use `set_file()` or `set_files()`,
        which handle sensitivity and signal connection. Even if you
        don't care about those things, you need it because they'll be
        unconditionally added after file load, which will cause
        duplicate handlers, etc. if you don't do this thing.
        """

        self.patch_paster.on_loading(pane, gfile)
        self.msgarea_mgr[pane].clear()
        self.splits.clear()
        self._pin = None

        buf = self.textbuffer[pane]
        if not (buf.data.gfile and gfile.equal(buf.data.gfile)):
            self.filelabel[pane].props.custom_label = None
        buf.data.reset(gfile, MeldBufferState.LOADING)
        self.file_open_button[pane].props.file = gfile

        self.filelabel[pane].props.parent_gfile = None
        # FIXME: this was self.textbuffer[pane].data.label, which could be
        # either a custom label or the fallback
        self.filelabel[pane].props.gfile = gfile

        if pane in self._loading:
            # Two loaders at the same time would mix up their texts. So the
            # other one has to finish first, and then it's our turn.
            self._loading[pane] = lambda: self._start_loading(pane, encoding)
            return
        self._loading[pane] = None
        self._start_loading(pane, encoding)

    def _start_loading(
        self, pane: int, encoding: Optional[GtkSource.Encoding],
    ) -> None:
        buf = self.textbuffer[pane]
        if buf.data.is_special:
            loader = GtkSource.FileLoader.new_from_stream(
                buf, buf.data.sourcefile, buf.data.gfile.read())
        else:
            loader = GtkSource.FileLoader.new(buf, buf.data.sourcefile)

        custom_candidates = get_custom_encoding_candidates()
        if encoding:
            custom_candidates = [encoding]
        if custom_candidates:
            loader.set_candidate_encodings(custom_candidates)

        buf.move_mark_by_name(LOAD_PROGRESS_MARK, buf.get_start_iter())
        cancellable = Gio.Cancellable()
        errors = {}
        loader.load_async(
            GLib.PRIORITY_HIGH,
            cancellable=cancellable,
            progress_callback=self.file_load_progress,
            progress_callback_data=(loader, cancellable, errors),
            callback=self.file_loaded,
            user_data=(pane, errors),
        )

    def get_comparison(self):
        uris = [b.data.gfile for b in self.textbuffer[:self.num_panes]]

        if self.comparison_mode == FileComparisonMode.AutoMerge:
            comparison_type = RecentType.Merge
        else:
            comparison_type = RecentType.File

        return comparison_type, uris

    def file_load_progress(
        self,
        current_bytes: int,
        total_bytes: int,
        loader: GtkSource.FileLoader,
        cancellable: Gio.Cancellable,
        errors,
    ) -> None:
        failed_it = None
        buffer = loader.get_buffer()
        progress_mark = buffer.get_mark(LOAD_PROGRESS_MARK)

        # If forward_line() returns False it points to the current end of the
        # buffer after the movement; if this happens, we assume that we don't
        # yet have a full line, and so don't can't check it for length.
        it = buffer.get_iter_at_mark(progress_mark)
        last_it = it.copy()
        while it.forward_line():
            # last_it is now on a fully-loaded line, so we can check it
            if not self.force_load and last_it.get_chars_in_line() > LINE_LENGTH_LIMIT:
                failed_it = last_it
                break
            last_it.assign(it)

        # We also have to check the last line in the file, which would
        # otherwise be skipped by the above logic.
        if (
            not self.force_load
            and current_bytes == total_bytes
            and it.get_chars_in_line() > LINE_LENGTH_LIMIT
        ):
            failed_it = it

        if failed_it:
            # Ideally we'd have custom GError handling here instead, but
            # set_error_if_cancelled() doesn't appear to work in pygobject
            # bindings.
            errors[self.textbuffer.index(buffer)] = (
                FileLoadError.LINE_TOO_LONG,
                _(
                    "Line {line_number} exceeded maximum line length "
                    "({line_length} > {LINE_LENGTH_LIMIT}).\n\n"
                    "Loading files with very long lines may make Meld slow or "
                    "unresponsive."
                ).format(
                    line_number=failed_it.get_line() + 1,
                    line_length=failed_it.get_chars_in_line(),
                    LINE_LENGTH_LIMIT=LINE_LENGTH_LIMIT,
                )
            )
            cancellable.cancel()

        # Moving the mark invalidates the text iterators, so this must happen
        # *last* here, or the above line length accesses will be incorrect.
        buffer.move_mark(progress_mark, last_it)

    @staticmethod
    def _clean_up_after_loading(buf: MeldBuffer, err: GLib.Error) -> None:
        if err.matches(
                GLib.convert_error_quark(),
                GLib.ConvertError.ILLEGAL_SEQUENCE):
            # While there are probably others, this is the main
            # case where GtkSourceView's loader doesn't finish its
            # in-progress user-action on error. See bgo#795387 for
            # the GtkSourceView bug report.
            #
            # The handling here is fragile, but it's better than
            # getting into a non-obvious corrupt state.
            buf.end_not_undoable_action()
            buf.end_user_action()

    def file_loaded(
        self,
        loader: GtkSource.FileLoader,
        result: Gio.AsyncResult,
        user_data: Tuple[int, dict[int, str]],
    ):
        gfile = loader.get_location()
        buf = loader.get_buffer()
        pane, errors = user_data

        load_next = self._loading[pane]
        if load_next:
            # Nobody is waiting for this one any more
            try:
                loader.load_finish(result)
            except GLib.Error as err:
                self._clean_up_after_loading(buf, err)
            self._loading[pane] = None
            load_next()
            return
        del self._loading[pane]

        try:
            loader.load_finish(result)
            buf.data.state = MeldBufferState.LOAD_FINISHED
        except GLib.Error as err:
            self._clean_up_after_loading(buf, err)

            if err.domain == GLib.quark_to_string(
                    GtkSource.FileLoaderError.quark()):
                # TODO: Add custom reload-with-encoding handling for
                # GtkSource.FileLoaderError.CONVERSION_FALLBACK and
                # GtkSource.FileLoaderError.ENCODING_AUTO_DETECTION_FAILED
                pass

            filename = GLib.markup_escape_text(
                gfile.get_parse_name())
            primary = _("There was a problem opening the file “%s”." % filename)
            # If we have custom errors defined, use those instead
            if errors.get(pane):
                error, error_text = errors[pane]
            else:
                error = None
                error_text = err.message

            if error == FileLoadError.LINE_TOO_LONG:
                self._prompt_load_long_lines(pane, primary, error_text)
            else:
                self.msgarea_mgr[pane].add_dismissable_msg(
                    "dialog-error-symbolic", primary, error_text
                )
            buf.data.state = MeldBufferState.LOAD_ERROR

        start, end = buf.get_bounds()
        buffer_text = buf.get_text(start, end, False)
        if buf.data.state == MeldBufferState.LOAD_FINISHED:
            buf.data.set_loaded(buffer_text)
        if pane == 1:
            self._merged_versions = None
            self._start_text = buffer_text

        # Don't risk overwriting a more-important "we didn't load the file
        # correctly" message with this semi-helpful "is it binary?" prompt
        if (
            not loader.get_encoding()
            and "\\00" in buffer_text
            and not self.msgarea_mgr[pane].has_message()
        ):
            filename = GLib.markup_escape_text(gfile.get_parse_name())
            primary = _("File %s appears to be a binary file.") % filename
            secondary = _(
                "Do you want to open the file using the default application?")
            self.msgarea_mgr[pane].add_action_msg(
                'dialog-warning-symbolic', primary, secondary, _("Open"),
                functools.partial(open_files_external, gfiles=[gfile]))

        # We checkpoint first, which will set modified state via the
        # checkpointed callback. We then check whether we're saving the
        # file to a different location than it was loaded from, in
        # which case we assume that this needs to be saved to persist
        # what the user is seeing. Finally, we update the writability,
        # which does label calculation.
        self.undosequence.checkpoint(buf)
        if buf.data.savefile:
            self.undosequence.forget_checkpoint(buf)
            buf.set_modified(True)
        self.update_buffer_writable(buf)

        buf.data.update_mtime()

        buffer_states = [b.data.state for b in self.textbuffer[:self.num_panes]]
        if all(state == MeldBufferState.LOAD_FINISHED for state in buffer_states):
            self.scheduler.add_task(self._compare_files_internal())

        self.recompute_label()

    def _merge_files(self):
        if self.comparison_mode != FileComparisonMode.AutoMerge:
            yield 1
            return
        yield _("[%s] Merging files") % self.label_text
        buf = self.textbuffer[1]
        texts = [b.get_text(*b.get_bounds(), False) for b in self.textbuffer]
        versions = [b.data.format for b in self.textbuffer]
        if not all(versions):
            # For some of them, all we have is their text
            versions = [
                TextFormat((text + "\n").encode() if text else b"")
                for text in texts]
        if self._merged_versions:
            # It's one of the other files that was loaded again
            base = versions[1] = self._merged_versions[1]
            if [(v.content, v.charset) for v in versions] == [
                    (v.content, v.charset) for v in self._merged_versions]:
                self.linediffer.find_conflicts = self._find_open_conflicts
                self._show_open_conflicts()
                return
            if texts[1] != self._start_text:
                # We don't know any more what belongs to a conflict there
                self.linediffer.find_conflicts = None
                self.set_action_enabled("file-finish-conflict", False)
                self.msgarea_mgr[1].add_dismissable_msg(
                    'dialog-information-symbolic',
                    _("The result stays as it is"),
                    _("Reload it if you want to start the merge again."))
                return
            if buf.data.format:
                buf.data.format = base
            buf.set_text(base.text)
            self._start_text = base.text
            self.undosequence.forget_checkpoint(buf)

        self._merged_versions = None
        self._conflicts = []
        self.set_action_enabled("file-finish-conflict", False)
        for mark in buf.anchors:
            buf.delete_mark(mark)
        buf.anchors = []
        self.linediffer.find_conflicts = None
        try:
            merge = automerge.merge(*versions)
        except automerge.MergeError as err:
            self.msgarea_mgr[1].add_dismissable_msg(
                'dialog-warning-symbolic', _("Nothing is merged yet"),
                GLib.markup_escape_text(str(err)))
            return
        if buf.data.format:
            buf.data.format = merge.format
        buf.set_text(merge.format.text)
        self._start_text = merge.format.text
        self._merged_versions = versions
        for conflict in merge.conflicts:
            marks = [
                buf.create_mark(None, buf.get_iter_at_offset(offset), is_start)
                for offset, is_start in (
                    (conflict.start, True), (conflict.end, False))]
            buf.anchors += marks
            self._conflicts.append(automerge.ConflictState(conflict, *marks))
        self.linediffer.find_conflicts = self._find_open_conflicts
        self.undosequence.forget_checkpoint(buf)
        self.recompute_label()

        for pane, primary, secondary in (
            (0, _("Left version"), _("Alt+Right takes it over")),
            (2, _("Right version"), _("Alt+Left takes it over")),
        ):
            self.msgarea_mgr[pane].add_dismissable_msg(
                'dialog-information-symbolic', primary, secondary,
                self.msgarea_mgr)
        self._show_open_conflicts()

    @property
    def _is_tracking_conflicts(self) -> bool:
        """Whether it's known which lines belong to each conflict"""
        return isinstance(self.linediffer, automerge.MergeDiffer) and (
            self.linediffer.find_conflicts is not None)

    def _get_open_conflicts(self) -> List[automerge.OpenConflict]:
        return automerge.find_open_conflicts(self._conflicts)

    def _find_open_conflicts(self) -> List[automerge.ConflictLines]:
        return [conflict.lines for conflict in self._get_open_conflicts()]

    def action_finish_conflict(self, *args) -> None:
        """Take the current conflict off the list, whatever is there now"""
        try:
            index = self.linediffer.conflicts.index(self.cursor.chunk)
        except ValueError:
            self.error_bell()
            return
        conflict = self._get_open_conflicts()[index]
        self._remember_positions()
        self.undosequence.begin_group()
        for state in conflict.states:
            state.is_done = True
            self.undosequence.add_action(automerge.DecisionAction(state))
        self.undosequence.end_group()
        self._compare_after_moving_marks()
        self._remember_positions()

    def _update_conflict_message(self) -> None:
        if self.msgarea_mgr[1].get_msg_id() == FileDiff.MSG_CONFLICTS and (
                self._count_conflicts() != self._shown_conflicts):
            self._show_open_conflicts()

    def _count_conflicts(self) -> Tuple[int, int]:
        conflicts = self._get_open_conflicts()
        return len(conflicts), sum(c.is_partial for c in conflicts)

    def _show_open_conflicts(self) -> None:
        count, num_partial = self._shown_conflicts = self._count_conflicts()
        if count:
            primary = ngettext(
                "{n} conflict left", "{n} conflicts left", count
            ).format(n=count)
            secondary = (
                _("Alt+D marks a conflict as done. Ctrl+K goes to the next one.")
                if num_partial else
                _("Everything else is merged. Ctrl+K goes to the next one."))
        elif self._conflicts:
            primary = _("No conflicts left")
            secondary = _("Save the result to finish the merge")
        else:
            primary = _("Merged without conflicts")
            secondary = _("Save the result to finish the merge")
        mgr = self.msgarea_mgr[1]
        mgr.add_dismissable_msg(
            'dialog-information-symbolic', primary, secondary,
            self.msgarea_mgr)
        mgr.set_msg_id(FileDiff.MSG_CONFLICTS)
        self.set_action_enabled("file-finish-conflict", bool(self._conflicts))

    def _confirm_merge(self) -> bool:
        """Ask whether to save the result of a merge that isn't finished

        For Git, saving the result means that there are no conflicts any more.
        """
        buf = self.textbuffer[1]
        conflicts = self._find_open_conflicts()
        if conflicts:
            primary = ngettext(
                "There’s still {n} conflict", "There are still {n} conflicts",
                len(conflicts)).format(n=len(conflicts))
            _count, num_partial = self._count_conflicts()
            secondary = _(
                "What you’re about to save has just a part of a version there, "
                "or the text from before both changes. If that’s how it should "
                "be, Alt+D marks a conflict as done."
            ) if num_partial else _(
                "What you’re about to save has neither of the two versions "
                "there, but the text from before both changes.")
            cancel = _("_Go to Conflict")
        elif not self._merged_versions and (
                buf.get_text(*buf.get_bounds(), False) == self._start_text):
            primary = _("Nothing is merged yet")
            secondary = _(
                "What you’re about to save is the text from before both "
                "changes.")
            cancel = _("_Cancel")
        else:
            return True

        response = misc.modal_dialog(
            primary=primary, secondary=secondary,
            buttons=(
                (cancel, Gtk.ResponseType.CANCEL, None),
                (_("_Save Anyway"), Gtk.ResponseType.OK,
                 Gtk.STYLE_CLASS_DESTRUCTIVE_ACTION),
            ),
            parent=self, messagetype=Gtk.MessageType.WARNING)
        if response == Gtk.ResponseType.OK:
            return True
        self.state = ComparisonState.Normal
        if conflicts:
            middle, _left, _right = conflicts[0]
            self.move_cursor(1, middle[0])
        return False

    def _diff_files(self, refresh=False):
        """
        :param refresh: Whether the files are still the same. Otherwise, go to
            the first change.
        """
        yield _("[%s] Computing differences") % self.label_text
        texts = self.buffer_filtered[:self.num_panes]
        # Conflicts have to stay exactly as they are
        self.linediffer.ignore_blanks = (
            self.props.ignore_blank_lines and not self._conflicts)
        step = self.linediffer.set_sequences_iter(texts)
        while next(step) is None:
            yield 1

        if not refresh:
            for buf in self.textbuffer:
                buf.place_cursor(buf.get_start_iter())

            pane = self.meta.get('focus_pane')
            chunk, prev, next_ = self.linediffer.locate_chunk(
                1 if pane is None else pane, 0)
            target_chunk = chunk if chunk is not None else next_
            if (self.comparison_mode == FileComparisonMode.AutoMerge
                    and self.linediffer.conflicts):
                target_chunk = self.linediffer.conflicts[0]
            if target_chunk is not None:
                self.scheduler.add_task(
                    lambda: self.go_to_chunk(
                        target_chunk, pane, centered=True),
                    True)

        self.queue_draw()
        self._connect_buffer_handlers()
        self._set_merge_action_sensitivity()

        # Changing textview sensitivity removes focus and so triggers
        # our focus-out sensitivity handling. We manually trigger the
        # focus-in here to restablish the previous state.
        if self.cursor.pane is not None:
            self.on_textview_focus_in_event(
                self.textview[self.cursor.pane], None
            )

        langs = [LanguageManager.get_language_from_file(buf.data.gfile)
                 for buf in self.textbuffer[:self.num_panes]]

        # If we have only one identified language then we assume that all of
        # the files are actually of that type.
        real_langs = [lang for lang in langs if lang]
        if real_langs and real_langs.count(real_langs[0]) == len(real_langs):
            langs = (real_langs[0],) * len(langs)

        for i in range(self.num_panes):
            self.textbuffer[i].set_language(langs[i])

    def _compare_files_internal(self):
        for i in self._merge_files():
            yield i
        view, is_new = self._kept_view, self._is_new
        if not self._loading:
            # Otherwise, this is going to happen once more
            self._kept_view, self._is_new = None, False
        if view:
            self._restore_positions(view)
        for i in self._diff_files(refresh=not is_new):
            yield i
        focus_pane = self.meta.get('focus_pane', 1)
        if not is_new and self.cursor.pane is not None:
            focus_pane = self.cursor.pane
        if self.num_panes < 2 or self._is_blank():
            focus_pane = 0
        if self._is_current_tab():
            self.textview[focus_pane].grab_focus()
        else:
            # It gets the focus when the user switches to this tab. Now, this
            # would take it away from the text that the user is editing.
            self._focus_later = self.textview[focus_pane]
            self.on_textview_focus_in_event(self._focus_later, None)
        self.patch_paster.on_compared()

    def _is_current_tab(self) -> bool:
        notebook = self.get_parent()
        if not isinstance(notebook, Gtk.Notebook):
            return True
        return notebook.get_nth_page(notebook.get_current_page()) is self

    def _is_blank(self) -> bool:
        """Whether this comparison is still waiting for its texts"""
        return not any(
            buf.data.gfiletarget or buf.get_char_count()
            for buf in self.textbuffer[:self.num_panes])

    def set_meta(self, meta):
        self.meta = meta
        labels = meta.get('labels', ())
        if labels:
            for i, label in enumerate(labels):
                self.filelabel[i].props.custom_label = label
        for buf, origin in zip(self.textbuffer, meta.get('origins', ())):
            buf.data.origin = origin
        versions = meta.get('versions')
        if versions:
            for buf, label in zip(self.textbuffer, labels):
                if label:
                    buf.data.label = label
            versions.attach(self, self.versions_bar)
        self.recompute_label()

        # Explanations of what the panes show, given as pairs of a title
        # and a text for each pane
        for mgr, message in zip(self.msgarea_mgr, meta.get('messages', ())):
            primary, secondary = (GLib.markup_escape_text(m) for m in message)
            mgr.add_dismissable_msg(
                'dialog-information-symbolic', primary, secondary,
                self.msgarea_mgr)

    def _forget_versions(self) -> None:
        """Turn this into a comparison of any two files"""
        versions = self.meta.get('versions')
        if versions:
            versions.detach()
        for key in ('labels', 'origins', 'patch', 'tablabel', 'versions'):
            self.meta.pop(key, None)

    @property
    def is_loading(self) -> bool:
        return bool(self._loading)

    def check_versions(self) -> None:
        """The user is back, and may have used Git in the meantime"""
        versions = self.meta.get('versions')
        if versions:
            versions.check()

    def on_container_switch_in_event(self, window) -> None:
        if self._focus_later:
            # By default, it's the first pane
            self.focus_pane, self._focus_later = self._focus_later, None
        super().on_container_switch_in_event(window)
        self.check_versions()

    def action_stage_changes(self, *args) -> None:
        """Show what isn't staged yet, for choosing what should be"""
        versions = self.meta.get('versions')
        if versions:
            versions.show(View.Unstaged)
        else:
            self.error_bell()

    def _guess_origin(self, pane: int) -> Origin:
        """Find out what a pane shows if nobody has told us"""
        gfile = self.textbuffer[pane].data.gfiletarget
        if not gfile:
            return Origin.Text
        if self.num_panes == 3 and self.textbuffer[1].data.savefile:
            return Origin.Result if pane == 1 else Origin.Side
        if GIT_BLOB.search(gfile.get_path() or ""):
            return Origin.Commit
        return Origin.File

    def _update_origins(self) -> None:
        for pane in range(self.num_panes):
            data = self.textbuffer[pane].data
            origin = data.origin or self._guess_origin(pane)
            self.filelabel[pane].set_origin(origin)
            toolbar = self.file_toolbar[pane].get_style_context()
            button = self.file_save_button[pane]
            if origin is Origin.Staged:
                toolbar.add_class('staged')
                button.set_tooltip_text(
                    _("Save this version into the staging area"))
            else:
                toolbar.remove_class('staged')
                button.set_tooltip_text(_("Save file in this pane"))

    def notify_file_changed(self, data):
        try:
            pane = [b.data for b in self.textbuffer].index(data)
        except ValueError:
            # Notification for unknown buffer
            return
        display_name = data.gfile.get_parse_name()
        primary = _("File %s has changed on disk") % display_name
        secondary = _("Do you want to reload the file?")
        self.msgarea_mgr[pane].add_action_msg(
            'dialog-warning-symbolic', primary, secondary, _("_Reload"),
            self.revert_pane, pane)

    def refresh_comparison(self, *args):
        """Refresh the view by clearing and redoing all comparisons"""
        self.pre_comparison_init()
        self.queue_draw()
        self.scheduler.add_task(self._diff_files(refresh=True))

    def _set_merge_action_sensitivity(self):
        if self._merged_versions:
            # Everything is merged that can be, and doing it again would undo
            # the changes from the other side
            for name in ('merge-all-left', 'merge-all-right', 'merge-all'):
                self.set_action_enabled(name, False)
            return

        if self.focus_pane:
            editable = self.focus_pane.get_editable()
            pane_idx = self.textview.index(self.focus_pane)
            mergeable = self.linediffer.has_mergeable_changes(pane_idx)
        else:
            editable = False
            mergeable = (False, False)

        self.set_action_enabled('merge-all-left', mergeable[0] and editable)
        self.set_action_enabled('merge-all-right', mergeable[1] and editable)

        if self.num_panes == 3 and self.textview[1].get_editable():
            mergeable = self.linediffer.has_mergeable_changes(1)
        else:
            mergeable = (False, False)

        self.set_action_enabled('merge-all', mergeable[0] or mergeable[1])

    def on_diffs_changed(self, linediffer, chunk_changes):

        for pane in range(self.num_panes):
            pane_changes = list(self.linediffer.single_changes(pane))
            self.chunkmap[pane].chunks = pane_changes

        # TODO: Break out highlight recalculation to its own method,
        # and just update chunk lists in children here.
        for gutter in self.actiongutter:
            from_pane = self.textview.index(gutter.source_view)
            to_pane = self.textview.index(gutter.target_view)
            gutter.chunks = list(linediffer.paired_all_single_changes(
                from_pane, to_pane))

        removed_chunks, added_chunks, modified_chunks = chunk_changes

        # We need to clear removed and modified chunks, and need to
        # re-highlight added and modified chunks.
        need_clearing = sorted(
            list(removed_chunks), key=merged_chunk_order)
        need_highlighting = sorted(
            list(added_chunks) + [modified_chunks], key=merged_chunk_order)

        for chunks in need_clearing:
            for i, chunk in enumerate(chunks):
                if not chunk or chunk.tag not in ("replace", "conflict"):
                    continue
                to_idx = 2 if i == 1 else 0
                bufs = self.textbuffer[1], self.textbuffer[to_idx]

                self._unmark_words(bufs[0], *chunk.to_iters(buffer_a=bufs[0]))
                self._unmark_words(bufs[1], *chunk.to_iters(buffer_b=bufs[1]))

        for chunks in need_highlighting:
            clear = chunks == modified_chunks
            for merge_cache_index, chunk in enumerate(chunks):
                if not chunk or chunk[0] not in ("replace", "conflict"):
                    continue
                to_pane = 2 if merge_cache_index == 1 else 0
                bufs = self.textbuffer[1], self.textbuffer[to_pane]
                tags = [
                    buf.get_tag_table().lookup(
                        "inline-conflict" if chunk[0] == "conflict"
                        else "inline")
                    for buf in bufs]

                buf_from_iters = chunk.to_iters(buffer_a=bufs[0])
                buf_to_iters = chunk.to_iters(buffer_b=bufs[1])
                if clear and chunk[0] == "conflict":
                    # In a conflict, the middle pane gets highlighted twice.
                    # So don't wait until the first of them is ready.
                    if merge_cache_index == 0:
                        self._unmark_words(bufs[0], *buf_from_iters)
                    self._unmark_words(bufs[1], *buf_to_iters)

                # We don't use self.buffer_texts here, as removing line
                # breaks messes with inline highlighting in CRLF cases
                text1 = bufs[0].get_text(*buf_from_iters, False)
                textn = bufs[1].get_text(*buf_to_iters, False)
                if not text1 or not textn:
                    # That's a conflict where something is only on one side
                    continue

                # Bail on long sequences, rather than try a slow comparison
                inline_limit = 20000
                if len(text1) + len(textn) > inline_limit and \
                        not self.force_highlight:

                    bufs[0].apply_tag(tags[0], *buf_from_iters)
                    bufs[1].apply_tag(tags[1], *buf_to_iters)
                    self._prompt_long_highlighting()
                    continue

                def apply_highlight(
                        bufs, tags, start_marks, end_marks, texts, to_pane,
                        chunk, clear, whole_words, matches):
                    starts = [bufs[0].get_iter_at_mark(start_marks[0]),
                              bufs[1].get_iter_at_mark(start_marks[1])]
                    ends = [bufs[0].get_iter_at_mark(end_marks[0]),
                            bufs[1].get_iter_at_mark(end_marks[1])]

                    bufs[0].delete_mark(start_marks[0])
                    bufs[0].delete_mark(end_marks[0])
                    bufs[1].delete_mark(start_marks[1])
                    bufs[1].delete_mark(end_marks[1])

                    if not self.linediffer.has_chunk(to_pane, chunk):
                        return

                    if whole_words != self.mark_whole_words:
                        # The setting has changed in the meantime
                        return

                    text1 = bufs[0].get_text(starts[0], ends[0], False)
                    textn = bufs[1].get_text(starts[1], ends[1], False)

                    if texts != (text1, textn):
                        return

                    if clear:
                        self._unmark_words(bufs[0], starts[0], ends[0])
                        self._unmark_words(bufs[1], starts[1], ends[1])

                    offsets = [ends[0].get_offset() - starts[0].get_offset(),
                               ends[1].get_offset() - starts[1].get_offset()]

                    def process_matches(match):
                        if match.tag != "equal":
                            return True
                        # Always keep matches occurring at the start or end
                        is_start = match.start_a == 0 and match.start_b == 0
                        is_end = (
                            match.end_a == offsets[0] and
                            match.end_b == offsets[1])
                        if is_start or is_end:
                            return False
                        # Remove equal matches of size less than 3
                        too_short = ((match.end_a - match.start_a < 3) or
                                     (match.end_b - match.start_b < 3))
                        return too_short

                    matches = [m for m in matches if process_matches(m)]

                    for i in range(2):
                        start, end = starts[i].copy(), starts[i].copy()
                        offset = start.get_offset()
                        for o in matches:
                            start.set_offset(offset + o[1 + 2 * i])
                            end.set_offset(offset + o[2 + 2 * i])

                            # Check whether the identified difference is just a
                            # combining diacritic. If so, we want to highlight
                            # the visual character it's a part of
                            if not start.is_cursor_position():
                                start.backward_cursor_position()
                            if not end.is_cursor_position():
                                end.forward_cursor_position()

                            bufs[i].apply_tag(tags[i], start, end)
                    self._mark_changed_parts()

                start_marks = [
                    bufs[0].create_mark(None, buf_from_iters[0], True),
                    bufs[1].create_mark(None, buf_to_iters[0], True),
                ]
                end_marks = [
                    bufs[0].create_mark(None, buf_from_iters[1], True),
                    bufs[1].create_mark(None, buf_to_iters[1], True),
                ]
                match_cb = functools.partial(
                    apply_highlight, bufs, tags, start_marks, end_marks, (text1, textn),
                    to_pane, chunk, clear and chunk[0] != "conflict",
                    self.mark_whole_words)
                self._cached_match.match(
                    text1, textn, match_cb, self.mark_whole_words)

        self._cached_match.clean(self.linediffer.diff_count())

        self._set_merge_action_sensitivity()

        # Check for self-comparison using Gio's file IDs, so that we catch
        # symlinks, admin:// URIs and similar situations.
        duplicate_file = None
        seen_file_ids = []
        for tb in self.textbuffer:
            if not tb.data.gfile or tb.data.file_id is None:
                continue
            if tb.data.file_id in seen_file_ids:
                duplicate_file = tb.data.label
                break
            seen_file_ids.append(tb.data.file_id)

        if duplicate_file:
            for index in range(self.num_panes):
                primary = _("File {} is being compared to itself").format(duplicate_file)
                self.msgarea_mgr[index].add_dismissable_msg(
                    'dialog-warning-symbolic', primary, '', self.msgarea_mgr)
        elif self.linediffer.sequences_identical():
            error_message = True in [m.has_message() for m in self.msgarea_mgr]
            if self.num_panes == 1 or error_message or self._is_blank():
                return
            hidden_difference = self._find_hidden_difference()
            for index, mgr in enumerate(self.msgarea_mgr):
                primary = _("Files are identical")
                secondary_text = None
                # TODO: Currently this only checks to see whether text filters
                # are active, and may be altering the comparison. It would be
                # better if we only showed this message if the filters *did*
                # change the text in question.
                active_filters = any([f.active for f in self.text_filters])

                if active_filters:
                    secondary_text = _("Text filters are being used, and may "
                                       "be masking differences between files. "
                                       "Would you like to compare the "
                                       "unfiltered files?")
                elif hidden_difference:
                    primary, secondary_text = hidden_difference

                msgarea = mgr.new_from_text_and_icon(primary, secondary_text)
                mgr.set_msg_id(FileDiff.MSG_SAME)
                button = msgarea.add_button(_("Hide"), Gtk.ResponseType.CLOSE)
                if index == 0:
                    button.props.label = _("Hi_de")

                if active_filters:
                    msgarea.add_button(_("Show without filters"),
                                       Gtk.ResponseType.OK)

                msgarea.connect("response", self.on_msgarea_identical_response)
                msgarea.show_all()
        else:
            for m in self.msgarea_mgr:
                if m.get_msg_id() == FileDiff.MSG_SAME:
                    m.clear()

    def _find_hidden_difference(self) -> Optional[Tuple[str, str]]:
        """Explain why files aren't identical even if their text is

        Returns the two parts of a message, or None if there's no difference.
        """
        panes = range(self.num_panes)
        data = [self.textbuffer[pane].data for pane in panes]
        descriptions = []
        same_charset = True
        if all(d.format for d in data):
            try:
                formats = [self.get_new_format(pane) for pane in panes]
            except GLib.Error:
                return None
            if misc.all_same([format.content for format in formats]):
                return None
            same_charset = misc.all_same([f.charset for f in formats])
            names = dict(NEWLINES.values())
            for format in formats:
                parts = [] if same_charset else [format.charset]
                parts += [names[newline] for newline in format.newlines]
                if not format.has_final_newline:
                    parts.append(_("no newline at the end"))
                descriptions.append(", ".join(parts) or _("empty file"))
        else:
            newlines = [d.sourcefile.get_newline_type() for d in data]
            if misc.all_same(newlines):
                return None
            descriptions = [NEWLINES[newline][1] for newline in newlines]

        details = GLib.markup_escape_text("\n".join(
            f"\t{d.label}: {text}" for d, text in zip(data, descriptions)))
        if same_charset:
            return _("Files differ in line endings only"), _(
                "Files are identical except for differing line "
                "endings:\n%s") % details
        return _("Files differ in encoding only"), _(
            "Files have the same text in different encodings:\n%s") % details

    def _prompt_long_highlighting(self):
        if self.msgarea_mgr[1].get_msg_id() == FileDiff.MSG_CONFLICTS:
            # That's more important
            return

        def on_msgarea_highlighting_response(msgarea, respid):
            for mgr in self.msgarea_mgr:
                mgr.clear()
            if respid == Gtk.ResponseType.OK:
                self.force_highlight = True
                self.refresh_comparison()

        for index, mgr in enumerate(self.msgarea_mgr):
            msgarea = mgr.new_from_text_and_icon(
                _("Change highlighting incomplete"),
                _("Some changes were not highlighted because they were too "
                  "large. You can force Meld to take longer to highlight "
                  "larger changes, though this may be slow."),
            )
            mgr.set_msg_id(FileDiff.MSG_SLOW_HIGHLIGHT)
            button = msgarea.add_button(_("Hi_de"), Gtk.ResponseType.CLOSE)
            if index == 0:
                button.props.label = _("Hi_de")
            button = msgarea.add_button(
                _("Keep highlighting"), Gtk.ResponseType.OK)
            if index == 0:
                button.props.label = _("_Keep highlighting")
            msgarea.connect("response",
                            on_msgarea_highlighting_response)
            msgarea.show_all()

    def _prompt_load_long_lines(self, pane, primary, secondary):
        # Rather than failing outright on very long lines, offer the user
        # the chance to load the files anyway.
        def on_load_anyway_response(msgarea, respid):
            for mgr in self.msgarea_mgr:
                mgr.clear()
            if respid == Gtk.ResponseType.OK:
                self.force_load = True
                buffers = self.textbuffer[:self.num_panes]
                gfiles = [b.data.gfile for b in buffers]
                encodings = [b.data.encoding for b in buffers]
                self.set_files(gfiles, encodings=encodings)

        mgr = self.msgarea_mgr[pane]
        msgarea = mgr.new_from_text_and_icon(
            primary, secondary, "dialog-warning-symbolic"
        )
        mgr.set_msg_id(FileDiff.MSG_LINE_TOO_LONG)
        msgarea.add_button(_("Hi_de"), Gtk.ResponseType.CLOSE)
        msgarea.add_button(_("_Load anyway"), Gtk.ResponseType.OK)
        msgarea.connect("response", on_load_anyway_response)
        msgarea.show_all()

    def on_msgarea_identical_response(self, msgarea, respid):
        for mgr in self.msgarea_mgr:
            mgr.clear()
        if respid == Gtk.ResponseType.OK:
            self.text_filters = []
            self.refresh_comparison()

    @user_critical(
        _("Saving failed"),
        _("Please consider copying any critical changes to "
          "another program or file to avoid data loss."),
    )
    def save_and_continue(
        self, pane: int, callback: Callable[[], None],
    ) -> bool:
        """Save a file, and do something else if and when that has worked

        :returns: Whether saving has started, rather than having been refused
        """
        is_started = self.save_file(pane)
        # It isn't done yet. And if there's a question about it in the message
        # area, the user may still agree.
        self._after_saving = pane, callback
        return is_started

    def save_file(self, pane, saveas=False, force_overwrite=False):
        buf = self.textbuffer[pane]
        bufdata = buf.data
        if not force_overwrite:
            self._after_saving = None
        if (pane == 1 and self.comparison_mode == FileComparisonMode.AutoMerge
                and not force_overwrite and not self._confirm_merge()):
            return False
        if saveas or not (bufdata.gfile or bufdata.savefile) \
                or not bufdata.writable:
            if pane == 0:
                prompt = _("Save Left Pane As")
            elif pane == 1 and self.num_panes == 3:
                prompt = _("Save Middle Pane As")
            else:
                prompt = _("Save Right Pane As")
            gfile = prompt_save_filename(prompt, self)
            if not gfile:
                return False
            bufdata.label = gfile.get_path()
            bufdata.gfile = gfile
            bufdata.savefile = None
            bufdata.origin = bufdata.staged_file = None
            self._forget_versions()
            self.filelabel[pane].props.custom_label = None
            self.filelabel[pane].props.gfile = gfile
            # If there is such a file, then it's not what the user is seeing
            force_overwrite = True

        if bufdata.staged_file and not force_overwrite:
            if not self._check_staging_area(pane):
                return False
        elif not force_overwrite and not bufdata.current_on_disk():
            primary = (
                _("File %s has changed on disk since it was opened") %
                bufdata.gfiletarget.get_parse_name())
            secondary = _("If you save it, any external changes will be lost.")
            if bufdata.is_gone():
                primary = (
                    _("File %s doesn’t exist any more") %
                    bufdata.gfiletarget.get_parse_name())
                secondary = _("Either someone has deleted it, or its drive "
                              "isn’t connected. If you save it, there will be "
                              "a new file in this place.")
            elif get_local_path(bufdata.gfiletarget):
                secondary = _("If you save it, the other version will be in "
                              "the trash.")
            msgarea = self.msgarea_mgr[pane].new_from_text_and_icon(
                primary, secondary, "dialog-warning-symbolic"
            )
            msgarea.add_button(_("Save Anyway"), Gtk.ResponseType.ACCEPT)
            msgarea.add_button(_("Don’t Save"), Gtk.ResponseType.CLOSE)

            def on_file_changed_response(msgarea, response_id, *args):
                self.msgarea_mgr[pane].clear()
                if response_id == Gtk.ResponseType.ACCEPT:
                    self.save_file(pane, saveas, force_overwrite=True)

            msgarea.connect("response", on_file_changed_response)
            msgarea.show_all()
            return False

        if bufdata.staged_file:
            GLib.idle_add(self._stage, pane, priority=GLib.PRIORITY_HIGH)
            return True

        if get_local_path(bufdata.gfiletarget):
            # Whoever wants to close this tab has to be done before we are
            GLib.idle_add(
                self._save_local_file, pane, force_overwrite,
                priority=GLib.PRIORITY_HIGH)
            return True

        saver = GtkSource.FileSaver.new_with_target(
            self.textbuffer[pane], bufdata.sourcefile, bufdata.gfiletarget)
        # TODO: Think about removing this flag and above handling, and instead
        # handling the GtkSource.FileSaverError.EXTERNALLY_MODIFIED error
        if force_overwrite:
            saver.set_flags(GtkSource.FileSaverFlags.IGNORE_MODIFICATION_TIME)
        bufdata.disconnect_monitor()
        saver.save_async(
            GLib.PRIORITY_HIGH,
            callback=self.file_saved_cb,
            user_data=(pane,)
        )
        return True

    @user_critical(
        _("Saving failed"),
        _("Please consider copying any critical changes to "
          "another program or file to avoid data loss."),
    )
    def _save_local_file(self, pane: int, keep_other_version: bool) -> None:
        """Save a file without taking any risk

        In contrast to GtkSourceView's way of doing it, only those lines
        change that have been edited, and the previous version stays intact
        until the new one has reached the disk.
        """
        buf = self.textbuffer[pane]
        gfile = buf.data.gfiletarget
        filename = GLib.markup_escape_text(gfile.get_parse_name())
        try:
            format = self.get_new_format(pane)
        except GLib.Error:
            self._show_save_error(gfile.get_parse_name(), _(
                "File “{}” contains characters that can’t be encoded "
                "using its current encoding “{}”."
            ).format(filename, self._get_format(pane).charset))
            return

        path = gfile.get_path()
        buf.data.disconnect_monitor()
        try:
            if self.meta.get('make_folders'):
                # A new file from a patch may belong into a new folder
                os.makedirs(os.path.dirname(path), exist_ok=True)
            if (keep_other_version or self._replaces_other_work(pane)) and (
                    os.path.exists(path)):
                safewrite.copy_to_trash(path)
            safewrite.save(path, format.content)
        except (OSError, safewrite.WriteError) as err:
            reason = getattr(err, "strerror", None) or str(err)
            secondary = _("Couldn’t save file due to:\n%s") % (
                GLib.markup_escape_text(reason))
            if getattr(err, "not_restored", None):
                secondary += "\n\n" + _(
                    "The file may be damaged. Its previous version is in the "
                    "trash.")
            self._show_save_error(gfile.get_parse_name(), secondary)
            return
        finally:
            buf.data.connect_monitor()
        buf.data.set_saved(format)
        self._finish_saving(pane)

    def _check_staging_area(self, pane: int) -> bool:
        """Ask before replacing what someone else has staged"""
        staged_file = self.textbuffer[pane].data.staged_file
        try:
            if staged_file.is_current():
                return True
        except StagingError as err:
            self._show_save_error(
                staged_file.name, GLib.markup_escape_text(str(err)))
            return False
        response = misc.modal_dialog(
            primary=_("The staging area has changed in the meantime"),
            secondary=_(
                "If you save your version of {name}, it replaces the one that "
                "is there now.").format(
                    name=GLib.markup_escape_text(staged_file.name)),
            buttons=(
                (_("_Cancel"), Gtk.ResponseType.CANCEL, None),
                (_("_Save Anyway"), Gtk.ResponseType.OK,
                 Gtk.STYLE_CLASS_DESTRUCTIVE_ACTION),
            ),
            parent=self, messagetype=Gtk.MessageType.QUESTION)
        if response == Gtk.ResponseType.OK:
            return True
        self.state = ComparisonState.Normal
        return False

    def _stage(self, pane: int) -> None:
        """Save a text into the staging area"""
        data = self.textbuffer[pane].data
        # The other pane may have been used for something else
        versions = self.meta.get('versions')
        try:
            if versions:
                charset, content, is_file = versions.get_content(pane)
            else:
                format = self.get_new_format(pane)
                charset, content, is_file = (
                    format.charset, format.content, False)
            content = data.staged_file.save(content, is_file=is_file)
        except (StagingError, GLib.Error) as err:
            self._show_save_error(data.staged_file.name, GLib.markup_escape_text(
                getattr(err, "message", None) or str(err)))
            return
        # From now on, this is also what we get when loading it again
        data.disconnect_monitor()
        try:
            safewrite.save(data.gfile.get_path(), content)
        except (OSError, safewrite.WriteError):
            # It's just a temporary file
            log.exception("Couldn't write the staged version")
        finally:
            data.connect_monitor()
        buf = self.textbuffer[pane]
        try:
            format = TextFormat(
                content, charset, self._get_format(pane).usual_newline)
            is_same = format.has_text(buf.get_text(*buf.get_bounds(), False))
        except GLib.Error:
            is_same = False
        if is_same:
            data.set_saved(format)
        if versions:
            versions.on_staged()
        update_lists(data.staged_file.path)
        self._finish_saving(pane)
        if not is_same and self.state != ComparisonState.Closing:
            # Git has changed it, for example because of the attribute
            # "ident". What we show has to be what's there.
            self.replace_versions({pane: (data.gfile, None)}, keep_view=True)

    def _replaces_other_work(self, pane: int) -> bool:
        """Whether saving replaces something that isn't on the screen"""
        data = self.textbuffer[pane].data
        if not data.hides_target:
            return False
        versions = self._merged_versions or [
            buf.data.format for buf in self.textbuffer[:self.num_panes]]
        contents = [version.content for version in versions if version]
        if data.target_content in contents:
            return False
        # In a merge, it's normal that this file is full of conflicts
        return len(contents) < 3 or not automerge.is_undecided(
            data.target_content, *contents)

    def _get_format(self, pane: int) -> TextFormat:
        """Find out how to turn the text of a pane into a file"""
        data = self.textbuffer[pane].data
        if data.format:
            return data.format
        if data.sourcefile.get_encoding():
            newline, _name = NEWLINES[data.sourcefile.get_newline_type()]
            return TextFormat(
                charset=data.encoding.get_charset(), newline=newline)
        # This is a new file, so its text most likely comes from another pane
        others = [buf.data.format for buf in self.textbuffer[:self.num_panes]]
        return next((other for other in others if other), TextFormat())

    def get_new_format(self, pane: int) -> TextFormat:
        """Get what a file contains if we save it now"""
        buf = self.textbuffer[pane]
        text = buf.get_text(*buf.get_bounds(), False)
        return self._get_format(pane).with_text(text)

    def file_saved_cb(self, saver, result, user_data):
        gfile = saver.get_location()
        pane = user_data[0]
        buf = saver.get_buffer()
        buf.data.connect_monitor()

        try:
            saver.save_finish(result)
        except GLib.Error as err:
            # TODO: Handle recoverable error cases, like external modifications
            # or invalid buffer characters.
            filename = GLib.markup_escape_text(
                gfile.get_parse_name())

            if err.matches(Gio.io_error_quark(), Gio.IOErrorEnum.INVALID_DATA):
                encoding = saver.get_file().get_encoding()
                secondary = _(
                    "File “{}” contains characters that can’t be encoded "
                    "using its current encoding “{}”."
                ).format(filename, encoding.to_string())
            else:
                secondary = _("Couldn’t save file due to:\n%s") % (
                    GLib.markup_escape_text(str(err)))

            self._show_save_error(gfile.get_parse_name(), secondary)
            return

        buf.data.update_mtime()
        self._finish_saving(pane)

    def _show_save_error(self, name: str, secondary: str) -> None:
        filename = GLib.markup_escape_text(name)
        misc.error_dialog(
            primary=_("Could not save file %s.") % filename,
            secondary=secondary,
        )
        self.state = ComparisonState.SavingError

    def _finish_saving(self, pane: int) -> None:
        buf = self.textbuffer[pane]
        self.undosequence.checkpoint(buf)
        self.file_changed_signal.emit(buf.data.gfiletarget.get_path())
        if pane == 1 and self.num_panes == 3:
            self.meta['middle_saved'] = True

        if self._after_saving and self._after_saving[0] == pane:
            _pane, callback = self._after_saving
            self._after_saving = None
            GLib.idle_add(callback)

        if self.state == ComparisonState.Closing:
            if not any(b.get_modified() for b in self.textbuffer):
                self.on_delete_event()
        else:
            self.state = ComparisonState.Normal

    def paste_patch(self, pane: int = -1) -> None:
        """Show what the patch in the clipboard does to one of the files

        :param pane: The one that it's about, by default the one with the focus
        """
        if self.comparison_mode == FileComparisonMode.AutoMerge:
            misc.error_dialog(
                primary=_("There’s no place for a patch in a merge"),
                secondary=_(
                    "Finish the merge first. Then open the file again, and "
                    "paste the patch there."))
            return
        if pane < 0 and self.cursor.pane is not None:
            pane = self.cursor.pane
        self.patch_paster.paste(pane)

    def _get_file_menu_entries(self, pane: int) -> List[MenuEntry]:
        base = self.patch_paster.find_base(pane)
        label = _("_Paste Patch")
        if base is not None:
            label = _("_Paste Patch for “{name}”").format(
                name=self.patch_paster.get_name(base).replace("_", "__"))
        return [MenuEntry(
            label, "<Primary><Shift>V", lambda: self.paste_patch(pane))]

    def action_format_as_patch(self, *extra):
        buffers = self.textbuffer[:self.num_panes]
        missing = [
            pane for pane, buf in enumerate(buffers)
            if buf.data.gfile and not buf.data.gfile.query_exists()]
        if any(buf.data.state == MeldBufferState.LOADING or (
                buf.data.state == MeldBufferState.LOAD_ERROR
                and pane not in missing)
                for pane, buf in enumerate(buffers)):
            misc.error_dialog(
                primary=_("There’s no patch without the files"),
                secondary=_("One of the files couldn’t be loaded completely."))
            return

        info = self.meta.get('patch') or PatchInfo()
        contents: List[Optional[bytes]] = []
        for pane, buf in enumerate(buffers):
            try:
                content = self.get_new_format(pane).content
            except GLib.Error:
                misc.error_dialog(
                    primary=_("There’s no patch for this text"),
                    secondary=_(
                        "“{}” contains characters that can’t be encoded "
                        "using its current encoding “{}”.").format(
                            GLib.markup_escape_text(buf.data.label),
                            self._get_format(pane).charset))
                return
            is_absent = pane in info.absent or pane in missing
            contents.append(None if is_absent and not content else content)

        def create(old: int, new: int) -> Creation:
            name = info.name or self._get_patch_name(old, new)
            yield name
            return create_file_patch(name, contents[old], contents[new])

        name = info.name or self._get_patch_name(info.old, 1 - info.old)
        dialog = PatchDialog(
            self, self._get_version_titles(info), [Scope("", create)],
            info=info,
            filename=os.path.splitext(os.path.basename(name))[0] + ".patch")
        dialog.run()

    def _get_patch_name(self, old: int, new: int) -> str:
        """Find out which name a patch should have for a file

        That's the end that the paths of both versions have in common. If their
        names are different, then it's the name of the file that the patch is
        for.
        """
        parts = []
        for pane in (old, new):
            gfile = self.textbuffer[pane].data.gfiletarget
            path = gfile and (gfile.get_path() or gfile.get_basename())
            parts.append([part for part in (path or "").split(os.sep) if part])
        common = []
        for part, other in zip(*map(reversed, parts)):
            if part != other:
                break
            common.insert(0, part)
        if common:
            return os.sep.join(common)
        return (parts[0] or parts[1] or ["untitled.txt"])[-1]

    def _get_version_titles(self, info: PatchInfo) -> List[str]:
        if info.titles:
            return list(info.titles)
        labels = [*self.meta.get('labels', ()), None, None, None]
        gfiles = [b.data.gfiletarget for b in self.textbuffer[:self.num_panes]]
        if not any(gfiles):
            sides = [_("left text"), _("middle text"), _("right text")]
            return [sides[0], *sides[4 - self.num_panes:]]
        titles = [
            label or (gfile.get_basename() if gfile else _("<unnamed>"))
            for label, gfile in zip(labels, gfiles)]
        return [
            title if titles.count(title) == 1
            else self.filelabel[pane].props.label
            for pane, title in enumerate(titles)]

    def update_buffer_writable(self, buf):
        writable = buf.data.writable
        self.recompute_label()
        index = self.textbuffer.index(buf)
        # In a merge, it's only the result that can change
        self.readonlytoggle[index].props.visible = not writable and (
            index == 1 or self.comparison_mode != FileComparisonMode.AutoMerge)
        self.set_buffer_editable(buf, writable)

    def set_buffer_editable(self, buf, editable):
        index = self.textbuffer.index(buf)
        self.readonlytoggle[index].set_active(not editable)
        self.readonlytoggle[index].get_child().props.icon_name = (
            'changes-allow-symbolic' if editable else
            'changes-prevent-symbolic')
        self.textview[index].set_editable(editable)
        self.on_cursor_position_changed(buf, None, True)

    @with_focused_pane
    def action_save(self, pane, *args):
        self.save_file(self._find_pane_to_save(pane))

    @with_focused_pane
    def action_save_as(self, pane, *args):
        self.save_file(pane, saveas=True)

    def action_save_all(self, *args):
        for i in range(self.num_panes):
            if self.textbuffer[i].get_modified():
                self.save_file(i)

    @Gtk.Template.Callback()
    def on_file_save_button_clicked(self, button):
        idx = self.file_save_button.index(button)
        self.save_file(idx)

    @Gtk.Template.Callback()
    def on_file_selected(
            self, button: Gtk.Button, pane: int, file: Gio.File) -> None:

        if not self.check_unsaved_changes():
            return

        self._forget_versions()
        self.set_file(pane, file)

    def _get_focused_pane(self):
        for i in range(self.num_panes):
            if self.textview[i].is_focus():
                return i
        return -1

    def check_unsaved_changes(self, buffers=None):
        """Confirm discard of any unsaved changes

        Unlike `check_save_modified`, this does *not* prompt the user
        to save, but rather just confirms whether they want to discard
        changes. This simplifies call sites a *lot* because they don't
        then need to deal with the async state/callback issues
        associated with saving a file.
        """
        buffers = buffers or self.textbuffer
        unsaved = [b.data.label for b in buffers if b.get_modified()]
        if not unsaved:
            return True

        builder = Gtk.Builder.new_from_resource(
            '/org/gnome/meld/ui/revert-dialog.ui')
        dialog = builder.get_object('revert_dialog')
        dialog.set_transient_for(self.get_toplevel())

        filelist = Gtk.Label("\n".join(["\t• " + f for f in unsaved]))
        filelist.props.xalign = 0.0
        filelist.show()
        message_area = dialog.get_message_area()
        message_area.pack_start(filelist, expand=False, fill=True, padding=0)

        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def action_revert(self, *extra):
        if not self.check_unsaved_changes():
            return

        buffers = self.textbuffer[:self.num_panes]
        gfiles = [b.data.gfile for b in buffers]
        encodings = [b.data.encoding for b in buffers]
        self.set_files(gfiles, encodings=encodings)

    def revert_pane(self, *extra):
        pane = extra[0]
        if not self.check_unsaved_changes(self.textbuffer[pane:pane + 1]):
            return

        data = self.textbuffer[pane].data
        self.set_file(pane, data.gfile, data.encoding)

    def action_refresh(self, *extra):
        self.refresh_comparison()

    def queue_draw(self, junk=None):
        for t in self.textview:
            t.queue_draw()
        for i in range(self.num_panes - 1):
            self.linkmap[i].queue_draw()
        for gutter in self.actiongutter:
            gutter.queue_draw()

    @Gtk.Template.Callback()
    def on_readonly_button_toggled(self, button):
        index = self.readonlytoggle.index(button)
        buf = self.textbuffer[index]
        self.set_buffer_editable(buf, not button.get_active())

    @with_scroll_lock('_sync_hscroll_lock')
    def _sync_hscroll(self, adjustment):
        val = adjustment.get_value()
        for sw in self.scrolledwindow[:self.num_panes]:
            adj = sw.get_hadjustment()
            if adj is not adjustment:
                adj.set_value(val)

    @with_scroll_lock('_sync_vscroll_lock')
    def _sync_vscroll(self, adjustment, master):
        syncpoint = misc.calc_syncpoint(adjustment)

        # Sync point in buffer coords; this will usually be the middle
        # of the screen, except at the top and bottom of the document.
        sync_y = (
            adjustment.get_value() + adjustment.get_page_size() * syncpoint)

        # Find the target line. This is a float because, especially for
        # wrapped lines, the sync point may be half way through a line.
        # Not doing this calculation makes scrolling jerky.
        sync_iter, _ = self.textview[master].get_line_at_y(int(sync_y))
        line_y, height = self.textview[master].get_line_yrange(sync_iter)
        height = height or 1
        target_line = sync_iter.get_line() + ((sync_y - line_y) / height)

        # In the case of two pane scrolling, it's clear how to bind
        # scrollbars: if the user moves the left pane, we move the
        # right pane, and vice versa.
        #
        # For three pane scrolling, we want panes to be tied, but need
        # an influence mapping. In Meld, all influence flows through
        # the middle pane, e.g., the user moves the left pane, that
        # moves the middle pane, and the middle pane moves the right
        # pane. If the user moves the middle pane, then the left and
        # right panes are moved directly.

        scrollbar_influence = ((1, 2), (0, 2), (1, 0))

        for i in scrollbar_influence[master][:self.num_panes - 1]:
            adj = self.scrolledwindow[i].get_vadjustment()

            # Find the chunk, or more commonly the space between
            # chunks, that contains the target line.
            #
            # This is a naive linear search that remains because it's
            # never shown up in profiles. We can't reuse our line cache
            # here; it doesn't have the necessary information in three-
            # way diffs.
            mbegin, mend = 0, self.textbuffer[master].get_line_count()
            obegin, oend = 0, self.textbuffer[i].get_line_count()
            for chunk in self.linediffer.pair_changes(master, i):
                if chunk.start_a >= target_line:
                    mend = chunk.start_a
                    oend = chunk.start_b
                    break
                elif chunk.end_a >= target_line:
                    mbegin, mend = chunk.start_a, chunk.end_a
                    obegin, oend = chunk.start_b, chunk.end_b
                    break
                else:
                    mbegin = chunk.end_a
                    obegin = chunk.end_b

            fraction = (target_line - mbegin) / ((mend - mbegin) or 1)
            other_line = obegin + fraction * (oend - obegin)

            # At this point, we've identified the line within the
            # corresponding chunk that we want to sync to.
            it = self.textbuffer[i].get_iter_at_line(int(other_line))
            val, height = self.textview[i].get_line_yrange(it)
            # Special case line-height adjustment for EOF
            line_factor = 1.0 if it.is_end() else other_line - int(other_line)
            val += line_factor * height
            if syncpoint > 0.5:
                # If we're in the last half page, gradually factor in
                # the overscroll margin.
                overscroll_scale = (syncpoint - 0.5) / 0.5
                overscroll_height = self.textview[i].get_bottom_margin()
                val += overscroll_height * overscroll_scale
            val -= adj.get_page_size() * syncpoint
            val = min(max(val, adj.get_lower()),
                      adj.get_upper() - adj.get_page_size())
            val = math.floor(val)
            adj.set_value(val)

            # If we just changed the central bar, make it the master
            if i == 1:
                master, target_line = 1, other_line

        # FIXME: We should really hook into the adjustments directly on
        # the widgets instead of doing this.
        for lm in self.linkmap:
            lm.queue_draw()
        for gutter in self.actiongutter:
            gutter.queue_draw()

    def set_num_panes(self, n):
        if n == self.num_panes or n not in (1, 2, 3):
            return

        self.num_panes = n
        for widget in (
                self.vbox[:n] + self.file_toolbar[:n] + self.sourcemap[:n] +
                self.linkmap[:n - 1] + self.dummy_toolbar_linkmap[:n - 1] +
                self.statusbar[:n] +
                self.chunkmap[:n] +
                self.actiongutter[:(n - 1) * 2] +
                self.dummy_toolbar_actiongutter[:(n - 1) * 2]):
            widget.show()

        for widget in (
                self.vbox[n:] + self.file_toolbar[n:] + self.sourcemap[n:] +
                self.linkmap[n - 1:] + self.dummy_toolbar_linkmap[n - 1:] +
                self.statusbar[n:] +
                self.chunkmap[n:] +
                self.actiongutter[(n - 1) * 2:] +
                self.dummy_toolbar_actiongutter[(n - 1) * 2:]):
            widget.hide()

        self.set_action_enabled('format-as-patch', n > 1)

        def chunk_iter(i):
            def chunks(bounds):
                for chunk in self.linediffer.single_changes(i, bounds):
                    yield chunk
            return chunks

        def current_chunk_check(i):
            def chunks(change):
                if self.cursor.chunk is None or (
                        self.cursor.chunk >= self.linediffer.diff_count()):
                    # Right after a new comparison, it's still the old one
                    return False
                if self.num_panes == 2:
                    return change == self.linediffer.get_chunk(
                        self.cursor.chunk, i)
                chunk = self.linediffer.locate_chunk(i, change[1])[0]
                return chunk == self.cursor.chunk
            return chunks

        for (w, i) in zip(self.textview, range(self.num_panes)):
            w.chunk_iter = chunk_iter(i)
            w.current_chunk_check = current_chunk_check(i)

        for (w, i) in zip(self.linkmap, (0, self.num_panes - 2)):
            w.associate(self, self.textview[i], self.textview[i + 1])

        for i in range(self.num_panes):
            self.file_save_button[i].set_sensitive(
                self.textbuffer[i].get_modified())
        self.queue_draw()
        self.recompute_label()

    @with_focused_pane
    def action_cut(self, pane, *args):
        buffer = self.textbuffer[pane]
        view = self.textview[pane]

        clipboard = view.get_clipboard(Gdk.SELECTION_CLIPBOARD)
        buffer.cut_clipboard(clipboard, view.get_editable())
        view.scroll_to_mark(buffer.get_insert(), 0.1, False, 0, 0)

    @with_focused_pane
    def action_copy(self, pane, *args):
        buffer = self.textbuffer[pane]
        view = self.textview[pane]

        clipboard = view.get_clipboard(Gdk.SELECTION_CLIPBOARD)
        buffer.copy_clipboard(clipboard)

    @with_focused_pane
    def action_paste(self, pane, *args):
        buffer = self.textbuffer[pane]
        view = self.textview[pane]

        self.on_textview_paste_clipboard(view)
        clipboard = view.get_clipboard(Gdk.SELECTION_CLIPBOARD)
        buffer.paste_clipboard(clipboard, None, view.get_editable())
        view.scroll_to_mark(buffer.get_insert(), 0.1, False, 0, 0)

    def on_textview_paste_clipboard(self, view: Gtk.TextView) -> None:
        """Take note if someone starts filling a blank comparison"""
        buf = view.get_buffer()
        self._filled_buffer = (
            None if buf.data.gfiletarget or buf.get_char_count() else buf)

    def on_paste_done(self, buf: Gtk.TextBuffer, *args) -> None:
        """After pasting the first text, go where the second one belongs"""
        self.patch_paster.offer()
        if buf is not self._filled_buffer or not buf.get_char_count():
            return
        self._filled_buffer = None
        for view in self.textview[:self.num_panes]:
            other = view.get_buffer()
            if not other.data.gfiletarget and not other.get_char_count():
                view.grab_focus()
                break

    def copy_chunk(self, src, dst, chunk, copy_up):
        b0, b1 = self.textbuffer[src], self.textbuffer[dst]
        start = b0.get_iter_at_line_or_eof(chunk.start_a)
        end = b0.get_iter_at_line_or_eof(chunk.end_a)
        t0 = b0.get_text(start, end, False)

        if copy_up:
            chunk = chunk._replace(end_b=chunk.start_b)
        else:
            chunk = chunk._replace(start_b=chunk.end_b)
        t0 = adapt_last_newline(b0, b1, chunk, t0)
        dst_start = b1.get_iter_at_line_or_eof(chunk.start_b)
        after_exchange = self._before_exchange(src, dst, chunk)
        mark0 = b1.create_mark(None, dst_start, True)
        new_end = b1.insert_at_line(chunk.start_b, t0, b0.get_newline())
        mark1 = b1.create_mark(None, new_end, True)
        after_exchange(
            b1.get_iter_at_line(chunk.start_b).get_offset(),
            new_end.get_offset())
        # FIXME: If the inserted chunk ends up being an insert chunk, then
        # this animation is not visible; this happens often in three-way diffs
        self.textview[dst].add_fading_highlight(mark0, mark1, 'insert', 500000)

    def replace_chunk(self, src, dst, chunk):
        b0, b1 = self.textbuffer[src], self.textbuffer[dst]
        src_start = b0.get_iter_at_line_or_eof(chunk.start_a)
        src_end = b0.get_iter_at_line_or_eof(chunk.end_a)
        dst_start = b1.get_iter_at_line_or_eof(chunk.start_b)
        dst_end = b1.get_iter_at_line_or_eof(chunk.end_b)
        t0 = b0.get_text(src_start, src_end, False)
        t0 = adapt_last_newline(b0, b1, chunk, t0)
        after_exchange = self._before_exchange(src, dst, chunk)
        is_deletion = chunk.start_a == chunk.end_a
        if is_deletion and chunk.end_b >= b1.get_line_count():
            # See delete_chunk()
            dst_start.backward_cursor_position()
        mark0 = b1.create_mark(None, dst_start, True)
        b1.begin_user_action()
        b1.delete(dst_start, dst_end)
        new_end = (
            dst_start if is_deletion
            else b1.insert_at_line(chunk.start_b, t0, b0.get_newline()))
        b1.place_cursor(b1.get_iter_at_line(chunk.start_b))
        b1.end_user_action()
        mark1 = b1.create_mark(None, new_end, True)
        end = new_end.get_offset()
        after_exchange(
            end if is_deletion
            else b1.get_iter_at_line(chunk.start_b).get_offset(), end)
        self._stay_between_changes(src, src_end.get_offset(), dst, end)
        self._remember_positions()
        if is_deletion:
            # TODO: Need a more specific colour here; conflict is wrong
            colour = 'conflict'
        else:
            # FIXME: If the inserted chunk ends up being an insert chunk, then
            # this animation is not visible; this happens often in three-way
            # diffs
            colour = 'insert'
        self.textview[dst].add_fading_highlight(mark0, mark1, colour, 500000)

    def _get_other_positions(
        self,
    ) -> Iterator[Tuple[Sequence[Position], Anchor]]:
        """Get all positions that have to move along when copying text"""
        for marks in self.syncpoints.valid_points():
            yield marks, Anchor.Line
        if not self._is_tracking_conflicts:
            return
        for state in self._conflicts:
            conflict = state.conflict
            sides = (0, conflict.left), (2, conflict.right)
            (left, left_end), (right, right_end) = (
                self._get_range(pane, lines) for pane, lines in sides)
            if conflict.is_after_end:
                left, right = (
                    self._get_line_end(pane, lines[0] - 1)
                    for pane, lines in sides)
                yield (left, state.start, right), Anchor.LineEnd
            else:
                yield (left, state.start, right), Anchor.Character
            yield (left_end, state.end, right_end), Anchor.Character

    def _get_line_end(self, pane: int, line: int) -> int:
        """Get the last character of a line, or -1 if there's no such line"""
        if line < 0:
            return -1
        it = self.textbuffer[pane].get_iter_at_line(line)
        if not it.ends_line():
            it.forward_to_line_end()
        return it.get_offset()

    def _get_range(
        self, pane: int, lines: Sequence[int],
    ) -> Tuple[int, int]:
        """Turn lines into characters"""
        start, end = (
            self.textbuffer[pane].get_iter_at_line_or_eof(line).get_offset()
            for line in lines)
        return start, end

    def _before_exchange(
        self, src: int, dst: int, chunk: DiffChunk,
    ) -> Callable[[int, int], None]:
        """Prepare for copying text. Returns a function to call after that."""
        return self._keep_positions(
            src, dst, self._get_range(src, chunk[1:3]),
            self._get_range(dst, chunk[3:5]))

    def _keep_positions(
        self, src: int, dst: int, src_range: Sequence[int],
        dst_range: Sequence[int],
    ) -> Callable[[int, int], None]:
        self._remember_positions()
        keep = self.splits.before_exchange(src, dst, src_range, dst_range)

        def after_exchange(start: int, end: int) -> None:
            keep(start, end)
            for conflict in self._conflicts:
                if conflict.is_partial and not conflict.is_open:
                    # Now it's all of a version
                    conflict.is_partial = False
            self._compare_after_moving_marks()
            self._remember_positions()
        return after_exchange

    def _compare_after_moving_marks(self) -> None:
        """Make the comparison match the marks that it depends on"""
        if self.linediffer.syncpoints:
            self.linediffer.recompare(self.buffer_filtered)
        elif self.splits.is_active or self._is_tracking_conflicts:
            self.linediffer.update_splits(self.buffer_filtered)
        else:
            return
        self._update_current_change()
        self._update_conflict_message()

    def _update_current_change(self) -> None:
        """Update what depends on the cursor, even if something else has focus"""
        if self.focus_pane:
            self.on_cursor_position_changed(
                self.focus_pane.get_buffer(), None, True)

    def replace_words(
        self, src: int, dst: int, piece: Piece, *, is_selection: bool,
    ) -> None:
        """Replace just a part of a line, or any other piece of text"""
        b0, b1 = self.textbuffer[src], self.textbuffer[dst]
        pair = min(src, dst)
        src_start, src_end = piece.get_range(src - pair)
        start, end = piece.get_range(dst - pair)
        text = self.splits.get_text(src - pair, piece, pair)
        insert_line = None
        newline = ""
        if not is_selection:
            chunk = self.get_action_chunk(src, dst)
            if chunk.start_b == chunk.end_b:
                # It's a new line that we only want a part of. Still, this must
                # not end up in front of the next line.
                insert_line = chunk.start_b
                if insert_line < b1.get_line_count():
                    newline = b1.get_newline(b0.get_newline())
            elif chunk.start_a == chunk.end_a:
                lines = self.splits.get_offsets(get_lines(chunk._replace(
                    start_a=chunk.start_b, end_a=chunk.end_b,
                    start_b=chunk.start_a, end_b=chunk.end_a,
                ) if dst == 1 else chunk)).get_range(dst)
                rest = b1.get_text(*(
                    b1.get_iter_at_offset(x) for x in lines), False)
                rest = rest[:start - lines[0]] + rest[end - lines[0]:]
                is_last = chunk.end_b >= b1.get_line_count()
                if not rest or not is_last and rest in ("\n", "\r\n"):
                    # That was the last part, so the line can go
                    self.replace_chunk(src, dst, chunk)
                    return

        after_exchange = self._keep_positions(
            src, dst, (src_start, src_end), (start, end))
        b1.begin_user_action()
        if insert_line is not None:
            it = b1.insert_at_line(
                insert_line, text + newline, b0.get_newline())
        else:
            b1.delete(b1.get_iter_at_offset(start), b1.get_iter_at_offset(end))
            it = b1.get_iter_at_offset(start)
            b1.insert(it, text)
        new_end = it.get_offset() - len(newline)
        if insert_line is not None:
            start = b1.get_iter_at_line(insert_line).get_offset()
        b1.place_cursor(b1.get_iter_at_offset(start))
        b1.end_user_action()
        after_exchange(start, new_end)
        self._stay_between_changes(src, src_end, dst, new_end)
        self._remember_positions()

    def delete_chunk(self, src, chunk):
        b0 = self.textbuffer[src]
        it = b0.get_iter_at_line_or_eof(chunk.start_a)
        if chunk.end_a >= b0.get_line_count():
            # If this is the end of the buffer, we need to remove the
            # previous newline, because the current line has none.
            it.backward_cursor_position()
        self._remember_positions()
        b0.delete(it, b0.get_iter_at_line_or_eof(chunk.end_a))
        mark0 = b0.create_mark(None, it, True)
        mark1 = b0.create_mark(None, it, True)
        # TODO: Need a more specific colour here; conflict is wrong
        self.textview[src].add_fading_highlight(
            mark0, mark1, 'conflict', 500000)

    @with_focused_pane
    def add_sync_point(self, pane, *args):
        cursor_it = self.textbuffer[pane].get_iter_at_mark(
            self.textbuffer[pane].get_insert())

        self.syncpoints.add(
            pane,
            self.textbuffer[pane].create_mark(None, cursor_it)
        )

        self.refresh_sync_points()

    @with_focused_pane
    def remove_sync_point(self, pane, *args):
        self.syncpoints.remove(pane, self.textbuffer[pane].get_insert())
        self.refresh_sync_points()

    def refresh_sync_points(self):
        for i, t in enumerate(self.textview[:self.num_panes]):
            t.syncpoints = self.syncpoints.points(i)

        def make_line_retriever(pane, marks):
            buf = self.textbuffer[pane]
            mark = marks[pane]

            def get_line_for_mark():
                return buf.get_iter_at_mark(mark).get_line()
            return get_line_for_mark

        valid_points = self.syncpoints.valid_points()

        if valid_points and self.num_panes == 2:
            self.linediffer.syncpoints = [
                ((make_line_retriever(1, p), make_line_retriever(0, p)), )
                for p in valid_points
            ]
        elif valid_points and self.num_panes == 3:
            self.linediffer.syncpoints = [
                ((make_line_retriever(1, p), make_line_retriever(0, p)),
                 (make_line_retriever(1, p), make_line_retriever(2, p)))
                for p in valid_points
            ]
        elif not valid_points:
            self.linediffer.syncpoints = []

        self.refresh_comparison()

    def clear_sync_points(self, *args):
        self.syncpoints.clear()
        self.linediffer.syncpoints = []
        for t in self.textview:
            t.syncpoints = []
        self.refresh_comparison()

    def action_swap(self, *args):
        buffers = self.textbuffer[:self.num_panes]
        gfiles = [buf.data.gfile for buf in buffers]

        have_unnamed_files = any(gfile is None for gfile in gfiles)
        have_modified_files = any(buf.get_modified() for buf in buffers)

        if have_unnamed_files or have_modified_files:
            misc.error_dialog(
                primary=_("Can't swap unsaved files"),
                secondary=_(
                    "Files must be saved to disk before swapping panes."
                )
            )
            return

        if self.meta.get("tablabel", None):
            misc.error_dialog(
                primary=_("Can't swap version control comparisons"),
                secondary=_(
                    "Swapping panes is not supported in version control mode."
                )
            )
            return

        self.set_labels([self.filelabel[1].props.label,
                        self.filelabel[0].props.label])
        self.set_files([gfiles[1], gfiles[0]])


FileDiff.set_css_name('meld-file-diff')


class SyncpointAction(Enum):
    # A dangling syncpoint can be moved to the line
    MOVE = "move"
    # A dangling syncpoint sits can be remove from this line
    DELETE = "delete"
    # A syncpoint can be added to this line to match existing ones
    # in other panes
    MATCH = "match"
    # A new, dangling syncpoint can be added to this line
    ADD = "add"
    # No syncpoint-related action can be taken on this line
    DISABLED = "disabled"


class Syncpoints:
    def __init__(self, num_panes: int, comparator):
        self._num_panes = num_panes
        self._points = [[] for _i in range(0, num_panes)]
        self._comparator = comparator

    def add(self, pane_idx: int, point):
        pane_state = self._pane_state(pane_idx)

        if pane_state == self.PaneState.DANGLING:
            self._points[pane_idx].pop()

        self._points[pane_idx].append(point)

        lengths = set(len(p) for p in self._points)

        if len(lengths) == 1:
            for (i, p) in enumerate(self._points):
                p.sort(key=lambda point: self._comparator(i, point))

    def remove(self, pane_idx: int, cursor_point):
        cursor_key = self._comparator(pane_idx, cursor_point)

        index = -1

        for (i, point) in enumerate(self._points[pane_idx]):
            if self._comparator(pane_idx, point) == cursor_key:
                index = i
                break

        assert index is not None

        pane_state = self._pane_state(pane_idx)

        assert pane_state != self.PaneState.SHORT

        if pane_state == self.PaneState.MATCHED:
            for pane in self._points:
                pane.pop(index)
        elif pane_state == self.PaneState.DANGLING:
            self._points[pane_idx].pop()

    def clear(self):
        self._points = [[] for _i in range(0, self._num_panes)]

    def points(self, pane_idx: int):
        return self._points[pane_idx].copy()

    def valid_points(self):
        num_matched = min(len(p) for p in self._points)

        if not num_matched:
            return []

        matched = [p[:num_matched] for p in self._points]

        return [
            tuple(matched_point[i] for matched_point in matched)
            for i in range(0, num_matched)
        ]

    def _pane_state(self, pane_idx: int):
        lengths = set(len(points) for points in self._points)

        if len(lengths) == 1:
            return self.PaneState.MATCHED

        if len(self._points[pane_idx]) == min(lengths):
            return self.PaneState.SHORT
        else:
            return self.PaneState.DANGLING

    def action(self, pane_idx: int, get_mark):
        state = self._pane_state(pane_idx)

        if state == self.PaneState.SHORT:
            return SyncpointAction.MATCH

        target = self._comparator(pane_idx, get_mark())

        points = self._points[pane_idx]

        if state == self.PaneState.MATCHED:
            is_syncpoint = any(
                self._comparator(pane_idx, point) == target
                for point in points
            )

            if is_syncpoint:
                return SyncpointAction.DELETE
            else:
                return SyncpointAction.ADD

        # state == DANGLING
        if target == self._comparator(pane_idx, points[-1]):
            return SyncpointAction.DELETE

        is_syncpoint = any(
            self._comparator(pane_idx, point) == target
            for point in points
        )

        if is_syncpoint:
            return SyncpointAction.DISABLED
        else:
            return SyncpointAction.MOVE

    class PaneState(Enum):
        # The state of a pane with all its syncpoints matched
        MATCHED = "matched"
        # The state of a pane waiting to be matched to existing syncpoints
        # in other panes
        SHORT = "short"
        # The state of a pane with a dangling syncpoint, not yet matched
        # across all panes
        DANGLING = "DANGLING"
