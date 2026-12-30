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

"""Find the files that a patch is about

`git apply` wants to be called for the right top-level folder, and `patch`
wants to be told how many folders to strip off the names in the patch. This
module tries the plausible combinations and takes the one for which most of
the patch fits. It considers the given folder, the folders above it up to
the top of the repository, and, if these don't have all of the files, any
folder below that has a file of the same name.

This only ever reads files.
"""

import os
import subprocess
import unicodedata
from dataclasses import dataclass
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

from meld.patch.applier import is_blob
from meld.patch.matcher import LineIndex, split_lines
from meld.patch.parser import FilePatch, PatchSet

#: Number of files that are checked for each possible location
SAMPLE_SIZE = 25
#: Most locations below the given folder that are tried
MAX_LOCATIONS_BELOW = 200
#: Most files that are listed when searching below the given folder
MAX_FILES = 200_000
#: Files that are larger than this don't get read to find a location
MAX_SIZE = 5_000_000


@dataclass(frozen=True)
class Location:
    """How the names in a patch correspond to files"""

    #: Folder that the names in the patch are relative to
    folder: str
    #: Number of leading folders to strip off the names in the patch
    strip: int

    def resolve(self, name: Optional[bytes]) -> Optional[str]:
        """Get the relative path of a file from its name in the patch

        Returns None if there's nothing left, or if the path would lead out
        of the folder or into Git's own files.
        """
        if name is None:
            return None
        parts = split_name(name)[self.strip:]
        if any(not part for part in parts):
            return None  # an absolute path
        parts = [part for part in parts if part != b"."]
        if not parts or b"\0" in name:
            return None
        if any(part == b".." or part.lower() == b".git" for part in parts):
            return None
        return self._existing_spelling(os.fsdecode(b"/".join(parts)))

    def _existing_spelling(self, path: str) -> str:
        """Cope with the two ways of writing umlauts in Unicode

        macOS uses the other one, so patches from there may have it, too.
        """
        if path.isascii() or os.path.lexists(os.path.join(self.folder, path)):
            return path
        for form in ("NFC", "NFD"):
            try:
                other = unicodedata.normalize(form, path)
            except ValueError:
                continue
            if os.path.lexists(os.path.join(self.folder, other)):
                return other
        return path

    def find(self, patch: FilePatch) -> Optional[str]:
        """Get the relative path of an existing file that a patch is about

        Patches made with plain diff often have a backup copy as the old
        file, such as main.tex.orig, so the shortest name is best.
        """
        paths = [self.resolve(name) for name in patch.names]
        existing = [
            path for path in paths
            if path and os.path.isfile(os.path.join(self.folder, path))]
        if patch.kind in ("rename", "copy") and paths[0] in existing:
            return paths[0]
        return min(
            existing, key=lambda p: (len(os.path.basename(p)), len(p)),
            default=None)


def split_name(name: bytes) -> List[bytes]:
    """Split a path like patch does: adjacent slashes count only once"""
    parts = name.split(b"/")
    return parts[:1] + [part for part in parts[1:] if part]


def find_repository(folder: str) -> Optional[str]:
    """Find the top-level folder of the Git repository that a folder is in"""
    folder = os.path.abspath(folder)
    while True:
        if os.path.exists(os.path.join(folder, ".git")):
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


class Locator:

    def __init__(self, patches: PatchSet, folder: str):
        self.folder = os.path.abspath(folder)
        self.repository = find_repository(self.folder)
        self.patches = [
            p for p in patches.files if p.names and not p.combined]
        self.usual_strip = self._guess_usual_strip()
        # A patch with several commits says how files look in between, too.
        # Only the first and the last mention of a file say how it looks
        # before and after applying the patch.
        first = _sample(_first_mentions(self.patches, self.usual_strip))
        last = _sample(_first_mentions(self.patches[::-1], self.usual_strip))
        self.samples = [first] if first == last[::-1] else [first, last]
        self.patches = first
        self._qualities: Dict[Tuple[int, str], float] = {}

    def _guess_usual_strip(self) -> int:
        """Say how many folders `patch -p` would have to strip off

        That's one for the a/ and b/ that Git adds, and one for the output
        of `diff -r old-folder new-folder`.
        """
        for patch in self.patches:
            if patch.has_prefix is not None:
                if not patch.has_prefix:
                    return 0
                continue
            old, new = patch.old_name, patch.new_name
            if not old or not new or b"/" not in old or b"/" not in new:
                return 0
            if old.split(b"/")[0] == new.split(b"/")[0]:
                return 0
        return 1

    def find_location(self, *, is_default: bool = False) -> Location:
        """Find the best location, or the most likely one if nothing fits

        :param is_default: Whether the user hasn't chosen the folder
        """
        if is_default and self.repository and all(
                p.kind == "add" and p.has_prefix is not None
                for p in self.patches):
            # There's nothing to compare to if all files are new, but Git
            # writes names as seen from the top of the repository
            return Location(self.repository, self.usual_strip)
        best = self._best(self._locations_here_and_above())
        if best is None or self._count_found(best) < len(self.patches):
            below = self._best(self._locations_below())
            if below and (
                    best is None or self._rank(below) > self._rank(best)):
                best = below
        return best or Location(self.folder, self.usual_strip)

    def _locations_here_and_above(self) -> Iterator[Location]:
        depth = max(
            (len(split_name(n)) for p in self.patches for n in p.names),
            default=1)
        for folder in self._folders_here_and_above():
            for strip in range(depth):
                yield Location(folder, strip)

    def _folders_here_and_above(self) -> List[str]:
        folders = [self.folder]
        home = os.path.expanduser("~")
        while folders[-1] != self.repository:
            parent = os.path.dirname(folders[-1])
            if parent == folders[-1]:
                break
            # Without a repository, there's no obvious point at which to stop
            if not self.repository and (
                    parent in (home, os.path.dirname(home), "/")):
                break
            folders.append(parent)
        return folders

    def _locations_below(self) -> Iterable[Location]:
        """Find locations by looking for files with the right name"""
        votes: Dict[Location, int] = {}
        by_name: Dict[str, List[str]] = {}
        wanted = {
            os.fsdecode(split_name(name)[-1])
            for patch in self.patches for name in patch.names}
        for path in self._list_files():
            name = os.path.basename(path)
            if name in wanted:
                by_name.setdefault(name, []).append(path)
        for patch in self.patches:
            for name in patch.names:
                parts = [os.fsdecode(part) for part in split_name(name)]
                for path in by_name.get(parts[-1], []):
                    existing = path.split("/")
                    common = 0
                    while (common < min(len(parts), len(existing)) and
                           parts[-1 - common] == existing[-1 - common]):
                        common += 1
                    location = Location(
                        "/".join(existing[:-common]) or "/",
                        len(parts) - common)
                    votes[location] = votes.get(location, 0) + 1
        ranked = sorted(votes, key=lambda loc: (-votes[loc], len(loc.folder)))
        return ranked[:MAX_LOCATIONS_BELOW]

    def _list_files(self) -> Iterator[str]:
        """List files below the folder, ignored ones excepted"""
        if self.repository:
            try:
                output = subprocess.run(
                    ["git", "ls-files", "-z", "--cached", "--others",
                     "--exclude-standard"],
                    cwd=self.folder, check=True, timeout=30,
                    stdin=subprocess.DEVNULL, capture_output=True).stdout
            except (OSError, subprocess.SubprocessError):
                pass
            else:
                for name in output.split(b"\0")[:MAX_FILES]:
                    if name:
                        yield os.path.join(self.folder, os.fsdecode(name))
                return
        count = 0
        for folder, folders, names in os.walk(self.folder):
            folders[:] = [f for f in folders if not f.startswith(".")]
            for name in names:
                yield os.path.join(folder, name)
                count += 1
            if count > MAX_FILES:
                return

    def _best(self, locations: Iterable[Location]) -> Optional[Location]:
        """Choose the best of several locations; the first one wins a tie"""
        best, best_rank = None, None
        for location in locations:
            rank = self._rank(location)
            if rank[0] > 0 and (best_rank is None or rank > best_rank):
                best, best_rank = location, rank
        return best

    def _rank(self, location: Location) -> Tuple[float, int, int]:
        """Say how good a location is: the larger, the better

        What counts most is how much of the patch fits. Among equals, prefer
        to strip as little as is usual: the more of a name matches, the less
        likely it's by accident. Then prefer the folder that the user asked
        for.
        """
        return max(self._rank_by(location, sample) for sample in self.samples)

    def _rank_by(
        self, location: Location, patches: List[FilePatch],
    ) -> Tuple[float, int, int]:
        total = 0.0
        inside = 0
        known: Set[str] = set()
        for patch in patches:
            path = location.find(patch)
            if path in known:
                # Different names in the patch can't mean the same file
                total -= 1.0
            elif path is not None:
                known.add(path)
                full = os.path.join(location.folder, path)
                quality = self._quality(patch, full)
                if patch.kind == "add":
                    # A new file that exists speaks against this location,
                    # unless it's because the patch has already been applied
                    total += 1.0 if quality == 1.0 else -0.1
                else:
                    total += 0.2 + 0.8 * quality
                inside += full.startswith(self.folder + os.sep)
            elif patch.kind == "add":
                path = location.resolve(patch.new_name)
                if path is None:
                    total -= 0.1
                elif location.strip == self.usual_strip and os.path.isdir(
                        os.path.join(location.folder, os.path.dirname(path))):
                    # The more folders of a new file exist, the better
                    total += 0.01 * (1 + path.count("/"))
        extra = location.strip - self.usual_strip
        return round(total, 6), -extra if extra >= 0 else -100, inside

    def _count_found(self, location: Location) -> int:
        return sum(
            1 for patch in self.patches
            if location.find(patch) or
            patch.kind == "add" and location.resolve(patch.new_name))

    def _quality(self, patch: FilePatch, path: str) -> float:
        """How much of a patch matches a file, from 0 to 1"""
        key = (patch.patch_line, os.path.realpath(path))
        if key not in self._qualities:
            self._qualities[key] = self._compute_quality(patch, path)
        return self._qualities[key]

    def _compute_quality(self, patch: FilePatch, path: str) -> float:
        try:
            if os.path.getsize(path) > MAX_SIZE:
                return 0.5
            with open(path, "rb") as f:
                content = f.read()
        except OSError:
            return 0.0
        if is_blob(content, patch.old_blob) or is_blob(content, patch.new_blob):
            # Exactly the version from before or after the patch
            return 1.0
        if patch.kind == "add":
            new = b"".join(text for hunk in patch.hunks for text in hunk.new)
            return float(bool(patch.hunks) and content == new)
        if not patch.hunks:
            return 0.5

        def strip(lines: Iterable[bytes]) -> List[bytes]:
            return [line.rstrip(b"\r\n") for line in lines]

        index = LineIndex(strip(split_lines(content)))
        known: Set[bytes] = set(index.lines)
        total = 0.0
        for hunk in patch.hunks:
            old, new = strip(hunk.old), strip(hunk.new)
            if index.find_block(old) or index.find_block(new):
                total += 1
            else:
                lines = [line for line in old if line.strip()]
                if lines:
                    total += 0.9 * sum(
                        line in known for line in lines) / len(lines)
        return total / len(patch.hunks)


def _first_mentions(patches: List[FilePatch], strip: int) -> List[FilePatch]:
    """Leave out what's about files that were mentioned before"""
    known: Set[Tuple[bytes, ...]] = set()
    first = []
    for patch in patches:
        names = {tuple(split_name(name)[strip:]) for name in patch.names}
        if not names & known:
            first.append(patch)
        known |= names
    return first


def _sample(patches: List[FilePatch]) -> List[FilePatch]:
    """Pick some patches, evenly spread"""
    if len(patches) <= SAMPLE_SIZE:
        return patches
    step = len(patches) / SAMPLE_SIZE
    return [patches[int(i * step)] for i in range(SAMPLE_SIZE)]
