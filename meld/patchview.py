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

"""A tab that shows what a patch would do, and does it on request

The list has the files that a patch is about. Opening one of them compares
the patched version, which only exists in a temporary folder, to the real
file. From there, changes can be copied over one by one like in any other
file comparison.

What the patch does gets worked out by `meld.patch`, and `meld.safewrite`
is what changes files if the user decides to apply the patch.
"""

import atexit
import logging
import os
import re
import shlex
import shutil
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from gi.repository import Gdk, Gio, GLib, GObject, Gtk

from meld import tree
from meld.conf import _, ngettext
from meld.const import MAX_LISTED_FILES
from meld.externalhelpers import open_files_external
from meld.melddoc import MeldDoc
from meld.misc import error_dialog, is_within, modal_dialog
from meld.patch.applier import ToolMissing
from meld.patch.matcher import Fit
from meld.patch.parser import PatchError
from meld.patch.session import FileChange, PatchSession, Status
from meld.recent import RecentType
from meld.safewrite import FileEdit, Transaction, WriteError
from meld.settings import bind_settings

log = logging.getLogger(__name__)

COL_CHANGE, COL_RESULT = tree.COL_END, tree.COL_END + 1

_temp_dirs: List[str] = []


@atexit.register
def _remove_temp_dirs() -> None:
    for folder in _temp_dirs:
        # These are the folders that we made ourselves with mkdtemp(), and
        # rmtree() doesn't follow symbolic links
        shutil.rmtree(folder, ignore_errors=True)


class PatchTreeStore(tree.DiffTreeStore):

    def __init__(self):
        super().__init__(1, [str, str])


@Gtk.Template(resource_path='/org/gnome/meld/ui/patchview.ui')
class PatchView(Gtk.Box, tree.TreeviewCommon, MeldDoc):

    __gtype_name__ = "PatchView"

    __gsettings_bindings__ = (
        ('vc-left-is-local', 'left-is-local'),
    )

    close_signal = MeldDoc.close_signal
    create_diff_signal = MeldDoc.create_diff_signal
    file_changed_signal = MeldDoc.file_changed_signal
    label_changed = MeldDoc.label_changed
    move_diff = MeldDoc.move_diff
    tab_state_changed = MeldDoc.tab_state_changed

    left_is_local = GObject.Property(type=bool, default=False)

    change_column = Gtk.Template.Child()
    change_renderer = Gtk.Template.Child()
    command_label = Gtk.Template.Child()
    emblem_renderer = Gtk.Template.Child()
    folder_button = Gtk.Template.Child()
    folder_label = Gtk.Template.Child()
    message_expander = Gtk.Template.Child()
    message_text = Gtk.Template.Child()
    message_title = Gtk.Template.Child()
    msgarea_mgr = Gtk.Template.Child()
    name_column = Gtk.Template.Child()
    name_renderer = Gtk.Template.Child()
    patch_button = Gtk.Template.Child()
    patch_label = Gtk.Template.Child()
    result_column = Gtk.Template.Child()
    result_renderer = Gtk.Template.Child()
    strip_combo = Gtk.Template.Child()
    summary_label = Gtk.Template.Child()
    treeview = Gtk.Template.Child()

    replaced_entries = (
        # Remove Ctrl+Page Up/Down bindings. These are used to do horizontal
        # scrolling in GTK by default, but we preference easy tab switching.
        (Gdk.KEY_Page_Up, Gdk.ModifierType.CONTROL_MASK),
        (Gdk.KEY_KP_Page_Up, Gdk.ModifierType.CONTROL_MASK),
        (Gdk.KEY_Page_Down, Gdk.ModifierType.CONTROL_MASK),
        (Gdk.KEY_KP_Page_Down, Gdk.ModifierType.CONTROL_MASK),
    )

    def __init__(self):
        super().__init__()
        # See the comment in VcView about why this is necessary
        MeldDoc.__init__(self)
        bind_settings(self)

        for set_name in ("GtkScrolledWindow", "GtkTreeView"):
            binding_set = Gtk.binding_set_find(set_name)
            for key, modifiers in self.replaced_entries:
                Gtk.binding_entry_remove(binding_set, key, modifiers)

        self.view_action_group = Gio.SimpleActionGroup()
        actions = (
            ('compare', self.action_compare),
            ('copy-file-paths', self.action_copy_file_paths),
            ('find', self.action_find),
            ('next-change', self.action_next_change),
            ('open-external', self.action_open_external),
            ('patch-apply-all', self.action_apply_all),
            ('patch-apply-selected', self.action_apply_selected),
            ('previous-change', self.action_previous_change),
            ('refresh', self.action_refresh),
            ('undo', self.action_undo),
        )
        for name, callback in actions:
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', callback)
            self.view_action_group.add_action(action)
        action = Gio.SimpleAction.new_stateful(
            'patch-reverse', None, GLib.Variant.new_boolean(False))
        action.connect('change-state', self.action_reverse_change)
        self.view_action_group.add_action(action)

        builder = Gtk.Builder.new_from_resource(
            '/org/gnome/meld/ui/patchview-menus.ui')
        self.popup_menu = Gtk.Menu.new_from_model(
            builder.get_object('patchview-context-menu'))
        self.popup_menu.attach_to_widget(self)

        self.model = PatchTreeStore()
        self.treeview.set_model(self.model)
        self.treeview.set_search_equal_func(tree.treeview_search_cb, None)
        self.treeview.get_selection().connect(
            "changed", self.on_selection_changed)
        self.name_column.set_attributes(
            self.emblem_renderer, icon_name=tree.COL_ICON,
            icon_tint=tree.COL_TINT)
        self.name_column.set_attributes(
            self.name_renderer, markup=tree.COL_TEXT,
            foreground_rgba=tree.COL_FG, style=tree.COL_STYLE,
            weight=tree.COL_WEIGHT, strikethrough=tree.COL_STRIKE)
        self.change_column.set_attributes(self.change_renderer, text=COL_CHANGE)
        self.result_column.set_attributes(self.result_renderer, text=COL_RESULT)
        self.current_path = self.prev_path = self.next_path = None

        #: The patch file, or None if the patch came from somewhere else
        self.patch_file: Optional[Gio.File] = None
        self.data = b""
        #: What the user has asked for; the session knows what came of it
        self.target = ""
        self.is_default = False
        self.fallback_target = ""
        self.strip: Optional[int] = None
        self.reverse = False

        self.session: Optional[PatchSession] = None
        #: The changes in the list, by the full path of the file
        self.changes: Dict[str, FileChange] = {}
        #: Files that the user has saved since the patch was opened
        self.edited: Set[str] = set()
        self.transaction: Optional[Transaction] = None
        self._stamps: Dict[str, Any] = {}
        self._temp_dir = ""
        self._is_new = True
        self._open_all = False
        self._updating_strip = False
        self._update_actions()

    # Loading

    def set_patch(
        self, target: str, *, is_default: bool = False,
        fallback_target: str = "", patch_file: Optional[Gio.File] = None,
        data: bytes = b"", strip: Optional[int] = None, reverse: bool = False,
    ) -> None:
        """Show what a patch would do

        :param target: The folder or the file that the patch is for
        :param is_default: Whether the user hasn't chosen this folder
        :param fallback_target: Where to look if the files aren't in `target`
        :param patch_file: The patch file
        :param data: The patch itself, if it isn't in a file
        :param strip: As for `patch -p`; None to find out what's right
        :param reverse: Take the patch back out
        """
        self.patch_file = patch_file
        self.data = data
        self.target = os.path.abspath(target)
        self.is_default = is_default
        self.fallback_target = fallback_target
        self.strip = strip
        self.reverse = reverse
        self.edited = set()
        self._is_new = True
        self.view_action_group.lookup_action('patch-reverse').set_state(
            GLib.Variant.new_boolean(reverse))
        self.patch_label.props.gfile = patch_file
        self.patch_button.props.file = patch_file
        if not patch_file:
            self.patch_label.props.custom_label = _("Standard input")
        self.recompute_label()
        self.load()

    def load(self) -> None:
        """Work out what the patch does to the files as they are now"""
        self.scheduler.remove_all_tasks()
        self.scheduler.add_task(self._load_iter())

    def _load_iter(self) -> Iterator[str]:
        yield _("[{label}] Reading the patch").format(label=self.label_text)
        try:
            if self.patch_file:
                _ok, self.data, _tag = self.patch_file.load_contents(None)
            session = self._make_session(self.target)
            for name in session.run():
                yield _("[{label}] Checking {file}").format(
                    label=self.label_text, file=name)
            if self._is_new and self.fallback_target and all(
                    change.status is Status.MISSING
                    for change in session.changes):
                # The patch may well be next to the files that it's for
                other = self._make_session(self.fallback_target)
                other.run_all()
                if any(change.status is not Status.MISSING
                       for change in other.changes):
                    session, self.target = other, self.fallback_target
        except PatchError as err:
            self._show_failure(_("This patch can’t be used"), str(err))
            return
        except GLib.Error as err:
            self._show_failure(_("The patch can’t be read"), err.message)
            return
        except OSError as err:
            self._show_failure(
                _("A file can’t be read"), f"{err.filename}: {err.strerror}")
            return
        except ToolMissing as err:
            self._show_failure(
                _("The program “{name}” is missing").format(name=err),
                _("Meld needs it to work with patches. Please install the "
                  "package of the same name."))
            return
        self._show_session(session)

    def _make_session(self, target: str) -> PatchSession:
        return PatchSession(
            bytes(self.data), target, is_default=self.is_default,
            strip=self.strip, reverse=self.reverse)

    def _show_failure(self, primary: str, secondary: str) -> None:
        self.session = None
        self.changes = {}
        self.model.clear()
        self.message_expander.hide()
        self.summary_label.set_text("")
        self.command_label.set_text("")
        self.folder_label.props.gfile = Gio.File.new_for_path(self.target)
        self.msgarea_mgr.new_from_text_and_icon(
            GLib.markup_escape_text(primary),
            GLib.markup_escape_text(secondary),
            "dialog-error-symbolic").show_all()
        self._update_actions()

    def _show_session(self, session: PatchSession) -> None:
        is_new, self._is_new = self._is_new, False
        self.session = session
        # Half of a renamed file is not worth a line of its own
        self.changes = {
            change.full_path: change for change in session.changes
            if not (change.kind == "delete" and change.source)}
        self._stamps = {path: _get_stamp(path) for path in self.changes}

        self._update_header()
        self._update_list()
        self._update_messages(is_new)
        self._update_actions()

        worth_opening = [
            change for change in self.changes.values()
            if change.status in (Status.READY, Status.REVIEW)]
        if is_new and self._open_all:
            for change in worth_opening:
                self._open_comparison(change)
        elif is_new and len(self.changes) == 1 and worth_opening and (
                worth_opening[0].is_changed):
            # No need to choose
            self._open_comparison(worth_opening[0])

    def _update_header(self) -> None:
        assert self.session
        folder = self.session.folder
        if self.session.single_file:
            folder = os.path.join(folder, self.session.single_file)
        self.folder_label.props.gfile = Gio.File.new_for_path(folder)
        self.folder_button.props.file = Gio.File.new_for_path(
            self.session.folder)

        strip = self.session.location.strip
        depth = max(
            (name.count(b"/") for patch in self.session.patches.files
             for name in patch.names), default=0)
        self._updating_strip = True
        self.strip_combo.remove_all()
        self.strip_combo.append(
            "auto", _("Automatic") if self.strip is not None else
            _("Automatic (-p{number})").format(number=strip))
        for number in range(max(depth, strip) + 1):
            self.strip_combo.append(str(number), f"-p{number}")
        self.strip_combo.set_active_id(
            "auto" if self.strip is None else str(self.strip))
        self.strip_combo.set_sensitive(not self.session.single_file)
        self._updating_strip = False

        command = ["patch"]
        if self.reverse:
            command.append("-R")
        if self.session.single_file:
            command.append(shlex.quote(folder))
        else:
            command += [f"-p{strip}", "-d", shlex.quote(folder)]
        if self.patch_file:
            command += ["<", shlex.quote(self.patch_file.get_path() or "")]
        self.command_label.set_text(" ".join(command))

        message = self.session.message
        self.message_expander.set_visible(bool(message))
        if message:
            self.message_title.set_text(_get_title(message))
            self.message_text.set_text(message)

    def _update_list(self) -> None:
        selected = {change.full_path for change in self._get_selected()}
        self.model.clear()
        selection = self.treeview.get_selection()
        for change in self.changes.values():
            state, kind, result = self._describe(change)
            it = self.model.add_entries(None, [change.full_path])
            self.model.set_path_state(
                it, 0, state,
                display_text=GLib.markup_escape_text(change.path))
            self.model.set_value(it, COL_CHANGE, kind)
            self.model.set_value(it, COL_RESULT, result)
            if change.full_path in selected:
                selection.select_iter(it)
        if len(self.model) and not selected:
            self.treeview.set_cursor(Gtk.TreePath.new_first())
        self.on_treeview_cursor_changed()

        counts = [
            (sum(1 for c in self.changes.values() if test(c)), text)
            for test, text in (
                (self._is_applicable, _("{n} can be applied")),
                (self._needs_decision, _("{n} to look at")),
                (lambda c: c.status is Status.APPLIED, _("{n} already done")),
                (lambda c: c.full_path in self.edited and
                    c.status is not Status.APPLIED, _("{n} edited by you")),
                (lambda c: c.status in (Status.MISSING, Status.UNSUPPORTED),
                    _("{n} not possible")))]
        total = len(self.changes)
        self.summary_label.set_text("{}: {}".format(
            ngettext("{n} file", "{n} files", total).format(n=total),
            ", ".join(text.format(n=n) for n, text in counts if n)))

    def _describe(self, change: FileChange) -> Tuple[int, str, str]:
        """Say how to show a change: state, kind of change, and result"""
        source = change.source or ""
        kinds = {
            "add": (tree.STATE_NEW, _("New file")),
            "delete": (tree.STATE_REMOVED, _("Deleted")),
            "rename": (
                tree.STATE_MODIFIED,
                _("Renamed from {name}").format(name=source)),
            "copy": (
                tree.STATE_NEW, _("Copied from {name}").format(name=source)),
            "mode": (tree.STATE_MODIFIED, _("Permissions")),
        }
        state, kind = kinds.get(
            change.kind, (tree.STATE_MODIFIED, _("Modified")))
        if change.status is Status.MISSING:
            return tree.STATE_MISSING, kind, _capitalize(change.reason)
        if change.status is Status.UNSUPPORTED:
            return tree.STATE_ERROR, kind, _capitalize(change.reason)
        if change.status is Status.APPLIED:
            return tree.STATE_NORMAL, kind, _("Already done")

        total = len(change.hunks)
        done = change.count(Fit.APPLIED)
        if change.full_path in self.edited:
            text = _("You have edited this file")
            counts = [hunk.count_changes() for hunk in change.hunks]
            if counts:
                text += ngettext(
                    "; it has {done} of {n} change",
                    "; it has {done} of {n} changes",
                    sum(n for _done, n in counts),
                ).format(
                    done=sum(done for done, _n in counts),
                    n=sum(n for _done, n in counts))
            return tree.STATE_NOCHANGE, kind, text
        if change.status is Status.REVIEW:
            doubtful = change.count(Fit.REVIEW, Fit.LOST)
            text = _capitalize(change.reason)
            if total > 1 and doubtful:
                text = ngettext(
                    "{n} of {total} hunks needs a look: {reason}",
                    "{n} of {total} hunks need a look: {reason}", doubtful,
                ).format(n=doubtful, total=total, reason=change.reason)
            return tree.STATE_CONFLICT, kind, text

        fuzzy = change.count(Fit.FUZZY)
        parts = []
        if total:
            parts.append(ngettext(
                "{n} hunk fits", "{n} hunks fit", total - done,
            ).format(n=total - done))
            if fuzzy:
                parts.append(ngettext(
                    "{n} of them although the text around it has changed",
                    "{n} of them although the text around them has changed",
                    fuzzy).format(n=fuzzy))
            if done:
                parts.append(ngettext(
                    "{n} is already there", "{n} are already there", done,
                ).format(n=done))
        else:
            parts.append(_("Fits"))
        if change.executable is not None:
            parts.append(
                _("becomes executable") if change.executable else
                _("won’t be executable any more"))
        if change.outside:
            parts.append(_("really {path}").format(
                path=_shorten(change.outside)))
        return state, kind, ", ".join(parts)

    def _update_messages(self, is_new: bool) -> None:
        """Tell the user if there's something unusual"""
        assert self.session
        if self.transaction and self.transaction.is_done:
            # Then there's a message that offers undo, and that has priority
            return
        self.msgarea_mgr.clear()
        changes = self.changes.values()
        statuses = {change.status for change in changes}
        if statuses == {Status.MISSING}:
            self.msgarea_mgr.add_dismissable_msg(
                "dialog-warning-symbolic",
                _("The files of this patch aren’t here"),
                GLib.markup_escape_text(_(
                    "Choose the folder that the patch is for, or change how "
                    "many folders get stripped off the names.")))
        elif statuses == {Status.APPLIED} and is_new:
            self.msgarea_mgr.add_action_msg(
                "dialog-information-symbolic",
                _("There’s nothing left to do"),
                GLib.markup_escape_text(
                    _("The changes of this patch aren’t in your files.")
                    if self.reverse else
                    _("Your files already have the changes of this patch.")),
                _("Show _Reverse"), self._toggle_reverse)
        elif os.path.isdir(self.target) and not any(
                is_within(path, self.target) for path in self.changes):
            self.msgarea_mgr.add_dismissable_msg(
                "dialog-information-symbolic",
                _("This patch is for files in another folder"),
                GLib.markup_escape_text(_(
                    "It isn’t about anything in {folder}. See the list for "
                    "what it changes."
                ).format(folder=_shorten(self.target))))
        elif self.session.notes:
            self.msgarea_mgr.add_dismissable_msg(
                "dialog-information-symbolic", _("About this patch"),
                GLib.markup_escape_text("\n".join(self.session.notes)))

    # What can be done with a file

    def _is_applicable(self, change: FileChange) -> bool:
        return (
            change.status is Status.READY and
            change.full_path not in self.edited)

    def _needs_decision(self, change: FileChange) -> bool:
        return (
            change.status is Status.REVIEW and
            change.full_path not in self.edited)

    def _get_selected(self) -> List[FileChange]:
        model, rows = self.treeview.get_selection().get_selected_rows()
        paths = [model.value_path(model.get_iter(row), 0) for row in rows]
        return [self.changes[path] for path in paths if path in self.changes]

    def _update_actions(self) -> None:
        selected = self._get_selected()
        self.set_action_enabled('patch-apply-all', any(
            self._is_applicable(change) for change in self.changes.values()))
        self.set_action_enabled('patch-apply-selected', any(
            change.status is Status.READY for change in selected))
        self.set_action_enabled('compare', any(
            change.status in (Status.READY, Status.REVIEW, Status.APPLIED)
            for change in selected))
        existing = any(change.before is not None for change in selected)
        self.set_action_enabled('open-external', existing)
        self.set_action_enabled('copy-file-paths', bool(selected))
        self.set_action_enabled('undo', bool(
            self.transaction and self.transaction.is_done))

    # Comparing

    def _write_preview(
        self, folder: str, change: FileChange, content: Optional[bytes],
    ) -> str:
        """Write some version of a file into the temporary folder"""
        if not self._temp_dir:
            self._temp_dir = tempfile.mkdtemp(prefix="meld-patch-")
            _temp_dirs.append(self._temp_dir)
        # Comparisons that are still open need their files to stay as they
        # are, so there's a new folder each time
        parent = tempfile.mkdtemp(dir=self._temp_dir)
        path = os.path.join(parent, folder, os.path.basename(change.path))
        os.mkdir(os.path.dirname(path))
        with open(path, "wb") as f:
            f.write(content or b"")
        os.chmod(path, 0o444)
        return path

    def _open_comparison(self, change: FileChange) -> None:
        """Compare the patched version of a file to the file itself"""
        name = os.path.basename(change.path)
        patched_label = (
            _("{name} — without the patch") if self.reverse else
            _("{name} — with the patch")).format(name=name)
        expected_label = _("{name} — expected by the patch").format(name=name)
        existing = change.full_path
        if change.before is None and change.source and self.session:
            # A renamed file still has its old name
            existing = os.path.join(self.session.folder, change.source)
        working = (
            Gio.File.new_for_path(existing) if os.path.isfile(existing)
            else None)

        kwargs: Dict[str, Any] = {}
        meta: Dict[str, Any] = {
            'parent': self,
            'prompt_resolve': False,
        }
        # The file itself always comes last, and gets the focus. So the keys to
        # copy changes over are the same, whether there are two or three panes.
        files = [working]
        labels = [change.path if working is None or existing == change.full_path
                  else change.source or ""]
        meta['tablabel'] = _("{name} (working)")
        if change.patched is not None or change.status is not Status.REVIEW:
            patched = self._write_preview("patched", change, change.patched)
            files.insert(0, Gio.File.new_for_path(patched))
            labels.insert(0, patched_label)
            meta['tablabel'] = _("{name} (patched, working)")
        if change.status is Status.REVIEW and change.expected is not None:
            expected = self._write_preview("expected", change, change.expected)
            files.insert(0, Gio.File.new_for_path(expected))
            labels.insert(0, expected_label)
            meta['tablabel'] = (
                _("{name} (expected, patched, working)") if len(files) == 3
                else _("{name} (expected, working)"))
        messages = (
            self._explain_review(change, len(files))
            if change.status is Status.REVIEW else [])
        if working is None:
            kwargs['merge_output'] = Gio.File.new_for_path(change.full_path)
            meta['make_folders'] = True
        elif self.props.left_is_local:
            for things in (files, labels, messages):
                things.reverse()
        meta['labels'] = labels
        meta['messages'] = messages
        meta['focus_pane'] = files.index(working)
        meta['tablabel'] = meta['tablabel'].format(name=name)
        kwargs['meta'] = meta
        self.create_diff_signal.emit(files, kwargs)

    def _explain_review(
        self, change: FileChange, num_panes: int,
    ) -> List[Tuple[str, str]]:
        """Write a message for each pane about what it shows"""
        doubtful = [h for h in change.hunks if not h.fit.is_certain]
        details = []
        for hunk in doubtful[:4]:
            details.append(_("Line {line}: {reason}").format(
                line=hunk.line, reason=hunk.reason))
        if len(doubtful) > 4:
            details.append("…")
        yours = (
            _("Your file"), "\n".join(details) or _capitalize(change.reason))
        patched = (
            _("With the patch"), _("Everything is at its most likely place"))
        expected = (
            _("Before the patch"), _("What the patch expects to find"))
        if num_panes == 3:
            return [expected, patched, yours]
        return [expected if change.patched is None else patched, yours]

    # Applying

    def _find_unsaved(self) -> Set[str]:
        """Find files with unsaved changes in any tab of any window"""
        unsaved = set()
        app = Gio.Application.get_default()
        for window in app.get_windows() if app else ():
            notebook = getattr(window, 'notebook', None)
            for page in notebook.get_children() if notebook else ():
                for buf in getattr(page, 'textbuffer', ()):
                    gfile = buf.data.gfiletarget
                    if buf.get_modified() and gfile and gfile.get_path():
                        unsaved.add(os.path.realpath(gfile.get_path()))
        return unsaved

    def _get_edits(self, change: FileChange) -> List[FileEdit]:
        """Translate a change to what has to happen to files"""
        assert self.session
        edits = [FileEdit(
            change.full_path, change.before, change.patched,
            change.executable)]
        if change.kind == "rename" and change.source:
            edits += [
                FileEdit(c.full_path, c.before, c.after)
                for c in self.session.changes
                if c.kind == "delete" and c.source == change.path and
                c.before is not None and c.after is None]
        return edits

    def _apply(self, changes: List[FileChange], skipped: List[str]) -> None:
        """Ask the user for confirmation, and then change files"""
        assert self.session
        escape = GLib.markup_escape_text
        if not changes:
            error_dialog(
                _("There’s nothing to apply right now"),
                escape("\n".join(skipped[:MAX_LISTED_FILES])))
            return

        def make_list(names: List[str]) -> str:
            shown = [f"  • {escape(name)}" for name in names[:MAX_LISTED_FILES]]
            if len(names) > MAX_LISTED_FILES:
                shown.append("  • …")
            return "\n".join(shown)

        paragraphs = [make_list([change.path for change in changes])]
        outside = [
            f"{c.path} → {_shorten(c.outside)}" for c in changes if c.outside]
        if outside:
            paragraphs.append("<b>{}</b>\n{}".format(
                escape(_("Symbolic links lead to files elsewhere:")),
                make_list(outside)))
        if skipped:
            paragraphs.append("{}\n{}".format(
                escape(_("These files will be left alone:")),
                make_list(skipped)))
        edits = [edit for c in changes for edit in self._get_edits(c)]
        has_previous = any(edit.before is not None for edit in edits)
        paragraphs.append(escape(
            _("The previous versions will be in the trash, and you can undo "
              "this.") if has_previous else _("You can undo this.")))
        response = modal_dialog(
            primary=ngettext(
                "Apply the patch to {n} file?",
                "Apply the patch to {n} files?", len(changes),
            ).format(n=len(changes)) if not self.reverse else ngettext(
                "Take the patch back out of {n} file?",
                "Take the patch back out of {n} files?", len(changes),
            ).format(n=len(changes)),
            secondary="\n\n".join(paragraphs),
            buttons=(
                (_("_Cancel"), Gtk.ResponseType.CANCEL, None),
                (_("_Apply"), Gtk.ResponseType.OK,
                 Gtk.STYLE_CLASS_SUGGESTED_ACTION),
            ),
            parent=self, messagetype=Gtk.MessageType.QUESTION)
        if response != Gtk.ResponseType.OK:
            return

        transaction = Transaction(edits)
        try:
            transaction.run()
        except WriteError as err:
            self._show_write_error(err)
            self.load()
            return
        self.transaction = transaction
        for change in changes:
            self.edited.discard(change.full_path)
        self.msgarea_mgr.add_action_msg(
            "emblem-ok-symbolic",
            ngettext(
                "{n} file has been changed", "{n} files have been changed",
                len(changes)).format(n=len(changes)),
            escape(
                _("The previous versions are in the trash.") if has_previous
                else _("These files are new.")),
            _("_Undo"), self.action_undo)
        self._after_writing(edits)

    def _show_write_error(self, err: WriteError) -> None:
        text = "\n".join(
            f"{_shorten(path)}: {reason}"
            for path, reason in list(err.problems.items())[:MAX_LISTED_FILES])
        if err.not_restored:
            text += "\n\n{}\n{}".format(
                _("These files did change. Their previous versions are in "
                  "the trash:"),
                "\n".join(_shorten(path) for path in err.not_restored))
        error_dialog(
            _("Some files have changed") if err.not_restored else
            _("Nothing has been changed"),
            GLib.markup_escape_text(text))

    def _after_writing(self, edits: List[FileEdit]) -> None:
        for edit in edits:
            self.file_changed_signal.emit(edit.path)
        self._update_actions()
        self.load()

    def action_apply_all(self, *args) -> None:
        unsaved = self._find_unsaved()
        changes, skipped = [], []
        for change in self.changes.values():
            if change.status is Status.APPLIED:
                continue
            if change.full_path in self.edited:
                skipped.append(_("{name} (you have edited it)").format(
                    name=change.path))
            elif os.path.realpath(change.full_path) in unsaved:
                skipped.append(_("{name} (has unsaved changes)").format(
                    name=change.path))
            elif change.status is Status.READY:
                changes.append(change)
            else:
                skipped.append(f"{change.path} ({change.reason})")
        if changes or skipped:
            self._apply(changes, skipped)

    def action_apply_selected(self, *args) -> None:
        unsaved = self._find_unsaved()
        changes, skipped = [], []
        for change in self._get_selected():
            if change.status is Status.APPLIED:
                continue
            if os.path.realpath(change.full_path) in unsaved:
                skipped.append(_("{name} (has unsaved changes)").format(
                    name=change.path))
            elif change.status is Status.READY:
                changes.append(change)
            else:
                skipped.append(f"{change.path} ({change.reason})")
        if changes or skipped:
            self._apply(changes, skipped)

    def action_undo(self, *args) -> None:
        if not self.transaction or not self.transaction.is_done:
            return
        edits = list(self.transaction.edits)
        problems = self.transaction.undo()
        self.transaction = None
        self.msgarea_mgr.clear()
        if problems:
            error_dialog(
                _("Not everything has been undone"),
                GLib.markup_escape_text("{}\n\n{}".format(
                    "\n".join(f"{_shorten(path)}: {reason}"
                              for path, reason in problems.items()),
                    _("The versions from before the patch are in the "
                      "trash."))))
        self._after_writing(edits)

    # Other actions and events

    def action_compare(self, *args) -> None:
        for change in self._get_selected():
            self._activate(change)

    def _activate(self, change: FileChange) -> None:
        if change.is_changed or (
                change.status is Status.REVIEW and change.expected is not None):
            self._open_comparison(change)
        elif change.status is Status.APPLIED and change.before is not None:
            self._open_comparison(change)
        else:
            self.error_bell()

    def action_copy_file_paths(self, *args) -> None:
        paths = [change.full_path for change in self._get_selected()]
        clipboard = Gtk.Clipboard.get_default(Gdk.Display.get_default())
        clipboard.set_text("\n".join(paths), -1)
        clipboard.store()

    def action_open_external(self, *args) -> None:
        open_files_external([
            Gio.File.new_for_path(change.full_path)
            for change in self._get_selected() if change.before is not None])

    def action_find(self, *args) -> None:
        self.treeview.emit("start-interactive-search")

    def action_refresh(self, *args) -> None:
        self.load()

    def action_reverse_change(
            self, action: Gio.SimpleAction, state: GLib.Variant) -> None:
        action.set_state(state)
        if state.get_boolean() != self.reverse:
            self.reverse = state.get_boolean()
            self.edited = set()
            self.load()

    def _toggle_reverse(self) -> None:
        self.view_action_group.lookup_action('patch-reverse').change_state(
            GLib.Variant.new_boolean(not self.reverse))

    @Gtk.Template.Callback()
    def on_patch_selected(
            self, button: Gtk.Button, pane: int, file: Gio.File) -> None:
        self.patch_label.props.custom_label = None
        self.set_patch(
            self.target, is_default=self.is_default, patch_file=file)

    @Gtk.Template.Callback()
    def on_folder_selected(
            self, button: Gtk.Button, pane: int, file: Gio.File) -> None:
        self.set_patch(
            file.get_path() or self.target, patch_file=self.patch_file,
            data=self.data, strip=self.strip, reverse=self.reverse)

    @Gtk.Template.Callback()
    def on_strip_changed(self, combo: Gtk.ComboBoxText) -> None:
        if self._updating_strip or not self.session:
            return
        choice = combo.get_active_id()
        self.strip = None if choice in (None, "auto") else int(choice)
        if self.strip is not None:
            # This is about the folder that is on display, which isn't
            # necessarily the one that the user started with
            self.target = self.session.folder
        self.load()

    @Gtk.Template.Callback()
    def on_row_activated(
        self, treeview: Gtk.TreeView, path: Gtk.TreePath,
        column: Gtk.TreeViewColumn,
    ) -> None:
        file = self.model.value_path(self.model.get_iter(path), 0)
        if file in self.changes:
            self._activate(self.changes[file])

    def on_selection_changed(self, selection: Gtk.TreeSelection) -> None:
        self._update_actions()

    @Gtk.Template.Callback()
    def on_treeview_popup_menu(self, treeview):
        return tree.TreeviewCommon.on_treeview_popup_menu(self, treeview)

    @Gtk.Template.Callback()
    def on_treeview_button_press_event(self, treeview, event):
        return tree.TreeviewCommon.on_treeview_button_press_event(
            self, treeview, event)

    @Gtk.Template.Callback()
    def on_treeview_cursor_changed(self, *args) -> None:
        path, _column = self.treeview.get_cursor()
        self.current_path = path
        if path:
            self.prev_path, self.next_path = (
                self.model._find_next_prev_diff(path))
        else:
            self.prev_path = self.next_path = None
        self.set_action_enabled('previous-change', self.prev_path is not None)
        self.set_action_enabled('next-change', self.next_path is not None)

    def next_diff(self, direction: Gdk.ScrollDirection) -> None:
        up = direction == Gdk.ScrollDirection.UP
        path = self.prev_path if up else self.next_path
        if path:
            self.treeview.set_cursor(path)
        else:
            self.error_bell()

    def action_previous_change(self, *args) -> None:
        self.next_diff(Gdk.ScrollDirection.UP)

    def action_next_change(self, *args) -> None:
        self.next_diff(Gdk.ScrollDirection.DOWN)

    def auto_compare(self) -> None:
        """Open a comparison for each file once the patch has been read"""
        self._open_all = True

    def on_file_changed(self, filename: str) -> None:
        """Another tab has saved a file"""
        real = os.path.realpath(filename)
        for path in self.changes:
            if os.path.realpath(path) == real:
                self.edited.add(path)
                self.load()

    def on_container_switch_in_event(self, window) -> None:
        super().on_container_switch_in_event(window)
        self.treeview.grab_focus()
        if self.session and any(
                _get_stamp(path) != stamp
                for path, stamp in self._stamps.items()):
            # Some other program has changed a file in the meantime
            self.load()

    def on_delete_event(self) -> Gtk.ResponseType:
        self.scheduler.remove_all_tasks()
        self.close_signal.emit(0)
        return Gtk.ResponseType.OK

    def get_comparison(self):
        # Stock Meld shares the list of recent comparisons and wouldn't know
        # what to do with a patch, so leave it out
        return RecentType.File, []

    def recompute_label(self) -> None:
        name = (
            self.patch_file.get_basename() if self.patch_file
            else _("Standard input"))
        self.label_text = _("Patch: {name}").format(name=name)
        self.tooltip_text = "\n".join((
            _("Patch:"),
            self.patch_file.get_parse_name() if self.patch_file else name,
            self.target))
        self.label_changed.emit(self.label_text, self.tooltip_text)

    def set_labels(self, labels) -> None:
        if labels:
            self.patch_label.props.custom_label = labels[0]


PatchView.set_css_name('meld-patch-view')


def _get_stamp(path: str) -> Any:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def _get_title(message: str) -> str:
    """Pick the line of a commit message that says what it's about"""
    lines = message.split("\n")
    for line in lines:
        if line.lower().startswith("subject:"):
            return re.sub(r"^\[PATCH[^]]*\]\s*", "", line[8:].strip())
    for line in lines:
        # As shown by git, with the message itself indented
        if line.startswith("    ") and line.strip():
            return line.strip()
    return lines[0]


def _shorten(path: Optional[str]) -> str:
    """Write a path the way people do"""
    path = path or ""
    home = os.path.expanduser("~")
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:]
