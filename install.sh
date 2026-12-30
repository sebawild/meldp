#!/bin/sh
# Set up this version of Meld as the command "meldp", for the current user and
# next to any other Meld. It keeps running from this folder, so there's nothing
# to build, and changes to this folder take effect right away.
#
#     ./install.sh             set it up
#     ./install.sh --remove    undo that
#
# This creates only the files listed below. It neither needs nor wants root.
set -eu

here=$(cd "$(dirname "$0")" && pwd -P)
data=${XDG_DATA_HOME:-$HOME/.local/share}
bin=$HOME/.local/bin
id=local.MeldPatch

launcher=$bin/meldp
desktop=$data/applications/$id.desktop
opener=$data/applications/$id.OpenPatch.desktop
manual=$data/man/man1/meldp.1
mark="made by install.sh in $here"

for file in "$launcher" "$desktop" "$opener" "$manual"; do
    if [ -e "$file" ] && ! grep -q "made by install.sh in " "$file"; then
        echo "$file already exists, and it isn't from here." >&2
        echo "Please move it away first." >&2
        exit 1
    fi
done

if [ "${1:-}" = --remove ]; then
    rm -f "$launcher" "$desktop" "$opener" "$manual"
    echo "Removed. This folder isn't needed any more, either:"
    echo "  $here"
    exit
elif [ $# -gt 0 ]; then
    sed -n '2,/^set -eu/s/^# \{0,1\}//p' "$0"
    exit 2
fi

# Prefer the system's Python, because that's the one with bindings for GTK
python=
for candidate in /usr/bin/python3 \
        /usr/bin/python3.[0-9] /usr/bin/python3.[0-9][0-9] \
        "$(command -v python3 || true)"; do
    if [ -x "$candidate" ] && "$candidate" - <<'PYTHON' 2>/dev/null
import sys
import cairo, gi
gi.require_version("Gtk", "3.0")
gi.require_version("GtkSource", "4")
gi.require_foreign("cairo")
from gi.repository import GLib, GtkSource
sys.exit(sys.version_info < (3, 10))
PYTHON
    then
        python=$candidate
        break
    fi
done
# Debian and Ubuntu always have glib-compile-schemas in a folder of its own, but
# only some systems have it in the PATH
for folder in /usr/lib/*/glib-2.0; do
    PATH=$PATH:$folder
done
missing=
[ -n "$python" ] || missing="Python 3.10 or later with GTK 3 and GtkSourceView 4"
for tool in patch glib-compile-schemas; do
    command -v $tool > /dev/null || missing="${missing:+$missing, }$tool"
done
if [ -n "$missing" ]; then
    cat >&2 <<END
Missing: $missing

This is what a regular Meld needs, too, plus "patch":
  Debian, Ubuntu:  sudo apt install python3-gi-cairo gir1.2-gtksource-4 libglib2.0-bin patch
  Fedora:          sudo dnf install python3-gobject gtksourceview4 patch
  Arch:            sudo pacman -S python-gobject python-cairo gtksourceview4 patch
END
    exit 1
fi

glib-compile-schemas "$here/data"

quoted=$(printf '%s' "$here" | sed "s/'/'\\\\''/g")
mkdir -p "$bin" "$data/applications" "$data/man/man1"
cat > "$launcher" <<END
#!/bin/sh
# $mark
exec $python '$quoted/bin/meldp' "\$@"
END
chmod +x "$launcher"

icon=$here/data/icons/hicolor/scalable/apps/$id.svg
command=$(printf '%s' "$launcher" | sed 's/[\\"`$]/\\&/g; s/%/%%/g')
cat > "$desktop" <<END
[Desktop Entry]
# $mark
Type=Application
Name=Meld Patch
GenericName=Diff Viewer
Comment=Compare and merge your files, and apply patches
Keywords=diff;merge;patch;
Exec="$command" %F
Icon=$icon
Terminal=false
StartupNotify=true
StartupWMClass=$id
Categories=GTK;Development;
Actions=blank;

[Desktop Action blank]
Name=New Blank Comparison
Exec="$command" --blank
END
cat > "$opener" <<END
[Desktop Entry]
# $mark
Type=Application
Name=Meld Patch (show what a patch changes)
Exec="$command" --patch %f
Icon=$icon
Terminal=false
StartupNotify=true
StartupWMClass=$id
MimeType=text/x-patch;text/x-diff;
NoDisplay=true
END
{
    echo ".\\\" $mark"
    sed 's/\\fBmeld\\f/\\fBmeldp\\f/g; s/^\.TH MELD/.TH MELDP/' "$here/data/meld.1"
} > "$manual"
if command -v update-desktop-database > /dev/null; then
    update-desktop-database -q "$data/applications" || true
fi

echo "Done. The command is \"meldp\", for example:"
echo "  meldp --patch some.patch"
case ":$PATH:" in
    *":$bin:"*) ;;
    *) echo "$bin isn't in your PATH yet. It normally is after logging in again." ;;
esac
