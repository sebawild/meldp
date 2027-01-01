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

"""Show what a patch from the clipboard does to a file that's open

The patched version goes into the other pane of a file comparison. From there,
changes can be copied over one by one, as in any other comparison. Nothing else
changes the user's own text.

There are two directions: the patch can still be missing in the file, or it can
be there already. Two equations above the panes show which one it is, and the
other one is just a click away.
"""

import os
import re
from typing import TYPE_CHECKING, Callable, List, Optional, Sequence, Tuple

from gi.repository import Gdk, Gio, GLib, Gtk, GtkSource

from meld.conf import _, ngettext
from meld.meldbuffer import MeldBufferState
from meld.misc import error_dialog, modal_dialog
from meld.patch.applier import ToolMissing
from meld.patch.locator import find_repository
from meld.patch.matcher import Fit
from meld.patch.parser import PatchError, parse_patch
from meld.patch.preview import write_preview
from meld.patch.session import FileChange, PatchSession, Status
from meld.patchdialog import PatchInfo
from meld.settings import get_settings
from meld.textformat import TextFormat, convert
from meld.ui.patchequation import PatchEquation
from meld.ui.pictograms import Origin

if TYPE_CHECKING:
    from meld.filediff import FileDiff

HUNK = re.compile(r"^@@ -\d", re.MULTILINE)
#: Most places in a message that say why something doesn't fit
MAX_REASONS = 4


def is_patch(text: str) -> bool:
    """Whether a text is a patch, rather than some file with a diff in it"""
    if not HUNK.search(text):
        return False
    try:
        patches = parse_patch(text.encode())
    except (PatchError, UnicodeEncodeError):
        return False
    return any(patch.hunks for patch in patches.files)


def _check(text: str) -> None:
    """
    :raises PatchError: if there's no change in it
    """
    if not any(
        patch.hunks or patch.kind != "modify" or patch.binary is not None
        or patch.new_mode != patch.old_mode or patch.combined
        for patch in parse_patch(text.encode()).files
    ):
        raise PatchError("There are only file names, and no changes.")


def request_patch(callback: Callable[[str], None]) -> None:
    """Get a patch from the clipboard, or tell the user that there's none"""
    def on_text(clipboard: Gtk.Clipboard, text: Optional[str]) -> None:
        try:
            _check(text or "")
        except (PatchError, UnicodeEncodeError) as err:
            error_dialog(
                _("There’s no patch in the clipboard"),
                GLib.markup_escape_text(str(err)))
            return
        callback(text)
    Gtk.Clipboard.get_default(Gdk.Display.get_default()).request_text(on_text)


def find_file(name: str, folder: str) -> Optional[str]:
    """Find the file that a name in a patch stands for, if it's that easy"""
    parts = [part for part in name.split("/") if part not in ("", ".", "..")]
    paths = (os.path.join(folder, *parts[i:]) for i in range(len(parts)))
    return next(filter(os.path.isfile, paths), None)


def choose_file(parent: Gtk.Widget, text: str) -> Optional[Gio.File]:
    """Ask for the file that a patch is for"""
    names = {
        os.fsdecode(patch.names[-1])
        for patch in parse_patch(text.encode()).files if patch.names}
    title = _("Choose the File for This Patch")
    path = None
    if len(names) == 1:
        name = names.pop()
        title += f" ({os.path.basename(name)})"
        path = find_file(name, os.getcwd())
    dialog = Gtk.FileChooserNative(
        title=title, transient_for=parent.get_toplevel(), local_only=False)
    if path:
        dialog.set_filename(path)
    else:
        dialog.set_current_folder(os.getcwd())
    response = dialog.run()
    gfile = dialog.get_file()
    dialog.destroy()
    return gfile if response == Gtk.ResponseType.ACCEPT else None


def get_usual_pane() -> int:
    """Get the pane for the user's own file"""
    return 0 if get_settings().get_boolean("vc-left-is-local") else 1


def open_in_new_tab(
    window: Gtk.Window, patch: str, gfile: Optional[Gio.File], text: str = "",
) -> None:
    """Show what a patch does to a file, or else to some text"""
    base = get_usual_pane()
    gfiles: List[Optional[Gio.File]] = [None, None]
    gfiles[base] = gfile
    doc = window.append_filediff(gfiles)
    window.notebook.set_current_page(window.notebook.page_num(doc))
    paster = getattr(doc, "patch_paster", None)
    if not paster:
        error_dialog(_("Patches are only for text files"), "")
        return
    if not gfile:
        doc.textbuffer[base].set_text(text)
    paster.show_when_ready(patch, base)


class PatchPaster:
    """Shows a pasted patch in a comparison of two files"""

    def __init__(self, doc: "FileDiff", bar: Gtk.Box) -> None:
        self._doc = doc
        self._bar = bar
        #: The patch. That's only set while we show one.
        self._patch = ""
        #: The pane with the user's text, and the one with what comes of it
        self._base = self._target = -1
        self._is_reverse = False
        #: What's in the target pane
        self._gfile: Optional[Gio.File] = None
        #: What to show as soon as all files are there
        self._pending: Optional[Tuple[str, int, Optional[bool]]] = None
        #: The patch that we have asked about already
        self._offered = ""

    # Finding out which text it's about

    def _get_text(self, pane: int) -> str:
        buf = self._doc.textbuffer[pane]
        return buf.get_text(*buf.get_bounds(), False)

    def _is_blank(self, pane: int) -> bool:
        buf = self._doc.textbuffer[pane]
        return not buf.data.gfiletarget and not buf.get_char_count()

    def is_showing(self, pane: int) -> bool:
        """Whether a pane has what the current patch makes of the other one"""
        return pane == self._target and bool(self._gfile) and (
            _are_equal(self._doc.textbuffer[pane].data.gfile, self._gfile))

    def _has_patch(self, pane: int, patch: str) -> bool:
        """Whether someone has pasted this patch here as a text"""
        return not self._doc.textbuffer[pane].data.gfiletarget and (
            _normalize(self._get_text(pane)) == _normalize(patch))

    def find_base(self, pane: int, patch: str = "") -> Optional[int]:
        """Find the pane with the text that a patch is for

        :param pane: The one that the user has chosen
        """
        doc = self._doc
        panes = [pane, 1, 0, 2] if doc.num_panes == 3 else [pane, 1, 0]
        candidates = [
            i for i in dict.fromkeys(panes) if 0 <= i < doc.num_panes
            and doc.textbuffer[i].data.state is MeldBufferState.LOAD_FINISHED
            and not self._is_blank(i) and not self.is_showing(i)
            and not (patch and self._has_patch(i, patch))]
        for is_better in (
            # If there's a version that can't change, then it's for looking only
            lambda i: doc.textview[i].get_editable(),
            # Someone may have pasted a patch as a text
            lambda i: doc.textbuffer[i].data.gfiletarget or not is_patch(
                self._get_text(i)),
        ):
            candidates = [*filter(is_better, candidates)] or candidates
        return candidates[0] if candidates else None

    def _find_target(self, base: int, patch: str) -> Optional[int]:
        """Find the pane for the result, unless there's something else there"""
        target = 1 - base
        if self._doc.num_panes != 2:
            return None
        if self.is_showing(target):
            is_modified = self._doc.textbuffer[target].get_modified()
            return None if is_modified else target
        if self._is_blank(target) or self._has_patch(target, patch):
            return target
        return None

    def get_name(self, pane: int) -> str:
        gfile = self._doc.textbuffer[pane].data.gfiletarget
        return gfile.get_basename() if gfile else _("your text")

    # Opening a patch

    def paste(self, pane: int = -1) -> None:
        """Take the patch from the clipboard

        :param pane: The pane that the user has chosen, or that has the focus
        """
        request_patch(lambda patch: self.open(patch, pane))

    def open(self, patch: str, pane: int = -1) -> None:
        """Show a patch, in another tab if there's no room for it here"""
        doc = self._doc
        base = self.find_base(pane, patch)
        if base is None:
            if any(
                buf.data.gfile and buf.data.state is not (
                    MeldBufferState.LOAD_FINISHED)
                for buf in doc.textbuffer[:doc.num_panes]
            ):
                error_dialog(
                    _("There’s no file for this patch"),
                    _("It couldn’t be loaded completely."))
                return
            self._open_file(patch)
            return
        target = self._find_target(base, patch)
        if target is not None:
            self._show(patch, base, target)
            return
        buf = doc.textbuffer[base]
        gfile = buf.data.gfiletarget
        window = doc.get_toplevel()
        if not gfile or not buf.get_modified():
            open_in_new_tab(window, patch, gfile, self._get_text(base))
        elif self._confirm_saving(base):
            doc.save_and_continue(base, lambda: open_in_new_tab(
                window, patch, buf.data.gfiletarget))

    def _open_file(self, patch: str) -> None:
        """Ask for the file, and load it here if this tab is still empty"""
        doc = self._doc
        gfile = choose_file(doc, patch)
        if not gfile:
            return
        free = [
            pane for pane in range(doc.num_panes)
            if self._is_blank(pane) or self._has_patch(pane, patch)]
        if doc.num_panes != 2 or len(free) != 2:
            open_in_new_tab(doc.get_toplevel(), patch, gfile)
            return
        base = get_usual_pane()
        if not self._is_blank(base):
            base = 1 - base
        self.show_when_ready(patch, base)
        doc.set_file(base, gfile)

    def _confirm_saving(self, pane: int) -> bool:
        response = modal_dialog(
            primary=_("Save “{name}” first?").format(name=self.get_name(pane)),
            secondary=_(
                "The patch opens in a new tab, next to the file as it is on "
                "the disk."),
            buttons=(
                (_("_Cancel"), Gtk.ResponseType.CANCEL, None),
                (_("_Save"), Gtk.ResponseType.OK,
                 Gtk.STYLE_CLASS_SUGGESTED_ACTION),
            ),
            parent=self._doc, messagetype=Gtk.MessageType.QUESTION)
        return response == Gtk.ResponseType.OK

    def show_when_ready(self, patch: str, base: int) -> None:
        """Show a patch as soon as its file is loaded"""
        self._pending = patch, base, None

    def offer(self) -> None:
        """If one of the texts is a patch, offer to show what it does"""
        doc = self._doc
        if doc.num_panes != 2 or self._gfile:
            return
        for pane in range(2):
            if doc.textbuffer[pane].data.gfiletarget or self._is_blank(pane):
                continue
            text = self._get_text(pane)
            if text == self._offered or not is_patch(text):
                continue
            base = self.find_base(1 - pane, text)
            if base is None or is_patch(self._get_text(base)):
                continue
            self._offered = text
            doc.msgarea_mgr[pane].add_action_msg(
                "dialog-information-symbolic", _("This is a patch"),
                GLib.markup_escape_text(
                    _("Do you want to see what it does to {name}?").format(
                        name=self.get_name(base))),
                _("Show"), self._accept_offer, pane)
            break

    def _accept_offer(self, pane: int) -> None:
        text = self._get_text(pane)
        if is_patch(text):
            self.open(text, 1 - pane)

    # What happens in the comparison

    def on_loading(self, pane: int, gfile: Optional[Gio.File]) -> None:
        """A pane is about to get another text"""
        if not self._gfile or self._pending:
            return
        if pane == self._target and not _are_equal(gfile, self._gfile):
            self._end()
        elif pane == self._base:
            # Start again with what's there then
            gfile_before = self._doc.textbuffer[pane].data.gfile
            self._pending = self._patch, pane, (
                self._is_reverse if _are_equal(gfile, gfile_before)
                else None)

    def on_compared(self) -> None:
        """All texts are there, and the comparison is finished"""
        if not self._pending:
            if not self._gfile:
                self.offer()
            return
        patch, base, is_reverse = self._pending
        self._pending = None
        # Let the comparison finish what it's doing
        self._doc.scheduler.add_task(
            lambda: self._show_pending(patch, base, is_reverse))

    def _show_pending(
        self, patch: str, base: int, is_reverse: Optional[bool],
    ) -> None:
        state = self._doc.textbuffer[base].data.state
        target = self._find_target(base, patch)
        if state is MeldBufferState.LOAD_FINISHED and target is not None:
            self._show(patch, base, target, is_reverse)

    def _end(self) -> None:
        """Turn this into a normal comparison again"""
        self._patch = ""
        self._gfile = None
        self._bar.hide()
        for key in ("labels", "patch", "tablabel"):
            self._doc.meta.pop(key, None)
        self._doc.filelabel[self._target].props.custom_label = None

    # Showing the result

    def _show(
        self, patch: str, base: int, target: int,
        is_reverse: Optional[bool] = None,
    ) -> bool:
        """Put the patched version into a pane

        :param is_reverse: Whether the text already has the changes of the
            patch. If None, find out.
        """
        doc = self._doc
        # After a click on an equation, or reloading the file, we're still at
        # the same place
        keep_view = is_reverse is not None
        try:
            content = doc.get_new_format(base)
            try:
                data = convert(patch.encode(), content.charset, "UTF-8")
            except GLib.Error:
                # There's something in it that isn't possible in the file. To
                # have a look, another encoding is fine.
                data = patch.encode()
                content = TextFormat(
                    convert(content.content, "UTF-8", content.charset))
            sessions = [
                self._run(data, content.content, base, reverse)
                for reverse in (False, True)]
        except ToolMissing as err:
            self._show_problem(
                base, _("The program “{name}” is missing").format(name=err),
                _("Meld needs it to work with patches. Please install the "
                  "package of the same name."))
            return False
        except (PatchError, OSError, GLib.Error) as err:
            self._show_problem(
                base, _("This patch can’t be used"),
                getattr(err, "message", None) or str(err))
            return False

        changes = [session.changes[0] for session in sessions]
        if is_reverse is None:
            is_reverse = _is_done(*changes)
        session, change = sessions[is_reverse], changes[is_reverse]
        name = self.get_name(base)
        is_lost = change.status is Status.REVIEW and (
            change.patched == change.before
            or {hunk.fit for hunk in change.hunks} == {Fit.LOST})
        if is_lost or change.status in (Status.MISSING, Status.UNSUPPORTED):
            self._show_problem(
                base, _("This patch doesn’t fit {name}").format(name=name),
                _explain(change), patch if change.expected else "")
            return False

        self._patch = patch
        self._base, self._target = base, target
        self._is_reverse = is_reverse
        self._load(change, content, keep_view)
        self._show_equations(name)
        self._show_messages(session, change, name, is_done=(
            is_reverse and changes[0].status is Status.APPLIED))
        return True

    def _run(
        self, data: bytes, content: bytes, base: int, reverse: bool,
    ) -> PatchSession:
        gfile = self._doc.textbuffer[base].data.gfiletarget
        path = gfile and gfile.get_path() or os.path.join(
            os.sep, gfile.get_basename() if gfile else "text")
        session = PatchSession(data, path, reverse=reverse, content=content)
        if not session.run_all():
            raise PatchError("The patch doesn’t change anything.")
        return session

    def _load(
        self, change: FileChange, content: TextFormat, keep_view: bool,
    ) -> None:
        """Load the patched version, and keep everything else as it is"""
        doc, base, target = self._doc, self._base, self._target
        name = self.get_name(base)
        gfile = doc.textbuffer[base].data.gfiletarget
        result = change.patched or b""
        if not gfile and self._get_text(base).endswith("\n"):
            # Pasted text usually has an empty last line on the screen. In a
            # file, that's just the end of the line before it.
            result += b"\n"
        path = write_preview(
            "patched", gfile.get_basename() if gfile else "text", result)
        self._gfile = Gio.File.new_for_path(path)

        label = (
            _("{name} — without the patch") if self._is_reverse else
            _("{name} — with the patch")).format(name=name)
        labels: List[Optional[str]] = [None, None]
        labels[target] = label
        titles = [name, name]
        titles[target] = label
        local_path = gfile.get_path() if gfile else None
        root = local_path and find_repository(os.path.dirname(local_path))
        doc.meta.update({
            "labels": labels,
            "focus_pane": base,
            "tablabel": label,
            "patch": PatchInfo(
                name=os.path.relpath(local_path, root) if root else (
                    gfile.get_basename() if gfile else ""),
                titles=titles,
                old=target if self._is_reverse else base,
                absent=[target] if change.patched is None else []),
        })
        encoding = GtkSource.Encoding.get_from_charset(content.charset)
        doc.replace_versions({target: (self._gfile, encoding)}, keep_view)
        doc.filelabel[target].props.custom_label = label
        doc.textbuffer[target].data.label = label
        doc.textbuffer[target].data.origin = (
            Origin.Unpatched if self._is_reverse else Origin.Patched)
        # Opening another file shouldn't start in the temporary folder
        doc.file_open_button[target].props.file = gfile

    def _show_equations(self, name: str) -> None:
        for child in self._bar.get_children():
            self._bar.remove(child)
        group = None
        for is_reverse, version, caption in (
            (False, _("new version"),
             _("The patch isn’t in {name} yet. Show what it adds.")),
            (True, _("old version"),
             _("The patch is in {name} already. Show how to take it out.")),
        ):
            titles = [name, name]
            titles[self._target] = version
            # What the patch starts with, and what it leads to
            button = PatchEquation(
                group, (titles[0], titles[1]), are_folders=False,
                is_forward=(self._base == 0) != is_reverse,
                caption=caption.format(name=name), is_compact=True)
            group = group or button
            button.set_active(is_reverse == self._is_reverse)
            button.connect("toggled", self._on_chosen, is_reverse)
            self._bar.add(button)
        self._bar.show()

    def _on_chosen(self, button: PatchEquation, is_reverse: bool) -> None:
        if not button.get_active() or is_reverse == self._is_reverse:
            return
        target = self._doc.textbuffer[self._target]
        if (
            (target.get_modified() and not self._doc.check_unsaved_changes(
                [target]))
            or not self._show(
                self._patch, self._base, self._target, is_reverse)
        ):
            self._show_equations(self.get_name(self._base))

    def _show_messages(
        self, session: PatchSession, change: FileChange, name: str,
        is_done: bool,
    ) -> None:
        """Say what's special about this patch

        :param is_done: Whether all of it is in the file already
        """
        base, target = (
            self._doc.msgarea_mgr[pane] for pane in (self._base, self._target))
        base.clear()
        icon = "dialog-information-symbolic"
        escape = GLib.markup_escape_text
        num_applied = change.count(Fit.APPLIED)
        if change.status is Status.REVIEW:
            self._show_problem(
                self._base, _("Not everything fits"), _explain(change),
                self._patch if change.expected else "")
        elif change.status is Status.APPLIED:
            base.add_dismissable_msg(
                icon, escape((
                    _("The changes of this patch aren’t in {name}")
                    if self._is_reverse else
                    _("{name} already has the changes of this patch")
                ).format(name=name)), None)
        elif is_done:
            base.add_dismissable_msg(
                icon, escape(
                    _("{name} already has the changes of this patch")
                    .format(name=name)),
                escape(_("So this shows the version from before.")))
        elif num_applied:
            base.add_dismissable_msg(
                icon, escape(ngettext(
                    "{n} of {total} parts of this patch is done already",
                    "{n} of {total} parts of this patch are done already",
                    num_applied,
                ).format(n=num_applied, total=len(change.hunks))), None)

        notes = "\n".join(session.patches.notes)
        gfile = self._doc.textbuffer[self._base].data.gfiletarget
        folder = gfile and gfile.get_parent()
        if session.num_ignored and folder and folder.get_path():
            target.add_action_msg(
                icon, escape(ngettext(
                    "This patch also changes another file",
                    "This patch also changes {n} other files",
                    session.num_ignored).format(n=session.num_ignored)),
                escape(notes) or None, _("Show All"), self._show_in_folder,
                folder.get_path())
        elif notes:
            target.add_dismissable_msg(
                icon, escape(_("About this patch")), escape(notes))
        elif change.status is Status.REVIEW:
            target.add_dismissable_msg(
                icon, escape(_("With the patch")),
                escape(_("Everything is at its most likely place")))

    def _show_problem(
        self, pane: int, primary: str, secondary: str, patch: str = "",
    ) -> None:
        """
        :param patch: If it's possible to compare the file to what the patch
            expects, then that's the patch
        """
        buf = self._doc.textbuffer[pane]
        gfile = buf.data.gfiletarget
        path = gfile and gfile.get_path()
        args = (
            "dialog-warning-symbolic", GLib.markup_escape_text(primary),
            GLib.markup_escape_text(secondary))
        mgr = self._doc.msgarea_mgr[pane]
        if patch and path and not buf.get_modified():
            mgr.add_action_msg(
                *args, _("Compare All Versions"), self._show_in_folder, path,
                patch)
        else:
            mgr.add_dismissable_msg(*args)

    def _show_in_folder(self, path: str, patch: str = "") -> None:
        """Open the tab for patches that change more than one file

        :param path: A folder, or a file for which there's more to see
        """
        window = self._doc.get_toplevel()
        doc = window.append_patchview(
            path, is_default=True, data=(patch or self._patch).encode(),
            origin=_("Clipboard"), reverse=self._is_reverse)
        window.notebook.set_current_page(window.notebook.page_num(doc))


def _are_equal(gfile: Optional[Gio.File], other: Optional[Gio.File]) -> bool:
    return bool(gfile and other and gfile.equal(other))


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").strip("\n")


def _is_done(forward: FileChange, backward: FileChange) -> bool:
    """Whether a file already has the changes, going by both directions"""
    if Status.READY in (forward.status, backward.status):
        return forward.status is not Status.READY
    if forward.status is Status.APPLIED:
        return True

    def count_doubts(change: FileChange) -> int:
        return sum(not hunk.fit.is_certain for hunk in change.hunks)
    return backward.status is Status.REVIEW and (
        count_doubts(backward) < count_doubts(forward))


def _explain(change: FileChange) -> str:
    """Say why a patch doesn't fit"""
    doubtful = [hunk for hunk in change.hunks if not hunk.fit.is_certain]
    reasons: Sequence[str] = [
        _("Line {line}: {reason}").format(line=hunk.line, reason=hunk.reason)
        for hunk in doubtful[:MAX_REASONS]]
    if len(doubtful) > MAX_REASONS:
        reasons = [*reasons, "…"]
    return "\n".join(reasons) or change.reason[:1].upper() + change.reason[1:]
