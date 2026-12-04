"""`make demo-custody`'s logic, with the control plane replaced by a bundle — BC-06.

The live run needs the demo stack; these pin that the beat does what it says on screen: it picks
the approved payment, the change it makes is exactly one byte, and it ends 0 only when the
honest file verifies and the changed one is caught.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agentiam_core.custody import public_key_hex
from scripts import demo_custody
from tests.unit.test_custody import Story


def test_it_picks_the_newest_approved_payment_over_a_newer_plain_one() -> None:
    payments = [
        {"seq": 9, "outcome": "allow", "signed": True, "elevated": False},
        {"seq": 7, "outcome": "allow", "signed": True, "elevated": True},
        {"seq": 5, "outcome": "allow", "signed": True, "elevated": True},
    ]
    chosen = demo_custody.pick(payments)
    assert chosen is not None and chosen["seq"] == 7


def test_it_never_picks_an_unsigned_or_refused_payment() -> None:
    payments = [
        {"seq": 9, "outcome": "deny", "signed": True, "elevated": False},
        {"seq": 8, "outcome": "allow", "signed": False, "elevated": True},
    ]
    assert demo_custody.pick(payments) is None


def test_unsigned_records_are_counted_so_an_old_volume_is_named() -> None:
    """A demo volume older than migration 0014 holds unsigned records; the beat says so."""
    bundle = Story().bundle()
    assert demo_custody.unsigned_records(bundle) == 0
    bundle["records"][0] = bundle["records"][0] | {"key_id": None, "signature": None}
    assert demo_custody.unsigned_records(bundle) == 1


def test_the_change_is_one_byte_of_the_payments_own_record() -> None:
    bundle = Story().bundle()
    honest, changed, note = demo_custody.change_one_byte(bundle)
    assert len(honest) == len(changed)
    assert sum(a != b for a, b in zip(honest.encode(), changed.encode(), strict=True)) == 1
    assert json.loads(honest) == bundle  # the caller's bundle is left as it was
    assert "seq 6" in note


def test_the_beat_ends_0_with_the_honest_file_verified_and_the_change_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    story = Story()
    bundle = story.bundle()
    subject = bundle["subject"]["decision_id"]
    key = tmp_path / "audit_public_key.hex"
    key.write_text(public_key_hex(story.audit_key.public_key()), encoding="utf-8")

    def fetch(_base: str, path: str) -> Any:
        if path.startswith("/v1/custody/payments"):
            return [
                {
                    "seq": 6,
                    "decision_id": subject,
                    "agent_id": "agt-settlement",
                    "outcome": "allow",
                    "signed": True,
                    "elevated": True,
                }
            ]
        assert path == f"/v1/custody/{subject}"
        return json.loads(json.dumps(bundle))

    monkeypatch.setattr(demo_custody, "_fetch", fetch)
    code = demo_custody.main(["--key", str(key), "--out", str(tmp_path / "out"), "--no-color"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "approved by a person" in out
    assert "VERIFIED: all" in out
    assert "✗ record-signature · seq 6" in out
    assert "the PEP signature by pep_2" in out
