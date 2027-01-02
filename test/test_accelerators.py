import os
from xml.etree import ElementTree

from gi.repository import Gtk

from meld.accelerators import VIEW_ACCELERATORS


def test_accelerator_parse():
    for accel_strings in VIEW_ACCELERATORS.values():
        if isinstance(accel_strings, str):
            accel_strings = [accel_strings]

        for accel_string in accel_strings:
            key, mods = Gtk.accelerator_parse(accel_string)
            assert key


def test_accelerator_duplication():
    accels = set()

    allowed_duplicates = {
        # Allowed because they're different copy actions across views
        Gtk.accelerator_parse("<Alt>Left"),
        Gtk.accelerator_parse("<Alt>Right"),
        # Allowed because they activate different popovers across views
        Gtk.accelerator_parse("F8"),
        # Allowed because they're different panel show/hide across views
        Gtk.accelerator_parse("F9"),
    }

    for accel_strings in VIEW_ACCELERATORS.values():
        if isinstance(accel_strings, str):
            accel_strings = [accel_strings]

        for accel_string in accel_strings:
            accel = Gtk.accelerator_parse(accel_string)

            if accel not in allowed_duplicates:
                assert (
                    accel not in accels
                ), f"Duplicate accelerator {accel_string}"
            accels.add(accel)


def test_all_accelerators_are_in_the_help():
    """A shortcut that nobody knows about isn't of much use"""
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "meld", "resources", "gtk", "help-overlay.ui")
    actions, accels = set(), set()
    for prop in ElementTree.parse(path).iter("property"):
        if prop.get("name") == "action-name":
            actions.add(prop.text)
        elif prop.get("name") == "accelerator":
            accels.add(Gtk.accelerator_parse(prop.text))

    missing = []
    for name, strings in VIEW_ACCELERATORS.items():
        if isinstance(strings, str):
            strings = [strings]
        keys = {Gtk.accelerator_parse(string) for string in strings}
        if name not in actions and not keys & accels:
            missing.append(name)
    assert not missing
    assert actions - {"app.help", "app.preferences", "app.quit"} <= set(
        VIEW_ACCELERATORS)
