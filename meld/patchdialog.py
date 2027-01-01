# Copyright (C) 2002-2006 Stephen Kennedy <stevek@gnome.org>
# Copyright (C) 2009-2010, 2013 Kai Willadsen <kai.willadsen@gmail.com>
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

"""The window for saving a patch, in whatever direction it's needed"""

import os
import threading
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from gi.repository import Gdk, Gio, GLib, Gtk, GtkSource, Pango

from meld import safewrite
from meld.conf import _, ngettext
from meld.iohelpers import prompt_save_filename
from meld.misc import error_dialog, get_modal_parent
from meld.patch.applier import ToolMissing
from meld.patch.creator import Creation, CreationError, NewPatch
from meld.settings import get_meld_settings
from meld.ui.patchequation import PatchEquation
from meld.ui.pictograms import FIRST, SECOND

#: There's no point in scrolling through more than this
MAX_PREVIEW = 400_000


@dataclass
class PatchInfo:
    """What a file comparison doesn't know about its files by itself

    This is the entry `patch` of the metadata of a comparison.
    """

    #: Relative path for use in the patch
    name: str = ""
    #: What to call the versions, if not by their file names
    titles: Sequence[str] = ()
    #: Pane of the version that comes first in time, if there are two panes
    old: int = 0
    #: Panes that only look like an empty file, as there isn't one
    absent: Sequence[int] = ()
    #: Descriptions of a patch that leads to the newer version, and back
    captions: Sequence[str] = ()


@dataclass
class Scope:
    """Something to make a patch for, such as the selected files"""

    label: str
    #: Creates a patch that turns one pane into another, given their numbers
    create: Callable[[int, int], Creation]
    notes: List[str] = field(default_factory=list)


@Gtk.Template(resource_path='/org/gnome/meld/ui/patch-dialog.ui')
class PatchDialog(Gtk.Dialog):

    __gtype_name__ = "PatchDialog"

    RESPONSE_SAVE = 0
    RESPONSE_COPY = 1

    copy_button = Gtk.Template.Child()
    equation_box = Gtk.Template.Child()
    notes_box = Gtk.Template.Child()
    notes_label = Gtk.Template.Child()
    pair_box = Gtk.Template.Child()
    save_button = Gtk.Template.Child()
    scope_box = Gtk.Template.Child()
    spinner = Gtk.Template.Child()
    status_label = Gtk.Template.Child()
    textview: Gtk.TextView = Gtk.Template.Child()

    #: The patch as shown, unless it isn't ready yet
    patch: Optional[NewPatch]

    def __init__(
        self, parent: Gtk.Widget, titles: Sequence[str],
        scopes: Sequence[Scope], *, info: Optional[PatchInfo] = None,
        are_folders: bool = False, scope: int = 0, filename: str = "",
    ):
        """
        :param titles: What to call each of the panes
        :param scopes: What the patch can be about
        :param info: Which direction to start with
        :param scope: Index of the scope to start with
        :param filename: Suggestion for the name of the patch file
        """
        super().__init__()
        self.set_transient_for(get_modal_parent(parent))
        self.titles = titles
        self.scopes = scopes
        self.info = info or PatchInfo()
        self.are_folders = are_folders
        self.filename = filename
        self.pair = (0, 1)
        self.is_forward = len(titles) > 2 or self.info.old == 0
        self.scope = scope
        self.patch = None
        self._job = 0

        buf = GtkSource.Buffer()
        buf.create_tag("header", weight=Pango.Weight.BOLD)
        buf.create_tag("position", style=Pango.Style.ITALIC)
        for name, colour in (("first", FIRST), ("second", SECOND)):
            # The same colours as in the equation, but behind the text
            buf.create_tag(
                name, paragraph_background_rgba=Gdk.RGBA(*colour, 0.25))
        self.textview.set_buffer(buf)
        meld_settings = get_meld_settings()
        buf.set_style_scheme(meld_settings.style_scheme)
        self.textview.modify_font(meld_settings.font)

        if len(titles) > 2:
            self._add_choices(
                self.pair_box, [
                    _("Left and middle panes"), _("Middle and right panes")],
                0, self._on_pair_chosen)
        if len(scopes) > 1:
            self._add_choices(
                self.scope_box, [s.label for s in scopes], scope,
                self._on_scope_chosen)
        self._show_equations()
        self._create()

    # Choices

    @staticmethod
    def _add_choices(
        box: Gtk.Box, labels: Sequence[str], active: int,
        callback: Callable[[int], None],
    ) -> None:
        group = None
        for i, label in enumerate(labels):
            button = Gtk.RadioButton(visible=True, label=label, group=group)
            group = group or button
            button.set_active(i == active)
            box.add(button)

            def on_toggled(button: Gtk.RadioButton, choice: int) -> None:
                if button.get_active():
                    callback(choice)
            button.connect('toggled', on_toggled, i)
        box.show()

    def _on_pair_chosen(self, first: int) -> None:
        self.pair = (first, first + 1)
        self._show_equations()
        self._create()

    def _on_scope_chosen(self, scope: int) -> None:
        self.scope = scope
        self._create()

    def _on_direction_chosen(
        self, button: PatchEquation, is_forward: bool,
    ) -> None:
        if button.get_active() and is_forward != self.is_forward:
            self.is_forward = is_forward
            self._create()

    def _show_equations(self) -> None:
        for child in self.equation_box.get_children():
            self.equation_box.remove(child)
        titles = (self.titles[self.pair[0]], self.titles[self.pair[1]])
        group = None
        for is_forward in (True, False):
            button = PatchEquation(
                group, titles, are_folders=self.are_folders,
                is_forward=is_forward, caption=self._get_caption(is_forward))
            group = group or button
            button.set_active(is_forward == self.is_forward)
            button.connect('toggled', self._on_direction_chosen, is_forward)
            self.equation_box.add(button)

    def _get_caption(self, is_forward: bool) -> str:
        if self.info.captions and len(self.titles) == 2:
            return self.info.captions[is_forward != (self.info.old == 0)]
        if len(self.titles) == 2:
            return (
                _("Turns the left side into the right one") if is_forward else
                _("Turns the right side into the left one"))
        if self.pair[0] == 0:
            return (
                _("Turns the left side into the middle one") if is_forward else
                _("Turns the middle one into the left side"))
        return (
            _("Turns the middle one into the right side") if is_forward else
            _("Turns the right side into the middle one"))

    # Creating the patch

    def _create(self) -> None:
        """Create the patch in the background, and then show it"""
        self._job += 1
        self.patch = None
        self.save_button.set_sensitive(False)
        self.copy_button.set_sensitive(False)
        self.spinner.start()
        old, new = self.pair if self.is_forward else reversed(self.pair)
        threading.Thread(
            target=self._run_job, daemon=True,
            args=(self._job, self.scopes[self.scope].create(old, new)),
        ).start()

    def _run_job(self, job: int, creation: Creation) -> None:
        """Create a patch; this is what runs in another thread"""
        result: Optional[NewPatch] = None
        problem = ""
        try:
            while True:
                name = next(creation)
                if job != self._job:
                    creation.close()
                    return
                GLib.idle_add(self._show_progress, job, name)
        except StopIteration as stop:
            result = stop.value
        except ToolMissing as err:
            problem = _("This needs the program “{}”, which isn’t installed."
                        ).format(err)
        except (CreationError, OSError) as err:
            problem = str(err)
        GLib.idle_add(self._show_result, job, result, problem)

    def _show_progress(self, job: int, name: str) -> None:
        if job == self._job:
            self.status_label.set_text(_("Creating the patch…") + (
                f" {_to_text(name)}" if name else ""))

    def _show_result(
        self, job: int, patch: Optional[NewPatch], problem: str,
    ) -> None:
        if job != self._job:
            return
        self.spinner.stop()
        self.patch = patch
        data = patch.data if patch else b""
        shown = data[:MAX_PREVIEW]
        if len(shown) < len(data):
            shown = shown[:shown.rfind(b"\n") + 1]
        self._show_text(shown.decode("utf-8", "replace"))

        self.save_button.set_sensitive(bool(data))
        can_copy = _is_text(data)
        self.copy_button.set_sensitive(bool(data) and can_copy)
        self.copy_button.set_tooltip_text(None if can_copy else _(
            "Some files aren’t UTF-8 encoded, and would be damaged this way"))

        notes = [*self.scopes[self.scope].notes, *(patch.notes if patch else [])]
        if patch and patch.num_binary:
            notes.append(_(
                "This includes binary files. “git apply” and Meld can deal "
                "with that, but “patch” can’t."))
        if patch and patch.num_links:
            notes.append(_(
                "This includes symbolic links. “git apply” can deal with that, "
                "but Meld can’t yet."))
        if patch and len(shown) < len(data):
            notes.append(_("The preview only shows the beginning."))
        self.status_label.set_text(
            problem or (_summarize(patch) if patch else ""))
        self.notes_label.set_text("\n".join(notes))
        self.notes_box.set_visible(bool(notes))

    def _show_text(self, text: str) -> None:
        """Show a patch, with its lines in the colour of where they're from"""
        buf = self.textview.get_buffer()
        buf.set_text("")
        removed, added = (
            ("first", "second") if self.is_forward else ("second", "first"))
        in_hunk = False
        for line in text.split("\n"):
            if line.startswith("diff --git "):
                in_hunk = False
            elif line.startswith("@@ "):
                in_hunk = True
            if not in_hunk:
                tag = "header" if line[:4] in ("diff", "--- ", "+++ ") else ""
            else:
                tag = {"-": removed, "+": added, "@": "position"}.get(
                    line[:1], "")
            end = buf.get_end_iter()
            if tag:
                buf.insert_with_tags_by_name(end, line + "\n", tag)
            else:
                buf.insert(end, line + "\n")
        buf.place_cursor(buf.get_start_iter())

    # Using the patch

    def run(self) -> None:
        while True:
            response = super().run()
            if response == self.RESPONSE_COPY and self.patch:
                clipboard = Gtk.Clipboard.get_default(Gdk.Display.get_default())
                clipboard.set_text(self.patch.data.decode(), -1)
                clipboard.store()
            elif response == self.RESPONSE_SAVE and self.patch:
                gfile = prompt_save_filename(
                    _("Save Patch"), self, self.filename)
                if not gfile or not self._save(gfile, self.patch.data):
                    # There may be another try
                    continue
            break
        # Whatever is still going on in the background can stop now
        self._job += 1
        self.destroy()

    def _save(self, gfile: Gio.File, data: bytes) -> bool:
        """Save the patch byte by byte, as it can have several encodings"""
        path = gfile.get_path() if gfile.is_native() else None
        try:
            if path:
                safewrite.save(path, data)
            else:
                gfile.replace_contents(
                    data, None, False, Gio.FileCreateFlags.NONE, None)
        except (OSError, safewrite.WriteError, GLib.Error) as err:
            reason = getattr(err, "strerror", None) or str(err)
            error_dialog(
                primary=_("Could not save file %s.") % gfile.get_parse_name(),
                secondary=_("Couldn’t save file due to:\n%s") % (
                    GLib.markup_escape_text(reason)))
            return False
        return True


def _to_text(name: str) -> str:
    return os.fsencode(name).decode("utf-8", "replace")


def _is_text(data: bytes) -> bool:
    try:
        return "\0" not in data.decode()
    except UnicodeDecodeError:
        return False


def _summarize(patch: NewPatch) -> str:
    """Describe a patch in a line"""
    if not patch.data:
        return _("There are no differences.")
    kinds: List[Tuple[int, str]] = [
        (patch.count("modify"), _("{} changed")),
        (patch.count("add"), _("{} new")),
        (patch.count("delete"), _("{} deleted"))]
    parts = []
    if len(patch.files) > 1 or patch.files[0].kind != "modify":
        parts.append(
            ngettext("{} file", "{} files", len(patch.files)).format(
                len(patch.files)) + ": " + ", ".join(
                    text.format(number) for number, text in kinds if number))
    added, removed = patch.count_lines("+"), patch.count_lines("-")
    if added or removed or not parts:
        parts.append(ngettext(
            "{added} line added, {removed} removed",
            "{added} lines added, {removed} removed", added).format(
                added=added, removed=removed))
    return " · ".join(parts)
