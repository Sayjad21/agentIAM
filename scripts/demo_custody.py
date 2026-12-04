"""Export a payment's custody, verify it as an auditor would, then change one byte — BC-06.

The demo beat for spec 12, against the running demo stack:

1. Pick the payment: the newest one made with an approval's elevated token (the payment a
   person signed off), else the newest allowed payment, or `--decision`.
2. Export its custody bundle from the control plane (`GET /v1/custody/{id}`), which seals the
   chain first, and write it to a file.
3. Verify that file with `scripts/verify_custody.py`'s own code, using only the audit public key
   the deployment published (`/secrets/audit_public_key.hex`): no database, no network.
4. Change **one byte** of the file, the first digit of the payment's recorded budget, and verify
   again. The verifier names the PEP signature that no longer holds, and the login whose key it
   was.

Exit 0 when step 3 verified and step 4 failed, which is the beat working. Exit 1 otherwise.
Run after `make demo-seed`, and after approving the held payment if the custody of an approved
payment is what should be shown.

The published key is copied into `--out` beside the two bundles, so the folder is everything an
auditor needs. `make demo-custody` mounts the host's `custody-demo/` there, at the same relative
path, so the commands printed here also work on the host, with no container and no database.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_CONTROL_PLANE: Final = os.environ.get("AGENTIAM_CONTROL_PLANE_URL", "http://localhost:8000")
DEFAULT_KEY: Final = Path(
    os.environ.get("AGENTIAM_AUDIT_PUBLIC_KEY", "/secrets/audit_public_key.hex")
)


def pick(payments: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest elevated ALLOW payment, else the newest ALLOW one, else `None`."""
    allowed = [p for p in payments if p.get("outcome") == "allow" and p.get("signed")]
    elevated = [p for p in allowed if p.get("elevated")]
    candidates = elevated or allowed
    return candidates[0] if candidates else None


def change_one_byte(bundle: dict[str, Any]) -> tuple[str, str, str]:
    """Rewrite the first digit of the subject payment's `budget_before.spend_bdt`.

    Returns the original text, the changed text, and a one-line description of the change.
    The two texts are the same length and differ in exactly one byte; `main` checks that.

    Raises:
        LookupError: The subject record is not in the bundle.
    """
    text = json.dumps(bundle, indent=2, ensure_ascii=False)
    subject = str(bundle["subject"]["decision_id"])
    record = next(
        (r for r in bundle["records"] if str(r["record"].get("decision_id")) == subject), None
    )
    if record is None:
        raise LookupError(f"the bundle does not hold its own subject {subject}")
    before = str(record["record"]["budget_before"]["spend_bdt"])
    first = before[0]
    after = ("9" if first != "9" else "8") + before[1:]
    record["record"]["budget_before"]["spend_bdt"] = after
    changed = json.dumps(bundle, indent=2, ensure_ascii=False)
    record["record"]["budget_before"]["spend_bdt"] = before
    note = (
        f"seq {record['seq']}: budget_before.spend_bdt {before} → {after} "
        f"(one byte: {first!r} → {after[0]!r})"
    )
    return text, changed, note


def _fetch(control_plane: str, path: str) -> Any:  # noqa: ANN401 - JSON
    import httpx

    response = httpx.get(f"{control_plane}{path}", timeout=30)
    response.raise_for_status()
    return response.json()


def build_parser() -> argparse.ArgumentParser:
    """The demo's options."""
    parser = argparse.ArgumentParser(
        prog="demo_custody",
        description="Export a payment's custody, verify it offline, change one byte (BC-06).",
    )
    parser.add_argument("--control-plane-url", default=DEFAULT_CONTROL_PLANE)
    parser.add_argument(
        "--key", type=Path, default=DEFAULT_KEY, help="The published audit_public_key.hex"
    )
    parser.add_argument("--decision", help="The payment's decision id (default: pick one)")
    parser.add_argument("--out", type=Path, default=Path("custody-demo"))
    parser.add_argument("--no-color", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the beat. Returns 0 when the honest file verifies and the changed one does not."""
    from scripts import verify_custody

    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    base = args.control_plane_url.rstrip("/")

    decision = args.decision
    if decision is None:
        chosen = pick(_fetch(base, "/v1/custody/payments?limit=200"))
        if chosen is None:
            print("No signed, allowed payment in the chain yet. Run `make demo-seed` first.")
            return 1
        decision = chosen["decision_id"]
        kind = "approved by a person" if chosen.get("elevated") else "within its ceiling"
        print(f"1. The payment: #{chosen['seq']} by {chosen['agent_id']}, {kind}.")
    else:
        print(f"1. The payment: decision {decision}.")

    bundle = _fetch(base, f"/v1/custody/{decision}")
    args.out.mkdir(parents=True, exist_ok=True)
    key = args.out / "audit_public_key.hex"
    if args.key.resolve() != key.resolve():
        shutil.copyfile(args.key, key)
    honest_path = args.out / f"custody-{decision[:8]}.json"
    honest, changed, note = change_one_byte(bundle)
    honest_path.write_text(honest, encoding="utf-8")
    print(
        f"2. Exported its custody: {honest_path} ({len(bundle['records'])} records, "
        f"{len(bundle['approvals'])} approval(s), {len(bundle['checkpoints'])} checkpoint(s))."
    )

    flags = ["--key", str(key)] + (["--no-color"] if args.no_color else [])
    print("3. An auditor verifies it with one public key and no database:\n")
    print(f"   $ python scripts/verify_custody.py {honest_path} --key {key}\n")
    verified = verify_custody.main([str(honest_path), *flags]) == verify_custody.EXIT_OK

    differing = sum(a != b for a, b in zip(honest.encode(), changed.encode(), strict=True))
    if differing != 1:
        print(f"internal error: the change touched {differing} bytes, not one")
        return 1
    tampered_path = args.out / f"custody-{decision[:8]}-changed.json"
    tampered_path.write_text(changed, encoding="utf-8")
    print(f"\n4. Change one byte, {note}, and verify again:\n")
    print(f"   $ python scripts/verify_custody.py {tampered_path} --key {key}\n")
    caught = verify_custody.main([str(tampered_path), *flags]) == verify_custody.EXIT_FAILED

    print()
    if verified and caught:
        print("The honest bundle verifies; the one-byte change is caught and named.")
        print(f"Both files and the key are in {args.out}/: the two commands above run anywhere.")
        return 0
    print("UNEXPECTED: " + ("the honest bundle failed" if not verified else "the change passed"))
    unsigned = unsigned_records(bundle)
    if not verified and unsigned:
        # The one cause seen in rehearsal: a demo volume older than BC-06. Said here because the
        # verifier's verdict (unsigned is never verified, ADR-091) is right and reads as a bug.
        print(
            f"{unsigned} record(s) in this task carry no PEP signature: they were written before "
            "migration 0014, and the verifier reports them as unsigned by design (ADR-091). "
            "A stack reset since BC-06 has none: `make demo-reset`, then `make demo-seed`."
        )
    return 1


def unsigned_records(bundle: dict[str, Any]) -> int:
    """How many of the bundle's records no PEP signed."""
    return sum(record.get("signature") is None for record in bundle.get("records", []))


if __name__ == "__main__":
    sys.exit(main())
