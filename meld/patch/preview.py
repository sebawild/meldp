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

"""Temporary files with what a patch makes of a file"""

import atexit
import os
import shutil
import tempfile
from typing import List

_temp_dirs: List[str] = []


@atexit.register
def _remove_temp_dirs() -> None:
    for folder in _temp_dirs:
        # These are the folders that we made ourselves with mkdtemp(), and
        # rmtree() doesn't follow symbolic links
        shutil.rmtree(folder, ignore_errors=True)


def write_preview(folder: str, name: str, content: bytes) -> str:
    """Write some version of a file that can only be read

    :param folder: A name for the folder that it's in
    """
    if not _temp_dirs:
        _temp_dirs.append(tempfile.mkdtemp(prefix="meld-patch-"))
    # Comparisons that are still open need their files to stay as they are, so
    # there's a new folder each time
    parent = tempfile.mkdtemp(dir=_temp_dirs[0])
    path = os.path.join(parent, folder, os.path.basename(name))
    os.mkdir(os.path.dirname(path))
    with open(path, "wb") as f:
        f.write(content)
    os.chmod(path, 0o444)
    return path
