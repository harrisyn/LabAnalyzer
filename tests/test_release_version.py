"""Automatic release numbering (packaging/next_version.py) and the updater's version compare."""

import importlib.util
from pathlib import Path

import pytest

from labsync.updater import is_newer, parse_version

_spec = importlib.util.spec_from_file_location(
    "next_version", Path(__file__).resolve().parents[1] / "packaging" / "next_version.py")
nv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nv)

REAL_TAGS = ["v1.0", "v1.0.1", "v2.1.0.0", "v2.2.0", "v2.2.1.7", "v3.0.0.1", "v3.0.0.6"]


def test_first_automatic_release_after_the_four_part_tags():
    assert nv.next_version(REAL_TAGS, "3.0.0") == "3.1.0"


@pytest.mark.parametrize("tags, expected", [
    (["v3.1.0"], "3.2.0"),
    (["v3.1.0", "v3.2.0", "v3.10.0", "v3.9.0"], "3.11.0"),  # numeric, not text order
    (["v3.4.2"], "3.5.0"),  # patch resets
    ([], "0.1.0"),
])
def test_always_a_minor_bump(tags, expected):
    assert nv.next_version(tags) == expected


def test_ignores_tags_that_are_not_plain_versions():
    assert nv.next_version(["v3.1.0", "v9.0.0-rc1", "nightly", "vx"], "0.0.0") == "3.2.0"


def test_version_file_starts_a_new_major_once():
    assert nv.next_version(REAL_TAGS + ["v3.5.0"], "4.0.0") == "4.0.0"
    assert nv.next_version(REAL_TAGS + ["v3.5.0", "v4.0.0"], "4.0.0") == "4.1.0"


def test_stale_version_file_never_goes_backwards():
    assert nv.next_version(["v3.5.0"], "3.2.0") == "3.6.0"


def test_reads_the_version_file(tmp_path):
    f = tmp_path / "_version.py"
    f.write_text('# note\n__version__ = "4.0.0"\n')
    assert nv.file_version(f) == "4.0.0"


@pytest.mark.parametrize("candidate, current, newer", [
    ("v3.1.0", "3.0.0.6", True),   # new scheme is an update for old four-part installs
    ("v3.2.0", "3.1.0", True),
    ("v3.10.0", "3.9.0", True),
    ("v3.1.0", "3.1.0", False),
    ("v3.1.0", "3.1.0.0", False),  # same version written two ways
    ("v3.0.0.6", "3.1.0", False),
    ("v3.1.0", "3.1.0-dev", False),
])
def test_update_check_compares_versions(candidate, current, newer):
    assert is_newer(candidate, current) is newer


def test_parse_version_pads_to_four():
    assert parse_version("3.1.0") == parse_version("3.1.0.0") == (3, 1, 0, 0)
