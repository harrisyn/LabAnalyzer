"""Work out the version of the next automatic release.

Every release is the smallest possible bump: the fourth number of the highest release tag
goes up by one (v3.0.0.6 -> 3.0.0.7 -> 3.0.0.8). The result is always four numbers; a
three-number tag counts as having a 0 at the end (v3.1.0 -> 3.1.0.1).

src/labsync/_version.py is a floor: when it holds a higher version than the bump would give
(for example someone sets it to 3.1.0.0 or 4.0.0.0 for a bigger step), that version is used.

Usage (from the release workflow):
    git tag --list 'v*' | python packaging/next_version.py src/labsync/_version.py
prints the next version, e.g. ``3.0.0.7``. Tags that are not plain dotted numbers are ignored.
Standard library only, so it runs before anything is installed.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_TAG = re.compile(r"^v?(\d+(?:\.\d+){1,3})$")


def parse(v: str) -> tuple[int, ...] | None:
    m = _TAG.match(v.strip())
    if not m:
        return None
    nums = [int(n) for n in m.group(1).split(".")]
    return tuple(nums + [0] * (4 - len(nums)))


def file_version(path: Path) -> str:
    m = re.search(r"__version__\s*=\s*[\"']([^\"']+)[\"']", path.read_text(encoding="utf-8"))
    return m.group(1) if m else "0.0.0"


def next_version(tags: list[str], floor: str = "0.0.0") -> str:
    versions = [p for p in (parse(t) for t in tags) if p]
    if versions:
        a, b, c, d = max(versions)
        bumped = (a, b, c, d + 1)
    else:
        bumped = (0, 0, 0, 1)
    floor_v = parse(floor) or (0, 0, 0, 0)
    if versions and floor_v <= max(versions):
        floor_v = (0, 0, 0, 0)  # the file is stale; never go back to an old number
    best = max(bumped, floor_v)
    return ".".join(str(n) for n in best)


def main(argv: list[str]) -> int:
    floor = file_version(Path(argv[1])) if len(argv) > 1 else "0.0.0"
    tags = [line.strip() for line in sys.stdin if line.strip()]
    print(next_version(tags, floor))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
