from pathlib import Path

import pytest

from labsync import app, credits

ROOT = Path(__file__).resolve().parents[1]


def test_version_flag_credits_the_author(capsys):
    with pytest.raises(SystemExit):
        app.main(["--version"])
    out = " ".join(capsys.readouterr().out.split())  # argparse wraps the line
    assert "Technote Consult" in out and "Harrison Hammond" in out and credits.CONTACT in out


def test_notice_and_license_match_credits():
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert credits.COPYRIGHT in notice and credits.AUTHOR in notice and credits.CONTACT in notice
    assert (ROOT / "LICENSE.md").read_text(encoding="utf-8").startswith("# PolyForm Noncommercial License 1.0.0")
