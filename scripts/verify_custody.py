"""Verify a payment's custody bundle offline — the auditor's one command (spec 12 §7, BC-06).

    python scripts/verify_custody.py custody-1a2b3c4d.json --key audit_public_key.hex

Reads two files and nothing else: the bundle the control plane exported
(`GET /v1/custody/{decision_id}?download=1`), and the audit service's public key, which the
deployment publishes. It opens no database or network connection, and imports only
`agentiam_core.custody` and the standard library, so it runs on a laptop that has never seen
the deployment.

Prints the custody as a chain from the person to the payment, then every check that failed,
each naming what it was about. A changed byte anywhere in the file names the signature or
hash that it broke.

Exit codes: 0 every check passed, 1 some check failed, 2 the bundle or key could not be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentiam_core.custody import (  # noqa: E402 - after the path fix-up, as in the other scripts
    BundleFormatError,
    BundleVerification,
    Check,
    custody_graph,
    public_key_from_hex,
    verify_bundle,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

EXIT_OK: Final = 0
EXIT_FAILED: Final = 1
EXIT_UNREADABLE: Final = 2

_GREEN: Final = "\033[32m"
_RED: Final = "\033[31m"
_DIM: Final = "\033[2m"
_BOLD: Final = "\033[1m"
_RESET: Final = "\033[0m"


def load_key(path: Path) -> Ed25519PublicKey:
    """Read a published audit public key file.

    Raises:
        ValueError: The file does not hold 64 hex characters.
    """
    try:
        return public_key_from_hex(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def render(bundle: dict[str, Any], result: BundleVerification, *, color: bool = True) -> str:
    """The custody as a chain, then the verdict and every failure."""

    def paint(text: str, code: str) -> str:
        return f"{code}{text}{_RESET}" if color else text

    def mark(checks: Sequence[Check]) -> str:
        if not checks:
            return paint("·", _DIM)
        return paint("✓", _GREEN) if all(c.ok for c in checks) else paint("✗", _RED)

    graph = custody_graph(bundle, result)
    nodes = {n["id"]: n for n in graph["nodes"]}
    by_target: dict[str, list[dict[str, Any]]] = {}
    for edge in graph["edges"]:
        by_target.setdefault(edge["target"], []).append(edge)
        by_target.setdefault(edge["source"], []).append(edge)

    subject = bundle.get("subject", {})
    lines = [
        paint("Custody of payment ", _BOLD) + str(subject.get("decision_id")),
        f"  task {subject.get('task_id')}, exported {bundle.get('exported_at')}",
        f"  trust anchor: audit key {bundle.get('audit_key_id')}",
        "",
    ]

    # Delegation, from each person down.
    children: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for edge in graph["edges"]:
        if edge["kind"] in {"mandate", "delegated", "minted"}:
            children.setdefault(edge["source"], []).append((edge["target"], edge))

    def walk(nid: str, depth: int, seen: set[str]) -> None:
        for child, edge in children.get(nid, []):
            if child in seen:
                continue
            seen.add(child)
            checks = [Check(c["kind"], c["subject"], c["ok"], c["detail"]) for c in edge["checks"]]
            lines.append(f"{'  ' * depth}└─{edge['kind']}→ {nodes[child]['label']}  {mark(checks)}")
            walk(child, depth + 1, seen)

    for node in graph["nodes"]:
        if node["kind"] in {"principal", "approver"} and node["id"] in children:
            lines.append(paint(node["label"], _BOLD) + f"  ({node['kind']})")
            walk(node["id"], 1, set())
    lines.append("")

    # Decisions, in chain order, with who signed and where each is sealed.
    decisions = sorted(
        (n for n in graph["nodes"] if n["kind"] == "decision"), key=lambda n: n.get("seq", 0)
    )
    for node in decisions:
        edges = by_target.get(node["id"], [])
        parts = [f"{node['label']:<34} {node.get('agent_id', '')}"]
        for edge in edges:
            checks = [Check(c["kind"], c["subject"], c["ok"], c["detail"]) for c in edge["checks"]]
            if edge["kind"] == "signed":
                parts.append(f"signed by {nodes[edge['source']]['label']} {mark(checks)}")
            elif edge["kind"] == "sealed-in":
                parts.append(f"in {nodes[edge['target']]['label']} {mark(checks)}")
            elif edge["kind"] == "approved":
                parts.append(f"approved by {nodes[edge['source']]['label']} {mark(checks)}")
            elif edge["kind"] == "escalated-to":
                parts.append(f"escalated to {nodes[edge['target']]['label']} {mark(checks)}")
        star = paint(" ◀ this payment", _BOLD) if node.get("subject") else ""
        lines.append("  " + "  ".join(parts) + star)
    lines.append("")

    total = len(result.checks)
    if result.ok:
        lines.append(paint(f"VERIFIED: all {total} checks pass.", _GREEN + _BOLD))
    else:
        failures = result.failures
        lines.append(paint(f"FAILED: {len(failures)} of {total} checks.", _RED + _BOLD))
        for check in failures:
            lines.append(paint(f"  ✗ {check.kind} · {check.subject}", _RED))
            lines.append(f"      {check.detail}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """The CLI: a bundle and a key, nothing that reaches a server."""
    parser = argparse.ArgumentParser(
        prog="verify_custody",
        description="Verify a payment's custody bundle offline, with the audit public key only.",
    )
    parser.add_argument("bundle", type=Path, help="The exported custody-*.json")
    parser.add_argument(
        "--key",
        type=Path,
        required=True,
        help="The audit service's public key (audit_public_key.hex), obtained from the "
        "deployment's published copy, never from the bundle",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="One JSON object")
    parser.add_argument("--no-color", action="store_true", help="Plain text")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Verify one bundle; print the chain and the verdict; return the exit code."""
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        key = load_key(args.key)
        bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
        result = verify_bundle(bundle, key)
    except (OSError, ValueError, BundleFormatError) as exc:
        # json.JSONDecodeError is a ValueError.
        print(f"cannot verify: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE

    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": result.ok,
                    "checks": [
                        {"kind": c.kind, "subject": c.subject, "ok": c.ok, "detail": c.detail}
                        for c in result.checks
                    ],
                }
            )
        )
    else:
        print(render(bundle, result, color=not args.no_color and sys.stdout.isatty()))
    return EXIT_OK if result.ok else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
