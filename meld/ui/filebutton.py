
from typing import Callable, List, NamedTuple, Optional

from gi.repository import Gdk, Gio, GObject, Gtk

from meld.conf import _


class MenuEntry(NamedTuple):
    label: str
    #: The shortcut that does the same
    accelerator: str
    callback: Callable[[], None]


class MeldFileButton(Gtk.Button):
    __gtype_name__ = "MeldFileButton"

    file: Optional[Gio.File] = GObject.Property(
        type=Gio.File,
        nick="Most recently selected file",
    )

    pane: int = GObject.Property(
        type=int,
        nick="Index of pane associated with this file selector",
        flags=(
            GObject.ParamFlags.READWRITE |
            GObject.ParamFlags.CONSTRUCT_ONLY
        ),
    )

    action: Gtk.FileChooserAction = GObject.Property(
        type=Gtk.FileChooserAction,
        nick="File selector action",
        flags=(
            GObject.ParamFlags.READWRITE |
            GObject.ParamFlags.CONSTRUCT_ONLY
        ),
        default=Gtk.FileChooserAction.OPEN,
    )

    local_only: bool = GObject.Property(
        type=bool,
        nick="Whether selected files should be limited to local file:// URIs",
        flags=(
            GObject.ParamFlags.READWRITE |
            GObject.ParamFlags.CONSTRUCT_ONLY
        ),
        default=True,
    )

    dialog_label: str = GObject.Property(
        type=str,
        nick="Label for the file selector dialog",
        flags=(
            GObject.ParamFlags.READWRITE |
            GObject.ParamFlags.CONSTRUCT_ONLY
        ),
    )

    @GObject.Signal('file-selected')
    def file_selected_signal(self, pane: int, file: Gio.File) -> None:
        ...

    icon_action_map = {
        Gtk.FileChooserAction.OPEN: "document-open-symbolic",
        Gtk.FileChooserAction.SELECT_FOLDER: "folder-open-symbolic",
    }

    #: Gives other ways to fill the pane. Then the button opens a menu.
    get_menu_entries: Optional[Callable[[], List[MenuEntry]]] = None

    def do_realize(self) -> None:
        Gtk.Button.do_realize(self)

        image = Gtk.Image.new_from_icon_name(
            self.icon_action_map[self.action], Gtk.IconSize.BUTTON)
        self.set_image(image)

    def do_clicked(self) -> None:
        if not self.get_menu_entries:
            self.choose_file()
            return
        menu = Gtk.Menu()
        for label, accelerator, callback in (
            MenuEntry(_("_Open File…"), "", self.choose_file),
            *self.get_menu_entries(),
        ):
            item = Gtk.MenuItem.new_with_mnemonic(label)
            if accelerator:
                item.get_child().set_accel(
                    *Gtk.accelerator_parse(accelerator))
            item.connect("activate", lambda _item, run: run(), callback)
            menu.append(item)
        menu.attach_to_widget(self)
        menu.show_all()
        menu.popup_at_widget(
            self, Gdk.Gravity.SOUTH_WEST, Gdk.Gravity.NORTH_WEST)

    def choose_file(self) -> None:
        dialog = Gtk.FileChooserNative(
            title=self.dialog_label,
            transient_for=self.get_toplevel(),
            action=self.action,
            local_only=self.local_only
        )

        if self.file and self.file.get_path():
            dialog.set_file(self.file)

        response = dialog.run()
        gfile = dialog.get_file()
        dialog.destroy()

        if response != Gtk.ResponseType.ACCEPT or not gfile:
            return

        self.file = gfile
        self.file_selected_signal.emit(self.pane, self.file)
