# Meld Patch

This is [Meld](https://meld.app) 3.24.1 with a view for patches, a filter for
files that exist on one side only, quicker blank comparisons, and safer ways
to write files. The command is `meldp`. It lives next to a regular Meld, which
it doesn't touch.

## Setup

    ./install.sh            # for the current user, no root needed
    ./install.sh --remove   # undo that

There's nothing to build: Meld runs from this folder, so keep it. If you have
Ubuntu's Meld, then you already have everything that it needs; otherwise, the
script says what's missing. Both versions share their settings, such as fonts
and filters.

## Patches

    meldp --patch fix.patch                 # for the current folder
    meldp --patch fix.patch some/folder     # or for some other folder or file
    git show some-branch | meldp --patch -
    meldp --patch fix.patch -R              # take it back out

There's also *Patch* under *New comparison* (Ctrl+N), and *Open With* for
patches in the file manager.

The folder doesn't have to be the one that the patch was made for. Meld looks
in the given folder, above it up to the top of the repository, and below it,
and goes by what the files contain. The bar at the top shows what it has
found, and lets you choose something else.

No file changes just by looking. From the list, you can

* open a file (Return) and copy changes over one by one, as in any other
  comparison: Alt+Down for the next change, Alt+Right to take it, Ctrl+S;
* apply the patch to all files that it fits (Ctrl+Return), or to the selected
  ones (Alt+Right), and undo that (Ctrl+Z).

If your version of a file is so different that it takes a decision, there are
three panes: what the patch expects, what it makes of that, and your file.
Applying the patch leaves such files alone.

Only unified diffs work, which is what Git and `diff -u` write. Changes to
symbolic links and submodules and the combined diffs of merge commits are
listed, but you have to apply them yourself.

## Folders

*File Filters* (F8) has two new entries, *Only on the Left* and *Only on the
Right*. To compare a big repository to a few changed files, switch off the
first one, or start with

    meldp --hide-only-left repository/ changes/

Then you still see files that are new in `changes/`. Folders that are only on
the left don't even get scanned. The top row tells how much is hidden.

## Blank comparisons

Ctrl+Shift+N, or `meldp --blank`: paste, copy the other text, paste.

## Dark mode

Meld follows the theme of your desktop, also if that changes while it's open.
File names in lists and the arrows for copying changes are easier to see in
the dark than in regular Meld. If your desktop doesn't tell programs like Meld
about its dark mode, there's *Prefer dark theme* in the preferences.

## Safety

* Applying a patch only writes a file if GNU patch and an independent check
  agree on the result. Either all files change or none, and nothing changes
  if a file isn't what you have seen in the preview.
* Whatever gets overwritten or deleted that way goes to the trash first. The
  same is now true for copying in folder comparisons, and for *Revert* in the
  version control view, which also asks first.
* Saving keeps the old version until the new one has reached the disk, also
  if the file is a symbolic link. Only lines that you've edited change: line
  endings and a missing newline at the end stay as they are.
* Meld compares contents before overwriting a file, so it notices if someone
  else has changed it, also on network drives and in `git mergetool`.
* A file that couldn't be loaded completely can't be saved under its name.
  Regular Meld truncates it.
* *Revert* during `git mergetool` doesn't lose the merge any more. In regular
  Meld, the result then ends up in a temporary file.

If the power fails while a patch is being applied to several files, some of
them may be new and others old. Each one is complete, and the old versions are
in the trash. There may be leftovers called `.something.new`, which you can
delete. Files that only Gio can open, such as `sftp://`, are still saved in
the old way.

## Git

    git config --global mergetool.meld.path ~/.local/bin/meldp
    git config --global difftool.meld.path ~/.local/bin/meldp

makes `git mergetool -t meld` and `git difftool -t meld` use this version.
Without these settings, they use the regular one again.

## The changes

    git log --reverse --stat origin/meld-3-24..

lists them in an order that's meant for reading. What's new is mostly in new
files. The code for patches in `meld/patch/` doesn't need GTK, and can be
tried out without the interface:

    python3 -m meld.patch fix.patch some/folder

To run the tests, use `python3 -m pytest test`. To put these commits on top of
a newer version of Meld 3.24:

    git pull --rebase origin meld-3-24
