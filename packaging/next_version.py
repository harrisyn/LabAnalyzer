"""Work out the version of the next automatic release.

Every release is a minor bump of the highest release tag: v3.0.0.6 -> 3.1.0, v3.1.0 -> 3.2.0.
The patch number always goes back to 0 and the result is always three numbers.

src/labsync/_version.py is a floor: when it holds a higher version than the bump would give
(for example someone sets it to 4.0.0 for a major release), that version is used instead.

Usage (from the release workflow):
    git tag --list 'v*' | python packaging/next_version.py src/labsync/_version.py
prints the next version, e.g. ``3.1.0``. Tags that are not plain dotted numbers are ignored.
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
        major, minor = max(versions)[:2]
        bumped = (major, minor + 1, 0, 0)
    else:
        bumped = (0, 1, 0, 0)
    floor_v = parse(floor) or (0, 0, 0, 0)
    if versions and floor_v <= max(versions):
        floor_v = (0, 0, 0, 0)  # the file is stale; never go back to an old number
    best = max(bumped, floor_v)
    return ".".join(str(n) for n in best[:3])


def main(argv: list[str]) -> int:
    floor = file_version(Path(argv[1])) if len(argv) > 1 else "0.0.0"
    tags = [line.strip() for line in sys.stdin if line.strip()]
    print(next_version(tags, floor))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
