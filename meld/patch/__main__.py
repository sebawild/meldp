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

"""Say in the terminal what a patch would do, without changing anything

    python3 -m meld.patch FILE [FOLDER]

This is for trying out the code behind Meld's patch view without Meld.
"""

import argparse
import sys

from meld.patch.parser import PatchError
from meld.patch.session import PatchSession


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m meld.patch", description=(__doc__ or "").split("\n")[0])
    parser.add_argument("patch", help="patch file, or - for standard input")
    parser.add_argument("target", nargs="?", default=".",
                        help="folder or file that the patch is for")
    parser.add_argument("-p", "--strip", type=int)
    parser.add_argument("-R", "--reverse", action="store_true")
    args = parser.parse_args()
    if args.patch == "-":
        data = sys.stdin.buffer.read()
    else:
        with open(args.patch, "rb") as f:
            data = f.read()
    try:
        session = PatchSession(
            data, args.target, strip=args.strip, reverse=args.reverse)
    except PatchError as err:
        print(err, file=sys.stderr)
        return 2
    session.run_all()
    print(f"In {session.folder} (-p{session.location.strip}):")
    for note in session.notes:
        print(f"  Note: {note}")
    for change in session.changes:
        source = f" (from {change.source})" if change.source else ""
        reason = f": {change.reason}" if change.reason else ""
        print(f"  {change.status.value:11} {change.kind:7} "
              f"{change.path}{source}{reason}")
        for hunk in change.hunks:
            where = f"line {hunk.line}"
            shift = f", {hunk.shift:+d} lines" if hunk.shift else ""
            reason = f" ({hunk.reason})" if hunk.reason else ""
            print(f"      hunk {hunk.number}: {hunk.fit.value}, "
                  f"{where}{shift}{reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
