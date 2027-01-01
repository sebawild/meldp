# Copyright (C) 2002-2006 Stephen Kennedy <stevek@gnome.org>
# Copyright (C) 2010-2013 Kai Willadsen <kai.willadsen@gmail.com>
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

import os
import textwrap
from typing import Optional, Sequence, Tuple

from gi.repository import Gio, GObject, Gtk, Pango

from meld.conf import _
from meld.settings import get_meld_settings, settings
from meld.vc._vc import Vc


@Gtk.Template(resource_path='/org/gnome/meld/ui/commit-dialog.ui')
class CommitDialog(Gtk.Dialog):

    __gtype_name__ = "CommitDialog"

    break_commit_message = GObject.Property(type=bool, default=False)

    changedfiles = Gtk.Template.Child()
    textview = Gtk.Template.Child()
    scrolledwindow1 = Gtk.Template.Child()
    previousentry = Gtk.Template.Child()

    def __init__(
        self, parent: Gtk.Widget, root: str, *, vc: Optional[Vc] = None,
        selected: Optional[Sequence[str]] = None,
        staged: Sequence[Tuple[str, str]] = (), prefer_staged: bool = True,
    ):
        """
        :param root: The top folder of the repository
        :param selected: The files that the user has selected. If there are
            none, then it's just about what's staged.
        :param staged: The kind of change and the name of each staged file
        :param prefer_staged: What to choose if there are both
        """
        super().__init__()

        self.set_transient_for(parent.get_toplevel())
        #: Whether it's about what's staged, and not about complete files
        self.only_staged = bool(staged) and prefer_staged

        if selected is None:
            lists = []
        else:
            try:
                lists = [(root, vc.get_files_to_commit(selected))]
            except NotImplementedError:
                topdir = os.path.dirname(os.path.commonprefix(selected))
                lists = [
                    (topdir, [s[len(topdir) + 1:] for s in selected])]
        if staged:
            kinds = {"A": _("new"), "D": _("deleted")}
            lists.insert(0, (root, [
                f"{name} ({kinds[kind]})" if kind in kinds else name
                for kind, name in staged]))
        if len(lists) > 1:
            self._add_choice(lists)
        else:
            self._show_files(*lists[0])

        font = get_meld_settings().font

        self.textview.modify_font(font)
        commit_prefill = vc and vc.get_commit_message_prefill()
        if commit_prefill:
            buf = self.textview.get_buffer()
            buf.set_text(commit_prefill)
            buf.place_cursor(buf.get_start_iter())

        # Try and make the textview wide enough for a standard 80-character
        # commit message.
        context = self.textview.get_pango_context()
        metrics = context.get_metrics(None, None)
        char_width = metrics.get_approximate_char_width() / Pango.SCALE
        width_request, height_request = self.scrolledwindow1.get_size_request()
        self.scrolledwindow1.set_size_request(80 * char_width, height_request)

        settings.bind('vc-show-commit-margin', self.textview,
                      'show-right-margin', Gio.SettingsBindFlags.DEFAULT)
        settings.bind('vc-commit-margin', self.textview,
                      'right-margin-position', Gio.SettingsBindFlags.DEFAULT)
        settings.bind('vc-break-commit-message', self,
                      'break-commit-message', Gio.SettingsBindFlags.DEFAULT)
        self.show_all()

    def _add_choice(self, lists: Sequence[Tuple[str, Sequence[str]]]) -> None:
        """Let the user decide between what's staged and complete files"""
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=3, margin_start=12)
        group = None
        for is_staged, label in (
            (True, _("What’s _staged, and nothing else")),
            (False, _("Everything that’s new in the selected _files")),
        ):
            button = Gtk.RadioButton(
                label=label, use_underline=True, group=group)
            group = group or button

            def on_toggled(
                button: Gtk.RadioButton, is_staged: bool = is_staged,
            ) -> None:
                if button.get_active():
                    self.only_staged = is_staged
                    self._show_files(*lists[0 if is_staged else 1])
            button.connect("toggled", on_toggled)
            box.add(button)
            if is_staged == self.only_staged:
                button.set_active(True)
                on_toggled(button)
        content = self.get_content_area()
        content.pack_start(box, False, False, 6)
        content.reorder_child(box, 0)

    def _show_files(self, folder: str, names: Sequence[str]) -> None:
        names = names or [_("No files will be committed")]
        self.changedfiles.set_text(
            "\n".join([f"(in {folder})", *(f"\t{name}" for name in names)]))

    def run(self):
        self.previousentry.set_active(-1)
        self.textview.grab_focus()
        response = super().run()
        msg = None
        if response == Gtk.ResponseType.OK:
            show_margin = self.textview.get_show_right_margin()
            margin = self.textview.get_right_margin_position()
            buf = self.textview.get_buffer()
            msg = buf.get_text(*buf.get_bounds(), include_hidden_chars=False)
            # This is a dependent option because of the margin column
            if show_margin and self.props.break_commit_message:
                paragraphs = msg.split("\n\n")
                msg = "\n\n".join(textwrap.fill(p, margin) for p in paragraphs)
            if msg.strip():
                self.previousentry.prepend_history(msg)
        self.destroy()
        return response, msg

    @Gtk.Template.Callback()
    def on_previousentry_activate(self, gentry):
        idx = gentry.get_active()
        if idx != -1:
            model = gentry.get_model()
            buf = self.textview.get_buffer()
            buf.set_text(model[idx][1])


@Gtk.Template(resource_path='/org/gnome/meld/ui/push-dialog.ui')
class PushDialog(Gtk.MessageDialog):

    __gtype_name__ = "PushDialog"

    def __init__(self, parent):
        super().__init__()

        self.set_transient_for(parent.get_toplevel())
        self.show_all()

    def run(self):
        # TODO: Ask the VC for a more informative label for what will happen.
        # In git, this is probably the parsed output of push --dry-run.

        response = super().run()
        self.destroy()
        return response
