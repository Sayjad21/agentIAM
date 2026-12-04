"""The auditor's command — `scripts/verify_custody.py`, spec 12 §7, BC-06.

It must answer from two files, name what a changed byte broke, and never reach for a
database: these hold it to each.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentiam_core.custody import public_key_hex
from scripts import verify_custody
from tests.unit.test_custody import Story


@pytest.fixture
def files(tmp_path: Path) -> tuple[Story, Path, Path]:
    story = Story()
    bundle = tmp_path / "custody.json"
    bundle.write_text(json.dumps(story.bundle()), encoding="utf-8")
    key = tmp_path / "audit_public_key.hex"
    key.write_text(public_key_hex(story.audit_key.public_key()), encoding="utf-8")
    return story, bundle, key


def test_an_honest_bundle_verifies_and_reads_as_a_chain_from_a_person(
    files: tuple[Story, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, bundle, key = files
    assert verify_custody.main([str(bundle), "--key", str(key), "--no-color"]) == 0
    out = capsys.readouterr().out
    assert "VERIFIED: all" in out
    assert "kc:rahim  (principal)" in out
    assert "└─mandate→ agt-payer" in out
    assert "└─delegated→ agt-settlement" in out
    assert "approved by kc:cfo ✓" in out
    assert "◀ this payment" in out


def test_one_changed_byte_exits_1_and_names_the_signature(
    files: tuple[Story, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, bundle, key = files
    text = bundle.read_text(encoding="utf-8")
    bundle.write_text(text.replace('"25000"', '"95000"', 1), encoding="utf-8")
    assert verify_custody.main([str(bundle), "--key", str(key), "--no-color"]) == 1
    out = capsys.readouterr().out
    assert "FAILED:" in out
    assert "✗ record-signature · seq 1" in out
    assert "the PEP signature by pep_1" in out


def test_the_wrong_key_fails_everything_the_audit_service_signed(
    files: tuple[Story, Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    _, bundle, _ = files
    other = tmp_path / "other.hex"
    other.write_text(public_key_hex(Ed25519PrivateKey.generate().public_key()), encoding="utf-8")
    assert verify_custody.main([str(bundle), "--key", str(other), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"]
    assert any(c["kind"] == "manifest" and not c["ok"] for c in result["checks"])


@pytest.mark.parametrize(
    ("bundle_text", "key_text"),
    [("not json", None), ('{"format": "other"}', None), (None, "zz"), (None, "ab" * 31)],
    ids=["not JSON", "not a bundle", "key not hex", "key the wrong length"],
)
def test_an_unreadable_input_exits_2(
    files: tuple[Story, Path, Path], bundle_text: str | None, key_text: str | None
) -> None:
    _, bundle, key = files
    if bundle_text is not None:
        bundle.write_text(bundle_text, encoding="utf-8")
    if key_text is not None:
        key.write_text(key_text, encoding="utf-8")
    assert verify_custody.main([str(bundle), "--key", str(key)]) == 2


def test_it_loads_no_database_driver_and_no_control_plane_code() -> None:
    """The CLI's promise of no database is a property of its import graph: checked there."""
    probe = (
        "import sys, scripts.verify_custody; "
        "print(sorted(m for m in sys.modules if m.split('.')[0] in "
        "{'sqlalchemy', 'asyncpg', 'psycopg', 'agentiam_controlplane', 'redis', 'httpx'}))"
    )
    found = subprocess.run(  # noqa: S603 - our own interpreter and a literal probe
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert found.stdout.strip() == "[]"
