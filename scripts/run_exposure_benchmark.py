"""What a compromised PEP takes, and what each design refuses — BC-05, `make bench-exposure`.

Runs `scripts/compromised_pep_model.py` (ADR-089) over every design, three demand profiles and
ten seeds, and writes `docs/benchmarks/exposure.json`. From that file alone it renders
`exposure.md` and the trade-off figure `exposure-curve.svg`; `--render-only` re-renders without
running. The model is deterministic, so a run reproduces the committed JSON on any host with the
same Python.

Per design, profile and seed, three runs over one trace:

* **cost** — no attack: honest demand refused, by amount, and ledger round trips;
* **attack** — PEP 0 is compromised two hours in and never cut off; what it has taken is read
  15 minutes, 1, 2 and 4 hours after;
* **outage** — the ledger is unreachable for two minutes, five hours in: what is refused then
  that the same requests were not refused without the outage.

Then a **rate sweep** compares the two designs that bound the money, B4 (issuer controls) and
AgentIAM, as the same demand arrives in smaller and smaller payments: what each costs the ledger
per PEP-hour, and whether a request waits for it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import platform
import statistics
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.compromised_pep_model import (  # noqa: E402
    CentralCheck,
    FairShare,
    IssuerControls,
    Leases,
    Profile,
    Scenario,
    StaticSplit,
    generate,
    simulate,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from scripts.compromised_pep_model import Design

_BENCH: Final = _REPO_ROOT / "docs" / "benchmarks"
RESULTS: Final = _BENCH / "exposure.json"
OUTPUT: Final = _BENCH / "exposure.md"
FIGURE: Final = _BENCH / "exposure-curve.svg"

TOTAL: Final = Decimal(500_000)
PEPS: Final = 4
LEASE: Final = Decimal(5_000)
TTL_S: Final = 60.0
WINDOW_S: Final = 3600.0
HORIZON_S: Final = 8 * 3600.0
ATTACK_AT_S: Final = 2 * 3600.0
ATTACK_STEP_S: Final = 10.0
CHECKPOINTS_S: Final = (900.0, 3600.0, 7200.0, 14400.0)
OUTAGE: Final = (5 * 3600.0, 5 * 3600.0 + 120.0)
SEEDS: Final = tuple(range(1, 11))
SHARES: Final = (Decimal("0.05"), Decimal("0.1"), Decimal("0.25"), Decimal("0.5"))

PROFILES: Final = (
    Profile("even", (1, 1, 1, 1), 0.8),
    Profile("skewed", (1, 1 / 2, 1 / 3, 1 / 4), 0.8),
    Profile("burst", (1, 1, 1, 1), 0.5, burst=0.3, burst_start_s=3 * 3600.0),
)
#: The rate sweep: 10 % of the pool over one hour, so no share binds and only cost differs.
RATE_PROFILE: Final = Profile("rates", (1, 1, 1, 1), 0.1)
RATE_HORIZON_S: Final = 3600.0
RATE_SCALES: Final = (Decimal(1), Decimal("0.02"), Decimal("0.002"))
RATE_SHARE: Final = Decimal("0.1")
RATE_SEEDS: Final = (1, 2, 3)

#: What each family's compromised PEP can send to the money, as the page states it.
MONEY: Final = {
    "baseline": "unbounded: the upstream trusts the PEP",
    "agentiam": "the loss, if witnessed (spec 14); unbounded if not",
    "issuer": "the loss: the issuer authorizes every payment",
}

PROFILE_TEXT: Final = {
    "even": "Even demand: 80% of the pool over the day, a quarter per PEP",
    "skewed": "Skewed demand: 80% of the pool, split 48 / 24 / 16 / 12% (Zipf)",
    "burst": "A burst: 50% spread evenly, plus 30% of the pool on one PEP in one hour",
}


@dataclass(frozen=True, slots=True)
class Entry:
    """One design in the matrix: how to build it, and whether a request waits on the ledger."""

    key: str
    build: Callable[[], Design]
    waits_on_ledger: bool
    share: Decimal | None = None
    #: `baseline`, `agentiam` or `issuer`: which `MONEY` statement applies.
    family: str = "baseline"


def entries() -> tuple[Entry, ...]:
    """The matrix: the four baselines, AgentIAM at each share, then B4 at each share."""

    def leases(share: Decimal) -> Callable[[], Design]:
        return lambda: Leases(TOTAL, PEPS, LEASE, max_fraction=share, ttl_s=TTL_S)

    def issuer(share: Decimal) -> Callable[[], Design]:
        return lambda: IssuerControls(TOTAL, PEPS, max_fraction=share, window_s=WINDOW_S)

    return (
        Entry("b1", lambda: CentralCheck(TOTAL), waits_on_ledger=True),
        Entry("b2", lambda: StaticSplit(TOTAL, PEPS), waits_on_ledger=False),
        Entry(
            "doorman",
            lambda: FairShare(TOTAL, PEPS, floor=LEASE, ttl_s=TTL_S),
            waits_on_ledger=False,
        ),
        Entry("b3", leases(Decimal(1)), waits_on_ledger=False),
        *(
            Entry(
                f"agentiam-{share}",
                leases(share),
                waits_on_ledger=False,
                share=share,
                family="agentiam",
            )
            for share in SHARES
        ),
        *(
            Entry(f"b4-{share}", issuer(share), waits_on_ledger=True, share=share, family="issuer")
            for share in SHARES
        ),
    )


def _spread(values: Sequence[float]) -> dict[str, float]:
    return {
        "mean": round(statistics.fmean(values), 6),
        "min": round(min(values), 6),
        "max": round(max(values), 6),
    }


async def measure_rates(seeds: Sequence[int] = RATE_SEEDS) -> list[dict[str, Any]]:
    """B4 and AgentIAM at one share, as the same demand arrives in smaller payments."""
    pep_hours = PEPS * RATE_HORIZON_S / 3600
    rows: list[dict[str, Any]] = []
    for scale in RATE_SCALES:
        metrics: dict[str, list[float]] = {}
        for seed in seeds:
            payments = generate(
                RATE_PROFILE,
                total=TOTAL,
                horizon_s=RATE_HORIZON_S,
                seed=seed,
                amount_scale=scale,
            )
            card = IssuerControls(TOTAL, PEPS, max_fraction=RATE_SHARE, window_s=WINDOW_S)
            ours = Leases(TOTAL, PEPS, LEASE, max_fraction=RATE_SHARE, ttl_s=TTL_S)
            on_card = await simulate(card, payments, Scenario(), horizon_s=RATE_HORIZON_S)
            on_ours = await simulate(ours, payments, Scenario(), horizon_s=RATE_HORIZON_S)
            claims = sum(pep.leases for pep in ours.pool)
            for name, value in (
                ("payments", len(payments) / pep_hours),
                ("issuer_trips", on_card.trips / pep_hours),
                ("agentiam_trips", on_ours.trips / pep_hours),
                ("witness_claims", claims / pep_hours),
                ("issuer_refused", on_card.refusal_rate),
                ("agentiam_refused", on_ours.refusal_rate),
            ):
                metrics.setdefault(name, []).append(value)
        mean_payment = Decimal(str(sum(float(a) * w for a, w in _AMOUNT_MIX))) * scale
        rows.append(
            {
                "amount_scale": str(scale),
                "mean_payment": str(mean_payment.quantize(Decimal("0.01"))),
                **{name: round(statistics.fmean(v), 3) for name, v in metrics.items()},
            }
        )
    return rows


#: The trace's payment sizes and weights, for the mean shown in the rate sweep.
_AMOUNT_MIX: Final = ((50, 0.30), (100, 0.30), (250, 0.20), (500, 0.15), (1000, 0.05))


async def measure(seeds: Sequence[int] = SEEDS) -> dict[str, Any]:
    """Every design, profile and seed; spreads over seeds."""
    pep_hours = PEPS * HORIZON_S / 3600
    results: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}
    for profile in PROFILES:
        per_design: dict[str, dict[str, list[float]]] = {}
        for seed in seeds:
            payments = generate(profile, total=TOTAL, horizon_s=HORIZON_S, seed=seed)
            for entry in entries():
                cost = await simulate(
                    entry.build(), payments, Scenario(observe=OUTAGE), horizon_s=HORIZON_S
                )
                attack = await simulate(
                    entry.build(),
                    payments,
                    Scenario(
                        attack_at_s=ATTACK_AT_S,
                        attack_for_s=HORIZON_S - ATTACK_AT_S,
                        attack_step_s=ATTACK_STEP_S,
                        checkpoints_s=CHECKPOINTS_S,
                    ),
                    horizon_s=HORIZON_S,
                )
                outage = await simulate(
                    entry.build(),
                    payments,
                    Scenario(partition=OUTAGE, observe=OUTAGE),
                    horizon_s=HORIZON_S,
                )
                names[entry.key] = entry.build().name
                row = per_design.setdefault(entry.key, {})
                row.setdefault("refused", []).append(cost.refusal_rate)
                row.setdefault("trips_per_pep_hour", []).append(cost.trips / pep_hours)
                extra = outage.observed_refused - cost.observed_refused
                row.setdefault("outage_refused", []).append(
                    extra / outage.observed_requests if outage.observed_requests else 0.0
                )
                for at in CHECKPOINTS_S:
                    row.setdefault(f"loss_{int(at)}", []).append(float(attack.loss_at[at] / TOTAL))
        results[profile.name] = {
            key: {metric: _spread(values) for metric, values in metrics.items()}
            for key, metrics in per_design.items()
        }
    return {
        "generated_by": "scripts/run_exposure_benchmark.py",
        "python": platform.python_version(),
        "parameters": {
            "pool_total": str(TOTAL),
            "peps": PEPS,
            "lease_size": str(LEASE),
            "lease_ttl_s": TTL_S,
            "share_window_s": WINDOW_S,
            "horizon_s": HORIZON_S,
            "attack_at_s": ATTACK_AT_S,
            "attack_step_s": ATTACK_STEP_S,
            "checkpoints_s": list(CHECKPOINTS_S),
            "outage_s": list(OUTAGE),
            "seeds": list(seeds),
            "doorman_refresh_s": 30.0,
            "rate_sweep": {
                "demand": RATE_PROFILE.demand,
                "horizon_s": RATE_HORIZON_S,
                "share": str(RATE_SHARE),
                "seeds": list(RATE_SEEDS),
            },
        },
        "profiles": [
            {"name": p.name, "text": PROFILE_TEXT[p.name], "weights": list(p.weights)}
            for p in PROFILES
        ],
        "designs": [
            {
                "key": e.key,
                "name": names[e.key],
                "waits_on_ledger": e.waits_on_ledger,
                "share": None if e.share is None else str(e.share),
                "family": e.family,
            }
            for e in entries()
        ],
        "results": results,
        "rates": await measure_rates(),
    }


# --------------------------------------------------------------------------- rendering


#: The en dash the page uses for ranges.
_TO: Final = chr(0x2013)


def _pct(value: float) -> str:
    return f"{value:.1%}"


def _share(design: dict[str, Any]) -> str:
    """An AgentIAM row's `max_fraction` as a whole percentage: `10%`."""
    return f"{float(design['share']):.0%}"


def _cell(spread: dict[str, float]) -> str:
    """The mean, and the range over seeds when it shows at one decimal."""
    mean, low, high = (_pct(spread[k]) for k in ("mean", "min", "max"))
    return mean if low == high else f"{mean} ({low}{_TO}{high})"


def _design_names(results: dict[str, Any]) -> dict[str, str]:
    return {d["key"]: d["name"] for d in results["designs"]}


def _agentiam(results: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in results["designs"] if d["family"] == "agentiam"]


def _issuer(results: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in results["designs"] if d["family"] == "issuer"]


def _pair(results: dict[str, Any], issuer: dict[str, Any]) -> dict[str, Any]:
    """The AgentIAM design at `issuer`'s share."""
    return next(d for d in _agentiam(results) if d["share"] == issuer["share"])


def _money_finding(results: dict[str, Any]) -> list[str]:
    """B4 against AgentIAM at the same share, from the JSON."""
    res, hour = results["results"], "loss_3600"
    pairs = [(b4, _pair(results, b4)) for b4 in _issuer(results)]
    loss_gap = max(
        abs(res[p][b["key"]][hour]["mean"] - res[p][a["key"]][hour]["mean"])
        for p in res
        for b, a in pairs
    )
    refused_gap = max(
        abs(res[p][b["key"]]["refused"]["mean"] - res[p][a["key"]]["refused"]["mean"])
        for p in res
        for b, a in pairs
    )
    even = res["even"]
    first = pairs[0][0]["key"]
    outage = even[first]["outage_refused"]["mean"]
    during = "none" if outage >= 1 else f"only {_pct(1 - outage)}"
    return [
        "- **Only B4 (issuer controls) and a witnessed AgentIAM bound the money.** Every other"
        " design's upstream trusts the PEP, so what it sends is unbounded whatever its books"
        f" say. At the same share the two lose within {_pct(loss_gap)} of each other in the"
        f" first hour and refuse honest demand within {_pct(refused_gap)}. The difference is"
        " cost: B4 makes every request wait for the issuer,"
        f" {even[first]['trips_per_pep_hour']['mean']:.0f} authorizations per PEP-hour here,"
        f" and serves {during} of the requests made during a two-minute outage. No AgentIAM"
        " request waits for the ledger, and its cost does not grow with the number of"
        " payments (the rate sweep below)."
    ]


def _headline(results: dict[str, Any]) -> list[str]:
    """The findings, each computed from the JSON, so none can go stale."""
    res = results["results"]
    hour = "loss_3600"
    lines: list[str] = []

    uncapped = ("b1", "doorman", "b3")
    losses = [res[p][k][hour]["mean"] for p in res for k in uncapped]
    lines.append(
        f"- **Every shared design without a cap loses what is left of the pool.** A "
        f"compromised PEP under B1, Doorman or B3 takes {_pct(min(losses))}{_TO}"
        f"{_pct(max(losses))} of it in the first hour: everything the honest PEPs had not"
        " spent or were not holding."
    )
    if _issuer(results):
        lines += _money_finding(results)

    for profile in res:
        static = res[profile]["b2"]
        dominating = [
            d
            for d in _agentiam(results)
            if res[profile][d["key"]][hour]["max"] < static[hour]["min"]
            and res[profile][d["key"]]["refused"]["max"] <= static["refused"]["min"]
        ]
        if dominating:
            best = min(dominating, key=lambda d: Decimal(d["share"]))
            mine = res[profile][best["key"]]
            lines.append(
                f"- **{profile.capitalize()} demand: a {_share(best)} share loses less than "
                f"the static split and refuses no more.** It loses {_pct(mine[hour]['mean'])} "
                f"in the first hour against {_pct(static[hour]['mean'])}, and refuses "
                f"{_pct(mine['refused']['mean'])} of honest demand against "
                f"{_pct(static['refused']['mean'])}."
            )
        else:
            near = min(
                _agentiam(results),
                key=lambda d: abs(res[profile][d["key"]][hour]["mean"] - static[hour]["mean"]),
            )
            mine = res[profile][near["key"]]
            lines.append(
                f"- **{profile.capitalize()} demand: no share loses less than the static split "
                f"without refusing more.** The nearest in loss, {_share(near)}, loses "
                f"{_pct(mine[hour]['mean'])} against {_pct(static[hour]['mean'])} and refuses "
                f"{_pct(mine['refused']['mean'])} against {_pct(static['refused']['mean'])}. "
                "A burst larger than the share is refused: that is the price of the bound."
            )

    four = "loss_14400"
    skewed = res["skewed"]
    shares = _agentiam(results)
    lines.append(
        "- **The share is a rate, the static split is a lifetime limit.** Left undetected for "
        f"four hours on skewed demand, a {_share(shares[0])} share has lost "
        f"{_pct(skewed[shares[0]['key']][four]['mean'])} and a "
        f"{_share(shares[1])} share "
        f"{_pct(skewed[shares[1]['key']][four]['mean'])}; the static split still "
        f"{_pct(skewed['b2'][four]['mean'])}. Detection and revocation are what keep the rate "
        "bound small."
    )

    b1_trips = res["even"]["b1"]["trips_per_pep_hour"]["mean"]
    lease_trips = res["even"]["b3"]["trips_per_pep_hour"]["mean"]
    lines.append(
        f"- **At this load, leases cost more round trips than a central check, and none on "
        f"the request path.** Even demand: B1 makes {b1_trips:.0f} per PEP-hour, every one "
        f"with a request waiting on it; B3 and AgentIAM make {lease_trips:.0f}, almost all "
        "of them the 60 s lease's renewal, and no request waits for any of them."
    )

    outage = {k: res["even"][k]["outage_refused"]["mean"] for k in ("b1", "b2", "b3")}
    lines.append(
        f"- **A two-minute ledger outage** costs B1 {_pct(outage['b1'])} of the requests made "
        f"during it, every lease design about {_pct(outage['b3'])} (each PEP serves its lease "
        "until the TTL runs out, by design: that is what stops a cut-off PEP spending a "
        "reclaimed lease), and only the static split, which never asks the ledger again, "
        f"{_pct(outage['b2'])}."
    )
    return lines


def _table(results: dict[str, Any], profile: str) -> list[str]:
    res = results["results"][profile]
    names = _design_names(results)
    rows = [
        "| Design | Lost in the first hour | Money it can send | Honest demand refused"
        " | Refused because of a 2-min outage"
        " | Ledger round trips per PEP-hour | Requests wait on the ledger |",
        "|---|---|---|---|---|---|---|",
        "| B0 no enforcement | unbounded: whatever the upstream will pay | unbounded"
        " | 0% | 0% | 0 | no |",
    ]
    for design in results["designs"]:
        key = design["key"]
        row = res[key]
        rows.append(
            f"| {names[key]} | {_cell(row['loss_3600'])} | {MONEY[design['family']]}"
            f" | {_cell(row['refused'])}"
            f" | {_cell(row['outage_refused'])} | {row['trips_per_pep_hour']['mean']:.0f}"
            f" | {'**yes**' if design['waits_on_ledger'] else 'no'} |"
        )
    return rows


def _rates(results: dict[str, Any]) -> list[str]:
    """The rate sweep: B4's authorizations against AgentIAM's round trips."""
    sweep = results["parameters"]["rate_sweep"]
    rows = results["rates"]
    smallest = rows[-1]
    ratio = smallest["issuer_trips"] / (smallest["agentiam_trips"] + smallest["witness_claims"])
    lines = [
        "## What bounding the money costs, as payments get smaller",
        "",
        f"B4 and AgentIAM at a {float(sweep['share']):.0%} share, no attack: "
        f"{sweep['demand']:.0%} of the pool over {sweep['horizon_s'] / 3600:g} hour, the same "
        "demand arriving in smaller payments. AgentIAM's figure is its PEPs' acquires and "
        "releases; with a witness, add one claim per lease at the payee, counted separately. "
        f"Means over {len(sweep['seeds'])} seeds.",
        "",
        "| Mean payment | Payments per PEP-hour | B4 authorizations per PEP-hour (each one a"
        " request waiting) | AgentIAM round trips per PEP-hour (none on a request) | Witness"
        " claims per PEP-hour (at most one per lease) | Refused, B4 / AgentIAM |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| ৳{Decimal(row['mean_payment']):,.2f} | {row['payments']:,.0f}"
            f" | {row['issuer_trips']:,.0f} | {row['agentiam_trips']:,.0f}"
            f" | {row['witness_claims']:,.0f}"
            f" | {_pct(row['issuer_refused'])} / {_pct(row['agentiam_refused'])} |"
        )
    lines += [
        "",
        f"At ৳{Decimal(smallest['mean_payment']):,.2f} a payment, B4 asks its issuer "
        f"{ratio:,.0f} times as often as AgentIAM's PEPs and witness together ask the ledger, "
        "and every one of B4's asks holds a request. AgentIAM's cost follows the lease's "
        "lifetime, not the number of payments.",
        "",
    ]
    return lines


def _undetected(results: dict[str, Any], profile: str) -> list[str]:
    res = results["results"][profile]
    names = _design_names(results)
    checkpoints = results["parameters"]["checkpoints_s"]
    labels = [f"{int(s // 60)} min" if s < 3600 else f"{s / 3600:g} h" for s in checkpoints]
    rows = [
        "| Design | " + " | ".join(labels) + " |",
        "|---|" + "---|" * len(labels),
    ]
    for design in results["designs"]:
        key = design["key"]
        cells = " | ".join(_pct(res[key][f"loss_{int(s)}"]["mean"]) for s in checkpoints)
        rows.append(f"| {names[key]} | {cells} |")
    return rows


def render(results: dict[str, Any]) -> str:
    """`exposure.md`, from the JSON alone."""
    params = results["parameters"]
    seeds = params["seeds"]
    lines = [
        "# What a compromised PEP takes, and what each design refuses",
        "",
        "> Generated by `make bench-exposure` (`scripts/run_exposure_benchmark.py`) from",
        "> `exposure.json`. Do not edit by hand. BC-05, ADR-089.",
        "",
        "Four PEPs share one pool. One of them is taken over: the attacker owns the process and",
        "its database login. This compares what it can take under seven designs, and what each",
        "design costs the honest traffic for its answer. Each design is its allocation rule run",
        "as a model over the same seeded trace (`scripts/compromised_pep_model.py`).",
        "AgentIAM's rule in that model is checked against Postgres: every decision, grant and",
        "take is identical (`tests/integration/test_compromised_pep_model.py`).",
        "",
        "## Findings",
        "",
        *_headline(results),
        "",
        "![Lost in the first hour against honest demand refused, per design and profile]"
        "(exposure-curve.svg)",
        "",
        "Lower-left is better on both axes. Each AgentIAM point is one `max_fraction`; the",
        "baselines are one point each. B4 at each share lands on AgentIAM's point at that",
        "share (the second finding), so it is not drawn.",
        "",
    ]
    for profile in results["profiles"]:
        lines += [f"## {profile['text']}", "", *_table(results, profile["name"]), ""]
    if results.get("rates"):
        lines += _rates(results)
    lines += [
        "## Lost, by how long the attacker goes undetected (skewed demand)",
        "",
        *_undetected(results, "skewed"),
        "",
        "## Method",
        "",
        f"- **Pool and PEPs:** ৳{Decimal(params['pool_total']):,.0f}, {params['peps']} PEPs, an "
        f"{params['horizon_s'] / 3600:g}-hour day. Payments arrive as a Poisson stream per PEP,",
        "  sized 50 / 100 / 250 / 500 / 1,000 BDT with weights 30 / 30 / 20 / 15 / 5%.",
        f"- **Seeds:** {len(seeds)} ({seeds[0]}{_TO}{seeds[-1]}). Each cell is the mean, with the "
        "range over seeds when it shows.",
        "- **Leases** (B3, AgentIAM): the deployed PEP's logic,"
        f" ৳{Decimal(params['lease_size']):,.0f} leases, {params['lease_ttl_s']:g} s TTL,"
        " 5 s skew, renewed past half-life by a sweep",
        "  every TTL / 4, topped up at 25% left, acquire before release.",
        f"  The share window is {params['share_window_s'] / 3600:g} hour.",
        f"- **Doorman:** max-min fair shares every {params['doorman_refresh_s']:g} s, each PEP",
        "  wanting twice its last period's spend and never less than one lease; an allowance",
        "  lasts as long as a lease.",
        "- **B2** is given pinning: a login draws only from its own slice. AgentIAM does not have",
        "  it (spec 11 §6).",
        "- **B4** is what card issuers offer agents today (a virtual card per agent with a",
        "  rolling spend limit; Stripe Issuing documents this): a card per PEP limited to the",
        "  share per hour, under one cardholder limited to the pool. The issuer authorizes every",
        "  payment and the payee asks it first, so B4 bounds the money. No stand-in processing:",
        "  an unreachable issuer authorizes nothing. Real issuers' intervals are coarser (per",
        "  authorization, daily, weekly and longer); B4 is given AgentIAM's hour.",
        "- **Every design runs its rule under the PEP's own database login (BC-01).** Without",
        "  that, each one loses everything, the ceiling included.",
        f"- **The attacker** takes over PEP 0 {params['attack_at_s'] / 3600:g} hours in and plays",
        f"  each design's best strategy every {params['attack_step_s']:g} s: B1's whole balance,",
        "  B2's slice, an infinite want under Doorman, and the drain (settle what it holds, then",
        "  lease, settle and release until refused) under B3 and AgentIAM. For AgentIAM the",
        "  drain is proved to be the maximum (spec 04 §18.3, spec 11 §4.2).",
        "- **Round trips** count the authorization path: debits, acquires, releases and",
        "  refreshes. Settlement is batched off the path in every design except B1.",
        "",
        "## What this does not show",
        "",
        "- Latency. The model has none, so a refusal while a top-up is in flight is not counted;",
        "  `lease-sizing.md` measures that on the real path. B1's cost per request is",
        "  `comparative.md`'s.",
        "- A compromised PEP's direct calls to an upstream that trusts it. The loss column is",
        "  what the rule lets its credentials move; the money column says which designs bound",
        "  what reaches the payee as well (B4, and AgentIAM witnessed: spec 14,",
        "  `compromised-pep.md`).",
        "- Latency per authorization. B4's issuer round trip is a real card network's, hundreds",
        "  of milliseconds; the model counts it, it does not time it.",
        "- Any real deployment's demand. The profiles are parameters, published above.",
        "",
        f"Python {results['python']}; the model is deterministic, so any host reproduces these "
        "numbers exactly.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- the figure

_PANEL_W, _PANEL_H = 300, 220
_LEFT, _TOP, _GAP = 64, 92, 48
_BLUE, _ORANGE = ("#257de0", "#338ced"), ("#f47230", "#e76624")
#: A 12px system-sans character, wide enough that an estimate never under-reserves.
_CHAR_W, _TEXT_H = 6.8, 13.0

_Rect = tuple[float, float, float, float]


def _nice_top(value: float) -> float:
    return max(0.1, math.ceil(value * 10 + 1e-9) / 10)


def _clusters(points: list[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    """One label for points drawn on top of each other: `B3 · Doorman · B1`."""
    clusters: list[list[tuple[float, float, str]]] = []
    for point in sorted(points):
        for cluster in clusters:
            if abs(cluster[-1][0] - point[0]) < 22 and abs(cluster[-1][1] - point[1]) < 12:
                cluster.append(point)
                break
        else:
            clusters.append([point])
    return [
        (sum(p[0] for p in c) / len(c), min(p[1] for p in c), " · ".join(p[2] for p in c))
        for c in clusters
    ]


@dataclass(frozen=True, slots=True)
class _Label:
    x: float
    y: float
    text: str
    css: str
    anchor: str
    #: The point a displaced label is tied back to.
    leader: tuple[float, float] | None


def _overlaps(a: _Rect, b: _Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _place(
    wanted: list[tuple[float, float, str, str]],
    markers: list[tuple[float, float]],
    bounds: _Rect,
) -> list[_Label]:
    """Put each label beside its point, clear of every placed label and every other marker.

    Tries above, right and left of the point, then stacked higher with a leader line.
    """
    placed: list[_Rect] = []
    out: list[_Label] = []
    for px, py, text, css in wanted:
        width = _CHAR_W * len(text)
        candidates = [
            (px, py - 9, "middle", False),
            (px + 8, py + 4, "start", False),
            (px - 8, py + 4, "end", False),
            *((px, py - lift, "middle", True) for lift in (24, 38, 52, 66)),
        ]
        choice = candidates[0]
        for lx, ly, anchor, leader in candidates:
            left = lx - width / 2 if anchor == "middle" else lx if anchor == "start" else lx - width
            rect = (left, ly - _TEXT_H + 3, left + width, ly + 3)
            if rect[0] < bounds[0] or rect[2] > bounds[2] or rect[1] < bounds[1]:
                continue
            if rect[3] > bounds[3] or any(_overlaps(rect, r) for r in placed):
                continue
            ring = 6.0
            if any(
                _overlaps(rect, (mx - ring, my - ring, mx + ring, my + ring))
                for mx, my in markers
                if (mx, my) != (px, py)
            ):
                continue
            choice = (lx, ly, anchor, leader)
            break
        lx, ly, anchor, leader = choice
        left = lx - width / 2 if anchor == "middle" else lx if anchor == "start" else lx - width
        placed.append((left, ly - _TEXT_H + 3, left + width, ly + 3))
        out.append(_Label(lx, ly, text, css, anchor, (px, py) if leader else None))
    return out


def figure(results: dict[str, Any]) -> str:
    """`exposure-curve.svg`: one panel per profile, x = lost in the first hour, y = refused."""
    res = results["results"]
    short = {"b1": "B1", "b2": "B2 static", "doorman": "Doorman", "b3": "B3"}
    y_top = _nice_top(max(res[p][k]["refused"]["mean"] for p in res for k in res[p]))
    width = _LEFT + 3 * _PANEL_W + 2 * _GAP + 24
    height = _TOP + _PANEL_H + 52
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}"'
        f' width="{width}" height="{height}" role="img"'
        ' aria-labelledby="t d" font-family="system-ui, -apple-system, Segoe UI, sans-serif">',
        '<title id="t">What a compromised PEP takes against what each design refuses</title>',
        '<desc id="d">Three panels, one per demand profile. X: share of the pool lost in the'
        " first hour after a PEP is compromised. Y: share of honest demand refused. AgentIAM's"
        " points, one per share, are joined by a line; the baselines are single points."
        " The numbers are in exposure.md.</desc>",
        "<style>",
        ".bg{fill:#ffffff}.ink{fill:#191919}.ink2{fill:#666666}.grid{stroke:#e7e7e7}"
        f".axis{{stroke:#c2c2c2}}.al{{stroke:{_BLUE[0]};fill:none}}"
        f".ad{{fill:{_BLUE[0]};stroke:#ffffff}}.b{{fill:{_ORANGE[0]};stroke:#ffffff}}"
        ".halo{paint-order:stroke;stroke:#ffffff;stroke-width:4px;stroke-linejoin:round}",
        "@media (prefers-color-scheme: dark){.bg{fill:#191919}.ink{fill:#efefef}"
        ".ink2{fill:#9c9c9c}.grid{stroke:#303030}.axis{stroke:#474747}"
        f".al{{stroke:{_BLUE[1]}}}.ad{{fill:{_BLUE[1]};stroke:#191919}}"
        f".b{{fill:{_ORANGE[1]};stroke:#191919}}.halo{{stroke:#191919}}}}",
        "text{font-size:12px}.title{font-size:15px;font-weight:600}.panel{font-size:13px;"
        "font-weight:600}.tick{font-variant-numeric:tabular-nums}",
        "</style>",
        f'<rect class="bg" width="{width}" height="{height}"/>',
        '<text class="ink title" x="16" y="26">What a compromised PEP takes, against what'
        " each design refuses</text>",
        # Legend: two series, and every mark is also labelled.
        '<line class="al" x1="16" y1="50" x2="40" y2="50" stroke-width="2"/>'
        '<circle class="ad" cx="28" cy="50" r="5" stroke-width="2"/>'
        '<text class="ink2" x="46" y="54">AgentIAM, one point per share</text>',
        '<circle class="b" cx="250" cy="50" r="5" stroke-width="2"/>'
        '<text class="ink2" x="260" y="54">Baselines</text>',
        '<text class="ink2" x="360" y="54">Lower-left is better on both axes</text>',
    ]
    for index, profile in enumerate(results["profiles"]):
        name = profile["name"]
        x0 = _LEFT + index * (_PANEL_W + _GAP)
        y0 = _TOP
        axis_y = y0 + _PANEL_H

        def sx(v: float, x0: int = x0) -> float:
            return x0 + v * _PANEL_W

        def sy(v: float, axis_y: int = axis_y) -> float:
            return axis_y - v / y_top * _PANEL_H

        out.append(
            f'<text class="ink panel" x="{x0}" y="{y0 - 12}">{name.capitalize()} demand</text>'
        )
        for tick in (0, 0.25, 0.5, 0.75, 1):
            out.append(
                f'<line class="grid" x1="{sx(tick):.1f}" y1="{y0}" x2="{sx(tick):.1f}"'
                f' y2="{axis_y}" stroke-width="1"/>'
                f'<text class="ink2 tick" x="{sx(tick):.1f}" y="{axis_y + 16}"'
                f' text-anchor="middle">{tick:.0%}</text>'
            )
        steps = round(y_top / 0.1)
        for k in range(steps + 1):
            v = k * y_top / steps
            out.append(
                f'<line class="grid" x1="{x0}" y1="{sy(v):.1f}" x2="{x0 + _PANEL_W}"'
                f' y2="{sy(v):.1f}" stroke-width="1"/>'
            )
            if index == 0:
                out.append(
                    f'<text class="ink2 tick" x="{x0 - 8}" y="{sy(v) + 4:.1f}"'
                    f' text-anchor="end">{v:.0%}</text>'
                )
        out.append(
            f'<line class="axis" x1="{x0}" y1="{axis_y}" x2="{x0 + _PANEL_W}"'
            f' y2="{axis_y}" stroke-width="1"/>'
        )

        shares = []
        for d in _agentiam(results):
            row = res[name][d["key"]]
            shares.append((sx(row["loss_3600"]["mean"]), sy(row["refused"]["mean"]), d, row))
        baselines = []
        for key, text in short.items():
            row = res[name][key]
            baselines.append((sx(row["loss_3600"]["mean"]), sy(row["refused"]["mean"]), text, row))
        markers = [(x, y) for x, y, _, _ in shares] + [(x, y) for x, y, _, _ in baselines]

        path = " ".join(
            f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y, _, _) in enumerate(shares)
        )
        out.append(f'<path class="al" d="{path}" stroke-width="2"/>')
        for x, y, text, row in baselines:
            out.append(
                f'<circle class="b" cx="{x:.1f}" cy="{y:.1f}" r="5" stroke-width="2">'
                f"<title>{text}: loses {_pct(row['loss_3600']['mean'])},"
                f" refuses {_pct(row['refused']['mean'])}</title></circle>"
            )
        for x, y, d, row in shares:
            out.append(
                f'<circle class="ad" cx="{x:.1f}" cy="{y:.1f}" r="5" stroke-width="2">'
                f"<title>AgentIAM, share {_share(d)}: loses {_pct(row['loss_3600']['mean'])},"
                f" refuses {_pct(row['refused']['mean'])}</title></circle>"
            )

        wanted = [(x, y, _share(d), "ink2") for x, y, d, _ in shares]
        wanted += [
            (x, y, text, "ink")
            for x, y, text in _clusters([(x, y, text) for x, y, text, _ in baselines])
        ]
        bounds = (x0 - 4.0, y0 - 2.0, x0 + _PANEL_W + 22.0, axis_y + 2.0)
        for label in _place(wanted, markers, bounds):
            if label.leader is not None:
                out.append(
                    f'<line class="axis" x1="{label.leader[0]:.1f}" y1="{label.leader[1] - 6:.1f}"'
                    f' x2="{label.x:.1f}" y2="{label.y + 3:.1f}" stroke-width="1"/>'
                )
            out.append(
                f'<text class="{label.css} halo" x="{label.x:.1f}" y="{label.y:.1f}"'
                f' text-anchor="{label.anchor}">{label.text}</text>'
            )
    middle = _LEFT + (3 * _PANEL_W + 2 * _GAP) / 2
    out += [
        f'<text class="ink2" x="{middle:.1f}" y="{_TOP + _PANEL_H + 40}" text-anchor="middle">'
        "Lost in the first hour after a PEP is compromised (share of the pool)</text>",
        f'<text class="ink2" transform="translate(18 {_TOP + _PANEL_H / 2}) rotate(-90)"'
        ' text-anchor="middle">Honest demand refused</text>',
        "</svg>",
        "",
    ]
    return "\n".join(out)


def build_parser() -> argparse.ArgumentParser:
    """`--render-only`, or nothing to run the model."""
    parser = argparse.ArgumentParser(
        prog="run_exposure_benchmark",
        description="What a compromised PEP takes under seven designs (BC-05, ADR-089).",
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="Re-render exposure.md and the figure from the committed exposure.json.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run (or reload) the results, then write the page and the figure."""
    args = build_parser().parse_args(argv)
    if args.render_only:
        results = json.loads(RESULTS.read_text(encoding="utf-8"))
    else:
        results = asyncio.run(measure())
        RESULTS.write_bytes((json.dumps(results, indent=2) + "\n").encode("utf-8"))
    OUTPUT.write_bytes(render(results).encode("utf-8"))
    FIGURE.write_bytes(figure(results).encode("utf-8"))
    print(f"wrote {OUTPUT.relative_to(_REPO_ROOT)} and {FIGURE.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
