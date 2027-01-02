# meldp

This is [Meld](https://meld.app) 3.24.1 with a view for patches, patches from
folders and from changes in Git, merges that start with everything in place
that isn't a conflict, changes that can be taken apart, a filter for files that
exist on one side only, quicker blank comparisons, and safer ways to write
files. The command is `meldp`. It lives next to a regular Meld, which it doesn't
touch.

## Setup

    sudo apt install meld git
    git clone -b patch-mode https://github.com/sebawild/meldp
    meldp/install.sh            # for the current user, no root needed

There's nothing to build: the program runs from this folder, so keep it.
Ubuntu's Meld brings everything that it needs; on other systems, the script
says what's missing. Both versions share their settings, such as fonts and
filters.

To get the latest version, use `git pull` in this folder. To undo the setup,
use `./install.sh --remove`.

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

### From the clipboard

Copy a patch, and press **Ctrl+Shift+V** where the file is open. You get the file
with the patch next to your own one, and take over what you like: Alt+Down,
Alt+Right, Ctrl+S. Until then, nothing changes. An empty window (`meldp`) asks for
the file first. *Paste Patch* is also in the menu of the button next to a file's
name, and if you paste a patch into an empty pane with Ctrl+V, Meld offers to show
what it does to the other side.

Two equations above the panes show what you see:

    runs.tex + patch = new version       (the patch isn't in your file yet)
    old version + patch = runs.tex       (it is, and you could take it out)

Meld finds out which one it is. Click on the other one to see that. This also works
after taking over a part of the patch.

* The name of the file in the patch doesn't matter, and there doesn't need to be
  any: lines starting with `@@` are enough. If a patch is for several files, Meld
  picks the one that fits. *Show All* opens the list with the others.
* If the other pane isn't empty, the patch opens in a new tab. With unsaved
  changes, Meld asks whether to save these first.
* In folder comparisons and in the Git view, Ctrl+Shift+V or the button *Paste
  Patch* opens the list of all files in the patch, and how it fits that folder.

## Making patches

*Save as Patch…* is a button in file comparisons, folder comparisons and the
view for changes in Git. A patch works in one direction, and an equation shows
which one it is. Click on the one that you need:

    repository + patch = working copy       (makes your changes)
    repository = working copy + patch       (undoes your changes)

In Git, it starts with the patch that makes your changes, no matter which
version is on the left. Otherwise, it starts with left + patch = right.

* A patch for folders has everything that the list shows. If you've selected
  several files, or use the context menu, it starts with just those.
* New files, deleted files and binary files are included. In the Git view, that
  goes for files that Git doesn't know yet as well, if the list shows them
  (*Version Filters*, *Unversioned*). If something with changes is left out,
  there's a note.
* A patch for a file has the text on the screen, saved or not. For folders, it's
  what is saved.
* Before you get to see a patch, Meld applies it to a copy and compares the
  result. Both `git apply` and `patch -p1` can use it, but only the former for
  binary files.

## Merging

    git config --global merge.tool meld
    git config --global mergetool.meld.path ~/.local/bin/meldp

Then `git mergetool` starts with everything in place that Git can merge by
itself, and only the conflicts are left for you. They are red, with the text
from before both changes in the middle.

* Ctrl+K goes to the next conflict.
* Alt+Right takes the left version, Alt+Left takes the right one.
* To keep both, take one, and then add the other one below it: Alt+; for the
  right version, Alt+' for the left one. With the mouse, that's Ctrl+click on
  its arrow.
* To take just a part of a version, select it first. The text that it's going to
  replace turns orange. Such a conflict stays red, as there's probably more to do,
  until you press **Alt+D** to mark it as done.
* Or edit the text in the middle.

Alt+D is also for conflicts where the text from before both changes should stay.
Ctrl+Z takes it back.

What counts as a conflict is up to Git, and that includes changes to lines next
to each other. The message at the top tells how many conflicts are left. If you
save before you've decided on all of them, Meld asks first, because Git takes a
saved file for a finished one.

It works the same way when you open a file with conflicts from the version
control view. If you've already started to edit the file, you get your own
version in the middle instead.

## Parts of a change

An orange box shows which change is next. There are two ways to copy just a part
of it.

**Select it.** With selected text, Alt+Left and Alt+Right copy just that, whether
it's half a sentence or several pages with many changes. Meld looks for the
counterpart, and marks it in orange right away; what has really changed has a
deeper color there, and a line below it in the selection. If that isn't the right
counterpart, select something there, too. Lines that have none are added, and
don't replace anything. Ctrl+A is for the whole file. In comparisons of three
files and in merges, you can select text in any of them.

**Split the change.** This is for going through two files change by change,
without stopping for the mouse:

* **Alt+S** splits the current change, and goes to the first part. Repeat this
  for smaller ones: fewer lines, blocks within a line, single words. New lines
  are cut in half, rather between two paragraphs or before an `\item` if there's
  one nearby. In changed lines, versions of the same line stay together. If the
  cursor is further down in the change, it's split right there.
* **Alt+W** goes right to the blocks within the lines, and to words when it's
  pressed again. A block is a change like the one from `($G$, $e$)` to
  `$(G,e)$`, with the bits that are the same in between. Two halves of a pair of
  brackets, `$`, or `**` in the same line are also in the same block, so that TeX
  and Markdown still work after copying it.
* **Alt+Shift+S** goes one step back.

Everything else works as always: Alt+Down and Alt+Up go to the next and the
previous part, Alt+Left and Alt+Right copy it. Alt+Page Down and Alt+Page Up move
the cursor to the other side, to the same part. Other changes stay as they are,
and undo also brings back the parts.

## Staging

A comparison with Git has a bar at the top with the two versions that it shows:

* *All Changes*: from the last commit to your file, as always
* *Not Staged*: from the staging area to your file
* *Staged*: from the last commit to the staging area

Switching changes all tabs with files from the same repository, and new tabs open
like the others. If that replaces texts with unsaved changes, there's one question
for all of them.

To choose what goes into the next commit, switch to *Not Staged* with Alt+G,
copy changes to the left with Alt+Left, and save with Ctrl+S. Ctrl+S saves the
staged version here, even though the cursor is still in your file. Saving it
only changes the staging area, and never your file. Everything in *Parts of a
change* works here, too, so unlike in `git add -p`, it's possible to stage some
words of a line. You can even edit the staged version.

To take something back, go to *Staged*, and copy it from the last commit to the
staged version. If you take back all of a new file, it's unversioned again.

*Commit…* commits what's staged, and nothing else. If there are unsaved staged
versions in other tabs, it offers to save these first. In the view of a repository,
*Stage Changes* opens the selected files like this, or all changed files in a
folder. *Commit…* there asks if you mean what's staged or the selected files as
they are now.

If you use Git in a terminal at the same time, the comparison is up to date when
you're back in the window. If you have unsaved changes to the staged version by
then, it's your decision which one to keep.

This doesn't work for files with conflicts, for symbolic links, and for files
that go through a filter such as Git LFS. They open as before.

### What a pane shows

An icon next to the name says what the text below it is, and the tooltip has the
details:

* a page: a file
* a dot on a line: a version from the repository, also in `git difftool`
* a page with a green check mark: the staging area. The bar above the pane is
  green, too.
* a page with a plus or minus: a file with a patch applied or taken back
* a page with dots: what a patch expects to find
* branches: the two versions of a merge, and the result
* a dashed page: text that isn't in any file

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
In the dark, changed words stand out from the rest of their line much more than
in regular Meld, whichever dark color scheme you've chosen in the preferences.
File names in lists and the arrows for copying changes are easier to see, too.
If your desktop doesn't tell programs like Meld about its dark mode, there's
*Prefer dark theme* in the preferences.

## Changed words

In changed lines, Meld marks the letters that differ: "hree" and "wo" if "three"
has become "two". With *Mark whole words, not only the letters that differ* in
the preferences, it's always the whole word. A TeX command such as `\cref` is a
word, too. Open comparisons switch right away.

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
* If the output of a merge already has something in it that Git hasn't written,
  it goes to the trash before the result replaces it.
* If someone else changes a file, *Reload* stays at the same place: the cursor,
  what's on the screen, and synchronization points remain at their lines, even if
  there are new ones above. Undo still works for the other file.
* A file that couldn't be loaded completely can't be saved under its name.
  Regular Meld truncates it.
* If a file is loaded again before the first time is done, you get the last
  version. In regular Meld, both texts end up in the same pane.
* With synchronization points, the comparison is always up to date. Regular Meld
  doesn't update it after an edit, so that the next Alt+Right may overwrite
  other lines than the ones it shows.
* The staging area only changes when you save the staged version. If someone else
  has staged something in the meantime, meldp asks first. What it shows after
  saving is what Git really has.
* *Revert* during `git mergetool` doesn't lose the merge any more. In regular
  Meld, the result then ends up in a temporary file.

If the power fails while a patch is being applied to several files, some of
them may be new and others old. Each one is complete, and the old versions are
in the trash. There may be leftovers called `.something.new`, which you can
delete. Files that only Gio can open, such as `sftp://`, are still saved in
the old way.

## Git

For `git mergetool`, see *Merging* above. Similarly, this makes
`git difftool -t meld` use this version:

    git config --global difftool.meld.path ~/.local/bin/meldp

Without these settings, Git uses the regular Meld again.

## The changes

    git log --reverse --stat origin/meld-3-24..

lists them in an order that's meant for reading. The branch `meld-3-24` is
Meld as it is. What's new is mostly in new files. The code for patches in
`meld/patch/` doesn't need GTK, and can be tried out without the interface:

    python3 -m meld.patch fix.patch some/folder

To run the tests, use `python3 -m pytest test`. To bring in changes from a newer
version of Meld 3.24:

    git pull --no-rebase https://gitlab.gnome.org/GNOME/meld.git meld-3-24
