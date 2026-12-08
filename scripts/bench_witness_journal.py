"""What the witness's journal costs a payment — spec 14 §5.1, ADR-098.

Times `Witness.redeem` three ways: with no journal (what the witness did before ADR-098, and
what a crash breaks); with the journal as built (WAL, `synchronous = FULL`: a commit survives
power loss); and, for reference only, with `synchronous = NORMAL` (survives a crash of the
process, not of the host), which ADR-098 rejected. The ledger answers at once, so only the
witness and its disk are timed. Rounds alternate the variants so drift on the host falls on
all three alike. The journal lives in the host's temporary directory.

Writes `docs/benchmarks/witness-journal.json` and, from it alone, `witness-journal.md`.

```bash
uv run python scripts/bench_witness_journal.py                 # a few seconds
uv run python scripts/bench_witness_journal.py --render-only
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agentiam_controlplane.db.voucher import (  # noqa: E402
    ClaimStatus,
    Redemption,
    VoucherClaim,
)
from agentiam_controlplane.witness import Witness, WitnessJournal  # noqa: E402
from agentiam_controlplane.witness_journal import SqliteJournal  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

_BENCH: Final = _REPO_ROOT / "docs" / "benchmarks"
RESULTS: Final = _BENCH / "witness-journal.json"
OUTPUT: Final = _BENCH / "witness-journal.md"

VOUCHERS: Final = 50
PAYMENTS_PER_VOUCHER: Final = 40
ROUNDS: Final = 3
VARIANTS: Final = ("none", "full", "normal")
_TEXT: Final = {
    "none": ("no journal", "nothing: a crash forgets what was not reported"),
    "full": ("journal, as built (`FULL`)", "a crash and a power cut"),
    "normal": ("journal, `NORMAL` (rejected)", "a crash, not a power cut"),
}


class _InstantLedger:
    """Claims every voucher at once with a grant no payment here reaches."""

    async def claim(self, voucher: str) -> VoucherClaim:
        return VoucherClaim(
            status=ClaimStatus.CLAIMED,
            lease_id=uuid.uuid5(uuid.NAMESPACE_OID, voucher),
            granted=Decimal(10**9),
            redeemed=Decimal(0),
        )

    async def report(self, redemptions: Sequence[Redemption]) -> list[bool]:
        return [False] * len(redemptions)


class _NormalJournal(SqliteJournal):
    """The rejected setting, measured for the record."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self._db.execute("PRAGMA synchronous = NORMAL")


def _journal(variant: str, directory: Path) -> SqliteJournal | None:
    if variant == "none":
        return None
    path = directory / f"{variant}.journal"
    return SqliteJournal(path) if variant == "full" else _NormalJournal(path)


async def _round(variant: str, directory: Path, round_no: int) -> tuple[list[float], list[float]]:
    """Milliseconds per payment: each voucher's first (claim and payment) and the rest."""
    journal = _journal(variant, directory)
    store: WitnessJournal | None = journal
    witness = Witness(_InstantLedger(), journal=store)
    first: list[float] = []
    later: list[float] = []
    try:
        for v in range(VOUCHERS):
            voucher = f"{variant}-{round_no}-{v:04d}".ljust(64, "0")
            for p in range(PAYMENTS_PER_VOUCHER):
                started = time.perf_counter()
                verdict = await witness.redeem(voucher, Decimal("1.2500"))
                elapsed = (time.perf_counter() - started) * 1000
                if not verdict.accepted:
                    raise RuntimeError(f"{variant}: a payment was refused: {verdict}")
                (first if p == 0 else later).append(elapsed)
    finally:
        if journal is not None:
            journal.close()
    return first, later


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


async def _measure() -> dict[str, Any]:
    directory = Path(tempfile.mkdtemp(prefix="agentiam-journal-bench-"))
    timings: dict[str, tuple[list[float], list[float]]] = {v: ([], []) for v in VARIANTS}
    try:
        for round_no in range(ROUNDS):
            for variant in VARIANTS:
                first, later = await _round(variant, directory, round_no)
                timings[variant][0].extend(first)
                timings[variant][1].extend(later)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    variants = []
    for variant in VARIANTS:
        first, later = timings[variant]
        variants.append(
            {
                "variant": variant,
                "payments": len(first) + len(later),
                "first_ms_p50": round(statistics.median(first), 4),
                "later_ms_p50": round(statistics.median(later), 4),
                "later_ms_p99": round(_quantile(later, 0.99), 4),
                "payments_per_s": round(1000 / statistics.fmean(later)),
            }
        )
    return {
        "generated_by": "scripts/bench_witness_journal.py",
        "host": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
        },
        "parameters": {
            "vouchers": VOUCHERS,
            "payments_per_voucher": PAYMENTS_PER_VOUCHER,
            "rounds": ROUNDS,
        },
        "variants": variants,
    }


def measure() -> dict[str, Any]:
    """Every variant, alternating, `ROUNDS` times."""
    return asyncio.run(_measure())


def render(results: dict[str, Any]) -> str:
    """`witness-journal.md`, from the JSON alone."""
    by = {v["variant"]: v for v in results["variants"]}
    none, full = by["none"], by["full"]
    added = full["later_ms_p50"] - none["later_ms_p50"]
    host, params = results["host"], results["parameters"]
    lines = [
        "# What the witness's journal costs a payment",
        "",
        "> Generated by `scripts/bench_witness_journal.py` from `witness-journal.json`. Do not",
        "> edit by hand. Spec 14 §5.1, ADR-098.",
        "",
        "Without a journal a crashed witness honours the rest of each open grant again, so the",
        "bound fails (`voucher-model.md`, mutant `no-journal`). With it, every payment waits for",
        "one synced SQLite commit on the payment rail's host before the rail moves money. The",
        "PEP's request path is untouched: the witness runs on the rail.",
        "",
        "## Findings",
        "",
        f"- **The journal adds {added:.2f} ms to a payment at the median**"
        f" ({none['later_ms_p50']:.3f} ms without it, {full['later_ms_p50']:.3f} ms with it;"
        f" p99 {full['later_ms_p99']:.3f} ms).",
        f"- **One witness then clears about {full['payments_per_s']:,} payments a second**, one at"
        " a time, against "
        f"{none['payments_per_s']:,} without a journal. The write is synchronous, so payments"
        " through one witness queue behind each sync; a rail that needs more batches its"
        " commits (group commit), which this does not build.",
        f"- **A voucher's first payment** writes twice (the claim, then the payment):"
        f" {full['first_ms_p50']:.3f} ms here, before the claim's round trip to the ledger,"
        " which a real ledger adds.",
        f"- `synchronous = NORMAL` would cost {by['normal']['later_ms_p50']:.3f} ms but loses"
        " the last commits on a power cut, which is a W2 breach; ADR-098 keeps `FULL`.",
        "",
        "| Witness | Survives | Payments | First payment, p50 (ms) | Later, p50 (ms)"
        " | Later, p99 (ms) | Payments per second |",
        "|---|---|---|---|---|---|---|",
    ]
    for variant in VARIANTS:
        row = by[variant]
        name, survives = _TEXT[variant]
        lines.append(
            f"| {name} | {survives} | {row['payments']:,} | {row['first_ms_p50']:.3f}"
            f" | {row['later_ms_p50']:.3f} | {row['later_ms_p99']:.3f}"
            f" | {row['payments_per_s']:,} |"
        )
    lines += [
        "",
        "## Method",
        "",
        f"- {params['vouchers']} vouchers of {params['payments_per_voucher']} payments each, per"
        f" variant per round; {params['rounds']} rounds, the variants alternating within each.",
        "- The ledger is a stub that claims at once, so the times are the witness and its disk.",
        "- The journal is in the host's temporary directory, on its local disk.",
        "",
        "## What this does not show",
        "",
        "- Other disks. An fsync's cost is the disk's: a server SSD with power-loss protection",
        "  syncs faster than a laptop's, a network file system cannot host the journal at all.",
        "- Concurrent payments. They queue behind each sync here; group commit would amortize it.",
        "",
        f"Host: {host['platform']} ({host['machine']}), Python {host['python']},"
        f" SQLite {host['sqlite']}.",
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """`--render-only`, or nothing to measure."""
    parser = argparse.ArgumentParser(
        prog="bench_witness_journal", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--render-only", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Measure (or reload) the results, then write the page."""
    args = build_parser().parse_args(argv)
    if args.render_only:
        results = json.loads(RESULTS.read_text(encoding="utf-8"))
    else:
        results = measure()
        RESULTS.write_bytes((json.dumps(results, indent=2) + "\n").encode("utf-8"))
    OUTPUT.write_bytes(render(results).encode("utf-8"))
    print(f"wrote {OUTPUT.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
