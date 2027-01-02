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

"""The versions of a file that Git has: in the last commit, and staged

A comparison shows two of them, or one of them and the file itself. The bar
above the panes says which ones, and it's possible to switch.

Staging a change means to copy it to the staged version, and to save that. So
everything that works in a comparison is also good for choosing what goes into
the next commit: copying a part of a change, or editing the text.
"""

import enum
import logging
import os
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Tuple,
)

from gi.repository import Gio, GLib, Gtk

from meld.conf import _
from meld.meldbuffer import MeldBufferState
from meld.misc import error_dialog, modal_dialog
from meld.patch.preview import write_preview
from meld.patchdialog import PatchInfo
from meld.textformat import TextFormat
from meld.ui.pictograms import Origin, OriginIcon
from meld.ui.vcdialogs import CommitDialog
from meld.vc.staging import (
    StagedFile,
    StagingError,
    commit,
    find_staged_files,
)

if TYPE_CHECKING:
    from meld.filediff import FileDiff


log = logging.getLogger(__name__)


class View(enum.Enum):
    """Two versions of a file, with the older one first"""

    All = (Origin.Commit, Origin.File)
    Unstaged = (Origin.Staged, Origin.File)
    Staged = (Origin.Commit, Origin.Staged)

    @property
    def label(self) -> str:
        return {
            View.All: _("All Changes"),
            View.Unstaged: _("Not Staged"),
            View.Staged: _("Staged"),
        }[self]

    @property
    def description(self) -> str:
        return {
            View.All: _("Everything that’s new since the last commit"),
            View.Unstaged: _(
                "What the next commit doesn’t have yet. Copy changes to the "
                "staged version, and save it."),
            View.Staged: _(
                "What the next commit is going to have. To take something "
                "back, copy it from the last commit to the staged version, "
                "and save it."),
        }[self]


class GitVersions:
    """Loads versions of a file, and lets the user switch between them"""

    def __init__(
        self, root: str, path: str, view: View, *, left_is_local: bool,
    ) -> None:
        """
        :param root: The top folder of the repository
        :param path: The file
        :param left_is_local: Whether the newer version is on the left
        :raises StagingError: if this isn't possible for the file
        """
        self.staged = StagedFile(root, path)
        problem = self.staged.find_problem()
        if problem:
            raise StagingError(problem)
        self.view = view
        self._left_is_local = left_is_local
        self._name = os.path.basename(path)
        #: Which versions don't exist, and only look like an empty file
        self._missing: List[Origin] = []
        self._doc: Optional["FileDiff"] = None
        self._bar: Optional[Gtk.Box] = None
        self._buttons: Dict[View, Gtk.RadioButton] = {}
        #: Whether there's something newer, and the user knows
        self._is_outdated = False

    # Loading

    def _get_origins(self, view: View) -> List[Origin]:
        """Get what each pane shows"""
        return list(view.value[::-1] if self._left_is_local else view.value)

    def load_files(self) -> List[Gio.File]:
        """Get the files for both panes"""
        return [self._load(origin) for origin in self._get_origins(self.view)]

    def _load(self, origin: Origin) -> Gio.File:
        if origin is Origin.File:
            return Gio.File.new_for_path(self.staged.path)
        content = (
            self.staged.load() if origin is Origin.Staged
            else self.staged.load_commit())
        is_missing = (
            self.staged.entry is None if origin is Origin.Staged
            else content is None)
        self._missing = [o for o in self._missing if o is not origin] + (
            [origin] if is_missing else [])
        path = write_preview(origin.value, self._name, content or b"")
        if origin is Origin.Staged:
            os.chmod(path, 0o600)
        return Gio.File.new_for_path(path)

    def get_meta(self) -> Dict[str, Any]:
        """Describe the comparison"""
        origins = self._get_origins(self.view)
        names = {
            Origin.Commit: _("repository"), Origin.Staged: _("staged"),
            Origin.File: _("working copy")}
        labels = {
            Origin.Commit: _("{name} — last commit"),
            Origin.Staged: _("{name} — staged")}
        tab_labels = {
            View.All: _("{name} (all changes)"),
            View.Unstaged: _("{name} (not staged)"),
            View.Staged: _("{name} (staged)")}
        is_all = self.view is View.All
        return {
            "versions": self,
            "origins": origins,
            "labels": [
                labels[origin].format(name=self._name) if origin in labels
                else None for origin in origins],
            "tablabel": tab_labels[self.view].format(name=self._name),
            "patch": PatchInfo(
                name=self.staged.name,
                titles=[names[origin] for origin in origins],
                old=origins.index(self.view.value[0]),
                absent=[
                    pane for pane, origin in enumerate(origins)
                    if origin in self._missing],
                captions=(
                    [_("Makes your changes"), _("Undoes your changes")]
                    if is_all else [])),
        }

    # In a comparison

    @property
    def doc(self) -> Optional["FileDiff"]:
        """The tab that shows this, if it still does"""
        return self._doc

    def attach(self, doc: "FileDiff", bar: Gtk.Box) -> None:
        """Take over a comparison that shows our files"""
        if doc is not self._doc:
            self._doc, self._bar = doc, bar
            self._fill_bar()
        for buf, origin in zip(
                doc.textbuffer, self._get_origins(self.view)):
            buf.data.staged_file = (
                self.staged if origin is Origin.Staged else None)
        self._mark_view()

    def detach(self) -> None:
        """Now the comparison shows something else"""
        if self._bar:
            self._bar.hide()
        self._doc = self._bar = None

    def _fill_bar(self) -> None:
        assert self._bar
        for child in self._bar.get_children():
            self._bar.remove(child)
        self._buttons.clear()
        group = None
        buttons = Gtk.Box(visible=True)
        buttons.get_style_context().add_class("linked")
        for view in View:
            button = Gtk.RadioButton(
                visible=True, draw_indicator=False, group=group,
                tooltip_text=view.description, can_focus=False)
            group = group or button
            line = Gtk.Box(spacing=6, margin_start=6, margin_end=6)
            first, second = self._get_origins(view)
            line.add(OriginIcon(first))
            line.add(Gtk.Label(label="←" if self._left_is_local else "→"))
            line.add(OriginIcon(second))
            line.add(Gtk.Label(label=view.label, margin_start=2))
            line.show_all()
            button.add(line)
            self._buttons[view] = button
            buttons.add(button)
        self._mark_view()
        for view, button in self._buttons.items():
            button.connect("toggled", self._on_chosen, view)
        self._bar.add(buttons)
        button = Gtk.Button(
            visible=True, label=_("Commit…"), can_focus=False,
            tooltip_text=_("Commit what’s staged, and nothing else"))
        button.connect("clicked", lambda _button: self.start_commit())
        self._bar.add(button)
        self._bar.show()

    def _mark_view(self) -> None:
        """Have the right button pressed, which may not be the last one"""
        self._buttons[self.view].set_active(True)

    def _on_chosen(self, button: Gtk.RadioButton, view: View) -> None:
        if button.get_active() and view is not self.view:
            self.show(view)

    def find_unsaved(self, view: View) -> List[int]:
        """Get panes with unsaved text that another view doesn't have"""
        return self._select_unsaved(self._find_replaced(view))

    def _select_unsaved(self, panes: List[int]) -> List[int]:
        assert self._doc
        return [
            pane for pane in panes
            if self._doc.textbuffer[pane].get_modified()]

    def _find_replaced(self, view: View) -> List[int]:
        now, wanted = self._get_origins(self.view), self._get_origins(view)
        return [pane for pane in range(2) if now[pane] is not wanted[pane]]

    def show(self, view: View) -> None:
        """Switch to two other versions, in all tabs of this repository"""
        assert self._doc
        show_everywhere(self.staged.root, view, self._doc)
        # If it didn't work, or not yet
        self._mark_view()

    def switch(self, view: View) -> None:
        """Switch to two other versions, just here

        :raises StagingError: if they can't be loaded. Then nothing changes.
        """
        if self._doc and view is not self.view:
            self._load_panes(view, self._find_replaced(view))

    def _load_panes(self, view: View, panes: List[int]) -> None:
        doc = self._doc
        assert doc
        origins = self._get_origins(view)
        files = {pane: self._load(origins[pane]) for pane in panes}
        self.view, self._is_outdated = view, False
        meta = self.get_meta()
        doc.replace_versions(
            {pane: (gfile, None) for pane, gfile in files.items()},
            keep_view=True)
        doc.set_meta({**doc.meta, **meta})

    def reload(self) -> None:
        """Show what Git has now, for example after a commit"""
        if not self._doc:
            return
        try:
            self._load_panes(self.view, self._get_panes())
        except StagingError as err:
            show_error(err)

    def _get_panes(self) -> List[int]:
        """Get the panes with something from Git"""
        return [
            pane for pane, origin in enumerate(self._get_origins(self.view))
            if origin is not Origin.File]

    def check(self) -> None:
        """Notice if someone else has staged or committed something"""
        doc = self._doc
        if not doc or doc.is_loading:
            return
        try:
            is_current = self.staged.is_current(
                with_commit=Origin.Commit in self.view.value,
                with_index=Origin.Staged in self.view.value)
        except StagingError:
            return
        if is_current:
            self._clear_message()
            return
        unsaved = self._select_unsaved(self._get_panes())
        if not unsaved:
            self.reload()
            return
        if self._is_outdated:
            return
        # The user decides what's more important
        self._is_outdated = True
        buf = doc.textbuffer[unsaved[0]]
        doc.msgarea_mgr[unsaved[0]].add_action_msg(
            "dialog-warning-symbolic",
            _("The staging area or the last commit has changed"),
            _("Do you want to see the new version instead of yours?"),
            _("_Reload"),
            lambda: doc.check_unsaved_changes([buf]) and self.reload())

    def _clear_message(self) -> None:
        """What we show is up to date, so nobody has to decide any more"""
        if self._doc and self._is_outdated:
            self._is_outdated = False
            for area in self._doc.msgarea_mgr:
                area.clear()

    # Staging

    def get_content(self, pane: int) -> Tuple[str, bytes, bool]:
        """Find out how to stage the text of a pane

        :returns: The charset, the content to stage, and whether that's in
            the format of the file, rather than in the one of the repository
        """
        assert self._doc
        doc = self._doc
        buf, other = doc.textbuffer[pane], doc.textbuffer[1 - pane]
        is_file = self.view is View.Unstaged
        is_loaded = other.data.state == MeldBufferState.LOAD_FINISHED
        other_format = is_loaded and other.data.format or TextFormat()
        if self.staged.is_empty:
            # There was nothing that could tell
            buf.data.format = TextFormat(
                b"", other_format.charset, other_format.usual_newline)
        format = doc.get_new_format(pane)
        text = buf.get_text(*buf.get_bounds(), False)
        if (is_loaded and other.data.format and not other.get_modified()
                and other_format.has_text(text)):
            # This is for what one can't see, such as a missing line break at
            # the end. If all changes are staged, there has to be no
            # difference left.
            return other_format.charset, other_format.content, is_file
        return format.charset, format.content, (
            is_file and self.staged.is_empty)

    def on_staged(self) -> None:
        """Something has been saved into the staging area"""
        assert self._doc
        self._missing = [o for o in self._missing if o is not Origin.Staged]
        if self.staged.entry is None:
            self._missing.append(Origin.Staged)
        self._doc.meta["patch"] = self.get_meta()["patch"]
        self._clear_message()

    def find_unstaged_text(self) -> List[int]:
        """Get the pane of the staged version if it has unsaved changes"""
        assert self._doc
        return [
            pane for pane, buf in enumerate(self._doc.textbuffer[:2])
            if buf.data.staged_file and buf.get_modified()]

    def start_commit(self) -> None:
        """Commit what's staged, after asking for a message

        This is about all files, so nothing should be forgotten in other tabs.
        """
        assert self._doc
        save_first(
            self._doc, find_open(self.staged.root),
            GitVersions.find_unstaged_text, self._commit)

    def _commit(self) -> None:
        doc = self._doc
        if not doc:
            return
        root = self.staged.root
        try:
            files = find_staged_files(root)
            if not files:
                error_dialog(
                    _("Nothing is staged yet"), _(
                        "Under “Not Staged”, copy changes to the staged "
                        "version and save it. Then you can commit them."))
                return
            vc = getattr(doc.meta.get("parent"), "vc", None)
            response, message = CommitDialog(
                doc, root, vc=vc, staged=files).run()
            if response != Gtk.ResponseType.OK:
                return
            output = commit(root, message)
        except StagingError as err:
            show_error(err)
            return
        doc.msgarea_mgr[1].add_dismissable_msg(
            "emblem-ok-symbolic", _("Committed"),
            GLib.markup_escape_text(output.partition("\n")[0]))
        self.reload()
        update_lists()


def show_error(err: StagingError) -> None:
    error_dialog(
        _("Git can’t do this right now"), GLib.markup_escape_text(str(err)))


def find_pages() -> Iterator[Gtk.Widget]:
    """Get what's in all tabs of all windows"""
    app = Gio.Application.get_default()
    for window in app.get_windows() if app else ():
        notebook = getattr(window, "notebook", None)
        yield from notebook.get_children() if notebook else ()


def find_open(root: str) -> List[GitVersions]:
    """Get the comparisons of files in a repository that are open now"""
    root = os.path.realpath(root)
    found = []
    for page in find_pages():
        versions = getattr(page, "meta", {}).get("versions")
        if versions and os.path.realpath(versions.staged.root) == root:
            found.append(versions)
    return found


def find_view(root: str) -> View:
    """Find out what the user wants to see of the files in a repository"""
    for versions in find_open(root):
        return versions.view
    return View.All


def save_first(
    parent: Gtk.Widget, all_versions: List[GitVersions],
    find_unsaved: Callable[[GitVersions], List[int]],
    callback: Callable[[], None],
) -> None:
    """Do something after unsaved changes have been saved, if the user agrees

    :param find_unsaved: Gets those panes of a comparison that matter
    """
    def find_all() -> List[Tuple["FileDiff", int]]:
        return [
            (versions.doc, pane) for versions in all_versions
            if versions.doc for pane in find_unsaved(versions)]

    unsaved = find_all()
    if not unsaved:
        callback()
        return
    names = [doc.textbuffer[pane].data.label for doc, pane in unsaved]
    response = modal_dialog(
        primary=_("Save the changes first?"),
        secondary=GLib.markup_escape_text(
            "\n".join(f"  • {name}" for name in names)),
        buttons=(
            (_("_Cancel"), Gtk.ResponseType.CANCEL, None),
            (_("_Save"), Gtk.ResponseType.OK,
             Gtk.STYLE_CLASS_SUGGESTED_ACTION),
        ),
        parent=parent, messagetype=Gtk.MessageType.QUESTION)
    if response != Gtk.ResponseType.OK:
        return

    def go_on() -> None:
        rest = find_all()
        if not rest:
            callback()
            return
        doc, pane = rest[0]
        if not doc.save_and_continue(pane, go_on):
            # There may be a message that explains it, or has a question
            notebook = doc.get_parent()
            notebook.set_current_page(notebook.page_num(doc))
    go_on()


def show_everywhere(
    root: str, view: View, parent: Gtk.Widget,
    callback: Callable[[], None] = lambda: None,
) -> None:
    """Switch all tabs of a repository to the same view

    The user is either preparing a commit, or looking at what's new.

    :param parent: The tab that the user is in
    :param callback: What to do afterwards, unless the user changes their mind
    """
    # If something is wrong, then it should be about this one
    everything = sorted(
        find_open(root), key=lambda versions: versions.doc is not parent)

    def switch() -> None:
        for versions in everything:
            try:
                versions.switch(view)
            except StagingError as err:
                if versions.doc is parent:
                    show_error(err)
                    return
                # For example, there's a conflict by now
                log.warning("Couldn't switch %s: %s", versions.staged.name, err)
        callback()
    save_first(
        parent, everything, lambda versions: versions.find_unsaved(view),
        switch)


def update_lists(path: Optional[str] = None) -> None:
    """Update the lists of changed files in all tabs

    :param path: The only file that matters
    """
    for page in find_pages():
        if hasattr(page, "on_staging_changed"):
            page.on_staging_changed(path)
