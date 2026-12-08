"""Check the lease protocol model exhaustively and by random walk, with each guard removed.

`research/lease-plan.md` GAP-B: spec 04 §15's table came from a model that was never committed.
This runs `scripts/lease_model.py`:

* **Exhaustively**, every reachable state within small bounds (two PEPs, a pool of 3, leases of
  2, a TTL of 3 ticks, `S` = 1, seven ticks), breadth first, so each counterexample printed is a
  shortest one. As built, and once per removed guard, and with the two clock rules (migration
  `0015` and `0016`, spec 04 §9.4).
* **By random walk**, 400 interleavings of 200 steps at larger bounds, the measure spec 04 §15
  reported ("12/400").

A guard whose removal breaks nothing is not protecting anything; every guard here must break
something, and the as-built protocol must break nothing. Writes `docs/benchmarks/lease-model.json`
and renders `lease-model.md`. No Docker. `tests/integration/test_lease_model.py` checks the model
against the real SQL functions step by step.

```bash
make bench-lease-model
```
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.lease_model import GUARDS, ClockRule, Config, explore, walk  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

_BENCH: Final = _REPO_ROOT / "docs" / "benchmarks"
RESULTS: Final = _BENCH / "lease-model.json"
OUTPUT: Final = _BENCH / "lease-model.md"

_SMALL: Final[dict[str, Any]] = {
    "peps": 2,
    "total": 3,
    "lease": 2,
    "ttl": 3,
    "skew": 1,
    "max_time": 6,
    "max_leases": 1,
}
_LARGE: Final[dict[str, Any]] = {
    "peps": 3,
    "total": 20,
    "lease": 4,
    "ttl": 6,
    "skew": 1,
    "max_time": 40,
    "max_leases": 6,
}
WALKS: Final = 400
WALK_LENGTH: Final = 200


@dataclass(frozen=True)
class Variant:
    """One row: what is changed, and what spec 04 says removing it should do."""

    name: str
    expect: str
    guards: frozenset[str] = GUARDS
    clock: ClockRule = "ledger"
    #: The second PEP's clock against the ledger's, in ticks.
    lag: int = 0

    def config(self, bounds: dict[str, Any]) -> Config:
        """This variant at `bounds`."""
        offsets = (0, -self.lag) + (0,) * (bounds["peps"] - 2)
        return Config(**bounds, offsets=offsets, guards=self.guards, clock=self.clock)


VARIANTS: Final = (
    Variant("As built (0016), second PEP's clock 4 ticks behind", "nothing", lag=4),
    Variant("As built (0016), second PEP's clock 4 ticks ahead", "nothing", lag=-4),
    Variant("G1 removed: no row lock on ACQUIRE", "pool", guards=GUARDS - {"G1"}),
    Variant("G2 removed: the PEP's reported amount trusted", "pool", guards=GUARDS - {"G2"}),
    Variant("G3 removed: commits to a closed lease applied", "pool", guards=GUARDS - {"G3"}),
    Variant("G4 removed: no idempotency by reservation id", "books", guards=GUARDS - {"G4"}),
    Variant("Old clock rule (0015), lag 2 = 2S", "nothing", clock="pep", lag=2),
    Variant("Old clock rule (0015), lag 4 > 2S", "reclaim", clock="pep", lag=4),
    Variant(
        "Old clock rule (0015), margin removed, lag 2",
        "reclaim",
        clock="pep",
        lag=2,
        guards=GUARDS - {"margin"},
    ),
    Variant(
        "New clock rule (0016), margin removed, lag 4",
        "nothing",
        lag=4,
        guards=GUARDS - {"margin"},
    ),
)


def run(seed: int = 15) -> dict[str, Any]:
    """Every variant, exhaustively at the small bounds and by random walk at the large."""
    rows = []
    for variant in VARIANTS:
        started = time.perf_counter()
        exhaustive = explore(variant.config(_SMALL))
        seconds = time.perf_counter() - started
        rng = random.Random(seed)  # noqa: S311 - a reproducible model run, not a secret
        large = variant.config(_LARGE)
        broken: dict[str, int] = {}
        for _ in range(WALKS):
            found = walk(large, rng, WALK_LENGTH)
            if found is not None:
                broken[found] = broken.get(found, 0) + 1
        found_props = sorted(k for k in exhaustive.violations if k != "search-limit")
        rows.append(
            {
                "variant": variant.name,
                "expect": variant.expect,
                "states": exhaustive.states,
                "seconds": round(seconds, 1),
                "complete": "search-limit" not in exhaustive.violations,
                "exhaustive": found_props,
                "first_trace": {k: exhaustive.traces[k] for k in found_props},
                "walks_broken": broken,
            }
        )
        print(f"{variant.name}: {found_props or 'nothing'}", flush=True)
    return {
        "measured_at": datetime.now(UTC).isoformat(),
        "small_bounds": _SMALL,
        "large_bounds": _LARGE,
        "walks": WALKS,
        "walk_length": WALK_LENGTH,
        "seed": seed,
        "rows": rows,
    }


def _verdict(row: dict[str, Any]) -> str:
    found = row["exhaustive"]
    if row["expect"] == "nothing":
        return "holds" if not found else "**BROKE: " + ", ".join(found) + "**"
    return f"breaks `{row['expect']}`" if row["expect"] in found else "**did not break**"


def render(results: dict[str, Any]) -> str:
    """The Markdown write-up, from the JSON."""
    small = results["small_bounds"]
    lines = [
        "# The lease protocol, checked: as built and with each guard removed",
        "",
        "> Generated by `make bench-lease-model` (`scripts/run_lease_model_check.py`) from "
        "`lease-model.json`. Do not edit by hand. `research/lease-plan.md` GAP-B, RD-1, spec 04 "
        "§15, ADR-093.",
        "",
        "`scripts/lease_model.py` is spec 04 §4 as a state machine: `ACQUIRE`, a PEP's local "
        "`RESERVE` (where the money leaves), `LEDGER_COMMIT` with the reported actual (honest or "
        "over-reported), a duplicated delivery, `RELEASE`, `REAP` and time, with each PEP's "
        "clock offset from the ledger's. A PEP does not learn that its lease was reaped. "
        "`tests/integration/test_lease_model.py` replays random traces through the real SQL "
        "functions and checks the model and Postgres agree after every step.",
        "",
        "Properties, checked in every reachable state: **pool** (`committed + leased <= total`, "
        "`leased >= 0`), **books** (`committed` is the sum of distinct reservations applied), "
        "**reclaim** (the ledger never takes back a lease its PEP may still reserve from) and "
        "**money** (spend never exceeds `total` plus what could not be recorded: a crashed or "
        "partitioned PEP's report that arrives after its lease was taken back, spec 04 §14 "
        "item 3).",
        "",
        f"**Exhaustive** bounds: {small['peps']} PEPs, a pool of {small['total']}, leases of "
        f"{small['lease']}, a TTL of {small['ttl']} ticks, S = {small['skew']}, "
        f"{small['max_time']} ticks; every interleaving, breadth first, so each trace below is a "
        f"shortest counterexample. **Random**: {results['walks']} walks of "
        f"{results['walk_length']} steps at larger bounds (3 PEPs, a pool of 20, up to 6 leases "
        "each, 40 ticks), seed "
        f"{results['seed']}.",
        "",
        "Time is in whole ticks and both clock comparisons are strict, so an overlap that needs "
        "a lag over `2S` in continuous time needs one more tick here: the old rule holds at a "
        "lag of 2 (= 2S) and breaks at 4.",
        "",
        "| Variant | States | Exhaustive | Random walks broken | Verdict |",
        "|---|---|---|---|---|",
    ]
    for row in results["rows"]:
        walks = ", ".join(f"{k} {v}/{results['walks']}" for k, v in row["walks_broken"].items())
        lines.append(
            f"| {row['variant']} | {row['states']:,}{'' if row['complete'] else ' (limit)'} | "
            f"{', '.join(row['exhaustive']) or 'none'} | {walks or 'none'} | {_verdict(row)} |"
        )
    lines += ["", "## Shortest counterexamples", ""]
    for row in results["rows"]:
        for prop, trace in row["first_trace"].items():
            lines.append(f"- **{row['variant']}**, `{prop}`: " + " → ".join(trace))
    lines += [
        "",
        "## What it says",
        "",
        "- Every guard is load-bearing, and each breaks what spec 04 §5 says it protects. G4's "
        "absence leaves the pool safe and the books wrong (§5.1).",
        "- **Under the old clock rule the margin `S` was what kept the reaper off a live lease, "
        "and it only covered a lag up to `2S`.** Under the new rule (§9.4) a lag of 4 ticks "
        "holds with the margin removed altogether: offset no longer matters, and `S` is left "
        "covering only clock rate, which this model does not vary.",
        "",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """The command line."""
    parser = argparse.ArgumentParser(
        prog="run_lease_model_check", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--render-only", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run every variant, write the JSON, render the Markdown."""
    args = build_parser().parse_args(argv)
    if not args.render_only:
        results = run()
        args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.results}")
    results = json.loads(args.results.read_text(encoding="utf-8"))
    args.output.write_text(render(results), encoding="utf-8")
    print(f"wrote {args.output}")
    failures = [row for row in results["rows"] if _verdict(row).startswith("**")]
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
