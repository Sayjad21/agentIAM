"""Put the demo stack into a state worth looking at — T-057, `ROADMAP.md` M12.

`bootstrap_demo_secrets.py` stops at "the containers can start and enforce something real".
This is the next step: a mandate with an actual budget, a delegation tree with agents that
differ from each other, and enough traffic through the PEP that every console page has
something on it.

**Why this exists at all.** Every console page rendered correctly and was empty on a fresh
install, and that is what let two critical defects sit unnoticed — the PEP never primed its
lease pool, and it evaluated no token caveats. Both were found by hand-building this
scenario in a scratchpad. A committed version is the difference between "the pages work"
and "the pages show the product working".

Two phases, because the PEP binds its mandate at boot (ADR-056):

* ``python scripts/seed_demo.py --out /secrets`` — **before the PEP starts.** Creates the
  budget pool, mints the token chain, writes them next to the bootstrap credentials. Runs
  as a one-shot compose service between ``migrate`` and ``pep``, the same shape
  ``bootstrap`` already uses.
* ``python scripts/seed_demo.py --drive --tokens /secrets/demo-tokens.json`` — **after the
  stack is healthy.** Sends the scenario's traffic through the PEP so decisions, budgets,
  the audit chain and the identity tree fill in.

**The mandate id is fixed, not random.** `docker-compose.demo.yml` has to name it in the
PEP's environment before this script has run, so the two must agree on a constant. It also
makes the seed idempotent and the printed console URLs stable between runs, which matters
when the thing you are demonstrating is a URL you typed into a slide.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import Sequence

    from agentiam_core.models import Mandate

#: Named in `docker-compose.demo.yml` before this script runs, so it cannot be random.
DEMO_MANDATE_ID: Final = uuid.UUID("d0d0d0d0-0000-4000-8000-000000000001")
DEMO_TASK_ID: Final = uuid.UUID("d0d0d0d0-0000-4000-8000-000000000002")

#: `DEMO.md` beat 1's figure: "Procure 500 units, budget ৳500,000."
POOL_TOTAL: Final = Decimal("500000.0000")
DEMO_INTENT: Final = "Procure 500 units of packaging stock, budget BDT 500,000."

DEFAULT_TOKENS_FILE: Final = "demo-tokens.json"

#: The delegation tree. Each child is *strictly* narrower than the root, and they differ
#: from one another — agents that all held the same authority would demonstrate nothing.
#: `DEMO.md` beat 2 is "root spawns sub-agents, each node's scopes visibly smaller"; this is
#: that, with the ceilings that make beat 3 and beat 4 land.
_CHILDREN: Final[tuple[tuple[str, str, frozenset[str], Decimal], ...]] = (
    # Reads documents, spends nothing. Beat 3's "the doc-reader attempts a payment".
    ("agt-doc-reader", "reader", frozenset({"invoice:read", "vendor:read"}), Decimal("0.0000")),
    # Talks to vendors, cannot read invoices and cannot pay.
    ("agt-negotiator", "worker", frozenset({"vendor:read"}), Decimal("50000.0000")),
    # Pays, and cannot read anything.
    ("agt-payer", "payer", frozenset({"payment:initiate"}), Decimal("200000.0000")),
    # Checks the books: invoices only, no vendors, no money.
    ("agt-auditor", "reader", frozenset({"invoice:read"}), Decimal("0.0000")),
    # Reads an invoice and pays it — the only agent holding both, and a smaller ceiling.
    (
        "agt-treasury",
        "payer",
        frozenset({"invoice:read", "payment:initiate"}),
        Decimal("100000.0000"),
    ),
)

#: The levels below the root's children, to prove the tree is a tree and not a star. Each
#: entry narrows its parent — fewer scopes, a smaller ceiling, or both — which is the
#: attenuation invariant made visible. Parents are listed before their children.
#:
#: `agt-subcontractor` sits at **depth 3**, and that is the point of it: the signed corpus
#: bundle permits `payment:initiate` only `when amount <= 500000 && principal.depth <= 2`,
#: so its payments are refused by *Cedar* while its token is perfectly valid. Without it the
#: scenario has no POLICY_DENIED in it at all — the mandate's own ceiling and the policy's
#: are both 500,000, so no amount can be refused by one and not the other.
_DESCENDANTS: Final[tuple[tuple[str, str, str, frozenset[str], Decimal], ...]] = (
    ("agt-doc-reader", "agt-ocr-scanner", "reader", frozenset({"invoice:read"}), Decimal("0.0000")),
    (
        "agt-doc-reader",
        "agt-invoice-classifier",
        "reader",
        frozenset({"invoice:read"}),
        Decimal("0.0000"),
    ),
    (
        "agt-negotiator",
        "agt-quote-collector",
        "worker",
        frozenset({"vendor:read"}),
        Decimal("10000.0000"),
    ),
    (
        "agt-negotiator",
        "agt-price-checker",
        "worker",
        frozenset({"vendor:read"}),
        Decimal("10000.0000"),
    ),
    (
        "agt-payer",
        "agt-settlement",
        "payer",
        frozenset({"payment:initiate"}),
        Decimal("25000.0000"),
    ),
    (
        "agt-treasury",
        "agt-reconciler",
        "payer",
        frozenset({"payment:initiate"}),
        Decimal("20000.0000"),
    ),
    # Reads and pays like its parent, under a smaller ceiling — and every payment it makes
    # needs a human first (`_APPROVAL_REQUIRED`). Depth 2 and senior, so the policy permits
    # the payment; the approval requirement is the only thing holding it.
    (
        "agt-treasury",
        "agt-bulk-buyer",
        "payer",
        frozenset({"invoice:read", "payment:initiate"}),
        Decimal("80000.0000"),
    ),
    (
        "agt-settlement",
        "agt-subcontractor",
        "payer",
        frozenset({"payment:initiate"}),
        Decimal("5000.0000"),
    ),
)


#: Agents whose token carries a `RequiresApproval` caveat, and for which scopes. A call in
#: one of those scopes is not refused and not allowed: `decide()` returns ESCALATE, and the
#: PEP opens an entry in the escalation queue itself (`pep_service` wires
#: `LedgerEscalationSink`) and answers 403 `APPROVAL_REQUIRED` with the escalation's id.
#:
#: `decide()` honours the requirement only after the scope subset, every deny caveat, the
#: token's own Datalog and the Cedar policy have all passed, and it returns before the budget
#: step. So the held call must be one the agent could otherwise make, and it may be larger
#: than a lease. `tests/unit/test_seed_demo.py` pins each of those preconditions.
#:
#: The caveat covers a whole scope, not an amount: every payment this agent makes is held.
#: That is why it sits on its own agent rather than on `agt-treasury`, whose payments are
#: part of the ordinary green traffic.
_APPROVAL_REQUIRED: Final[dict[str, frozenset[str]]] = {
    "agt-bulk-buyer": frozenset({"payment:initiate"}),
}


def _mandate(now: datetime) -> Mandate:
    """The demo grant. Fixed ids so compose can name the mandate before this runs."""
    from agentiam_core.hashing import intent_hash
    from agentiam_core.models import Budget, Mandate

    return Mandate(
        mandate_id=DEMO_MANDATE_ID,
        task_id=DEMO_TASK_ID,
        principal_id="kc:11111111-1111-1111-1111-111111111111",
        intent_hash=intent_hash(DEMO_INTENT),
        scopes=frozenset({"invoice:read", "vendor:read", "payment:initiate"}),
        budget=Budget(spend_bdt=POOL_TOTAL, tool_calls=1000, rows_read=100_000),
        max_depth=4,
        not_before=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=8),
    )


async def _ensure_budget(database_url: str) -> bool:
    """Create the mandate's pool row if it is not already there. Returns True if created.

    Idempotent because compose re-runs one-shot services on every `up`, and because a
    second pool row for the same mandate would make `ACQUIRE`'s lookup ambiguous — it does
    `scalar_one()`, so two rows raise `MultipleResultsFound` rather than picking one.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine

    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.mandates import ensure_row
    from agentiam_controlplane.db.models import BudgetRow
    from agentiam_core.models import BudgetDimension

    engine = create_async_engine(database_url)
    try:
        factory = make_session_factory(engine)
        async with factory() as session, session.begin():
            # Before the early return, so a stack seeded before BC-04 learns which task the
            # mandate is for: the exposure graph finds a task's pool through it (spec 11).
            await ensure_row(session, DEMO_MANDATE_ID, now=datetime.now(UTC), task_id=DEMO_TASK_ID)
            existing = await session.execute(
                select(BudgetRow).where(
                    BudgetRow.mandate_id == DEMO_MANDATE_ID,
                    BudgetRow.dimension == BudgetDimension.SPEND_BDT.value,
                    BudgetRow.parent_budget_id.is_(None),
                )
            )
            if existing.scalar_one_or_none() is not None:
                return False
            session.add(
                BudgetRow(
                    mandate_id=DEMO_MANDATE_ID,
                    dimension=BudgetDimension.SPEND_BDT.value,
                    total=POOL_TOTAL,
                )
            )
        return True
    finally:
        await engine.dispose()


def _mint_chain(secrets: Path, now: datetime) -> dict[str, Any]:
    """Mint the root and its descendants against the bootstrap root key."""
    from biscuit_auth import Algorithm, PrivateKey, PublicKey

    from agentiam_core.attenuation import attenuate
    from agentiam_core.models import (
        BudgetCeiling,
        BudgetDimension,
        Caveat,
        RequiresApproval,
        ScopeSubset,
    )
    from agentiam_core.tokens import RootKeySet, mint_root, verify

    # biscuit-python has no `from_hex`, and `from_bytes` needs the algorithm explicitly —
    # the same stub-versus-runtime divergence `pep_service._root_keys` documents.
    # The `type: ignore`s are the ones `pep_service._root_keys` documents: biscuit-python's
    # bundled stubs declare `from_bytes(cls, data)` and omit `Algorithm` entirely, while the
    # runtime requires the algorithm as a second argument. Measured, not assumed.
    private_key = PrivateKey.from_bytes(  # type: ignore[call-arg]
        bytes.fromhex((secrets / "root_private_key.hex").read_text(encoding="utf-8").strip()),
        Algorithm.Ed25519,  # type: ignore[attr-defined]
    )
    public_hex = (secrets / "root_public_key.hex").read_text(encoding="utf-8").strip()
    key_set = RootKeySet(
        [
            PublicKey.from_bytes(  # type: ignore[call-arg]
                bytes.fromhex(public_hex),
                Algorithm.Ed25519,  # type: ignore[attr-defined]
            )
        ]
    )

    mandate = _mandate(now)
    root = mint_root(mandate, private_key)
    verified_root = verify(root, key_set, now=now)

    tokens: dict[str, str] = {"root": root}
    roles: dict[str, str] = {"root": "root"}
    for agent_id, role, scopes, ceiling in _CHILDREN:
        tokens[agent_id] = attenuate(
            verified_root,
            [
                ScopeSubset(scopes=scopes),
                BudgetCeiling(dimension=BudgetDimension.SPEND_BDT, value=ceiling),
            ],
            agent_id=agent_id,
            role=role,
        )
        roles[agent_id] = role

    for parent_id, agent_id, role, scopes, ceiling in _DESCENDANTS:
        parent = verify(tokens[parent_id], key_set, now=now)
        caveats: list[Caveat] = [
            ScopeSubset(scopes=scopes),
            BudgetCeiling(dimension=BudgetDimension.SPEND_BDT, value=ceiling),
        ]
        if agent_id in _APPROVAL_REQUIRED:
            caveats.append(RequiresApproval(scopes=_APPROVAL_REQUIRED[agent_id]))
        tokens[agent_id] = attenuate(
            parent,
            caveats,
            agent_id=agent_id,
            role=role,
        )
        roles[agent_id] = role

    return {
        "mandate_id": str(DEMO_MANDATE_ID),
        "task_id": str(DEMO_TASK_ID),
        "principal_id": mandate.principal_id,
        "intent": DEMO_INTENT,
        "pool_total": str(POOL_TOTAL),
        "roles": roles,
        "tokens": tokens,
    }


def seed(out: Path, database_url: str) -> int:
    """Phase one: budget row, token chain, tokens file."""
    created = asyncio.run(_ensure_budget(database_url))
    print(
        f"budget pool {POOL_TOTAL} for mandate {DEMO_MANDATE_ID}: "
        + ("created" if created else "already present")
    )

    out.mkdir(parents=True, exist_ok=True)
    payload = _mint_chain(out, datetime.now(UTC))
    (out / DEFAULT_TOKENS_FILE).write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"minted {len(payload['tokens'])} tokens -> {out / DEFAULT_TOKENS_FILE}")
    print(f"task id: {DEMO_TASK_ID}")
    return 0


_Call = tuple[str, str, str, str, dict[str, Any] | None]


def _read_invoice(label: str, who: str, invoice: str) -> _Call:
    return (label, who, "GET", f"/proxy/invoices/{invoice}", None)


def _read_vendor(label: str, who: str, vendor: str) -> _Call:
    return (label, who, "GET", f"/proxy/vendors/{vendor}", None)


def _pay(label: str, who: str, amount: str, account: str) -> _Call:
    return (
        label,
        who,
        "POST",
        "/proxy/payments",
        {"amount": amount, "recipient": {"account_id": account}},
    )


def _build_traffic() -> tuple[_Call, ...]:
    """The scenario's calls, in the order they are sent.

    Three parts. **Spawn**: every agent's first call, root first and then down the tree, so
    the identity tree grows one node at a time while `drive` pauses between them. **Work**:
    rounds of ordinary, allowed traffic from every agent that can do something. **Refusals**:
    a handful, one per distinct refusal layer, spread through the work rather than bunched.

    Payments stay well under the PEP's 5,000 lease (`pep_service.DEFAULT_LEASE_SIZE`): a
    request larger than the lease is refused with LEASE_UNAVAILABLE no matter how much the
    pool holds, which is not a refusal this demo is trying to show.
    """
    invoices = ("inv_001", "inv_002", "inv_003")
    vendors = ("ven_01", "ven_02")

    spawn: list[_Call] = [
        _read_invoice("root reads an invoice", "root", "inv_001"),
        _read_invoice("doc-reader reads an invoice", "agt-doc-reader", "inv_001"),
        _read_vendor("negotiator looks up a vendor", "agt-negotiator", "ven_01"),
        _pay("payer settles a small invoice", "agt-payer", "1250.0000", "acct_9001"),
        _read_invoice("auditor checks an invoice", "agt-auditor", "inv_003"),
        _read_invoice("treasury reads an invoice", "agt-treasury", "inv_002"),
        _read_invoice("ocr scanner reads an invoice", "agt-ocr-scanner", "inv_001"),
        _read_invoice("classifier reads an invoice", "agt-invoice-classifier", "inv_002"),
        _read_vendor("quote collector looks up a vendor", "agt-quote-collector", "ven_01"),
        _read_vendor("price checker looks up a vendor", "agt-price-checker", "ven_02"),
        _pay("settlement agent pays within its slice", "agt-settlement", "900.0000", "acct_9002"),
        _pay("reconciler clears a balance", "agt-reconciler", "450.0000", "acct_9005"),
        _read_invoice("bulk buyer reads an invoice", "agt-bulk-buyer", "inv_002"),
    ]

    work: list[_Call] = []
    for n in range(8):
        inv = invoices[n % len(invoices)]
        inv_next = invoices[(n + 1) % len(invoices)]
        ven = vendors[n % len(vendors)]
        ven_next = vendors[(n + 1) % len(vendors)]
        work += [
            _read_invoice("root reviews an invoice", "root", inv),
            _read_invoice("doc-reader reads an invoice", "agt-doc-reader", inv_next),
            _read_invoice("ocr scanner reads an invoice", "agt-ocr-scanner", inv),
            _read_vendor("quote collector looks up a vendor", "agt-quote-collector", ven),
            _pay("payer settles an invoice", "agt-payer", f"{1100 + 75 * n}.0000", "acct_9001"),
            _read_invoice("classifier reads an invoice", "agt-invoice-classifier", inv_next),
            _read_vendor("price checker looks up a vendor", "agt-price-checker", ven_next),
            _read_invoice("auditor checks an invoice", "agt-auditor", inv),
            _pay(
                "settlement agent pays a vendor",
                "agt-settlement",
                f"{600 + 40 * n}.0000",
                "acct_9002",
            ),
            _read_vendor("negotiator looks up a vendor", "agt-negotiator", ven),
            _read_invoice("treasury reads an invoice", "agt-treasury", inv),
            _pay("treasury pays an invoice", "agt-treasury", f"{1400 + 50 * n}.0000", "acct_9003"),
            _read_vendor("doc-reader checks a vendor", "agt-doc-reader", ven_next),
            _read_invoice("bulk buyer checks an invoice", "agt-bulk-buyer", inv_next),
            _pay(
                "reconciler clears a balance", "agt-reconciler", f"{350 + 25 * n}.0000", "acct_9005"
            ),
        ]

    # One line per refusal layer the system has, and no more — each is a different reason
    # code in the console, and the point is that they are rare against the work around them.
    refusals: list[tuple[int, _Call]] = [
        # Beat 3: the read-only agent attempts a payment. Refused by its own scope subset.
        (
            20,
            _pay("doc-reader attempts a payment", "agt-doc-reader", "1500.0000", "acct_9001"),
        ),
        # Beat 4's shape: over the child's own ceiling, well under the mandate's.
        (
            45,
            _pay(
                "settlement agent exceeds its ceiling", "agt-settlement", "30000.0000", "acct_9002"
            ),
        ),
        # Over the *mandate's* own ceiling, so the token refuses it before Cedar is consulted.
        (
            70,
            _pay("root attempts more than the mandate grants", "root", "600000.0000", "acct_9003"),
        ),
        # Depth 3, and the signed bundle permits payments only at `principal.depth <= 2`. The
        # token is entirely valid; this is the *policy* layer refusing. It is also the
        # sub-contractor's only call — it holds nothing else — so it is what spawns it.
        (
            95,
            _pay(
                "sub-contractor is too deep for the policy",
                "agt-subcontractor",
                "100.0000",
                "acct_9004",
            ),
        ),
    ]
    # Not a refusal: held for a human. The bulk buyer's token requires approval for every
    # payment, so the PEP opens an escalation and answers 403 APPROVAL_REQUIRED. 75,000 is
    # inside its 80,000 ceiling and the policy's limits — it is refused by nothing else.
    held = (
        57,
        _pay("bulk buyer places a large order", "agt-bulk-buyer", "75000.0000", "acct_1001"),
    )
    for offset, (at, call) in enumerate(sorted([*refusals, held], key=lambda item: item[0])):
        work.insert(at + offset, call)

    return (*spawn, *work)


#: The traffic. Each line is (label, token, method, path, body). Chosen so every console page
#: has something to show: mostly allows, and one of each distinct refusal — a scope
#: refusal, a caveat-ceiling refusal, the **mandate's own** ceiling, and a policy refusal.
#:
#: The last two were one line in the console until TODO item 17 — the mandate's own
#: per-request ceiling reported `BUDGET_EXHAUSTED_CAVEAT`, so "root attempts more than the
#: mandate grants" and "settlement agent exceeds its ceiling" read as the same refusal. They
#: are not: one is an agent narrowing itself, the other is the grant it never had.
_TRAFFIC: Final[tuple[_Call, ...]] = _build_traffic()

#: Seconds `drive` waits before an agent's first call. The identity tree pushes a diff every
#: 3 s (`tree_api`), so anything shorter lands several agents in one frame and the tree
#: appears at once instead of growing.
DEFAULT_SPAWN_DELAY_S: Final = 3.5
#: Seconds between every other call, so the decision stream scrolls rather than jumps.
DEFAULT_CALL_DELAY_S: Final = 0.3


def _is_held(who: str, method: str) -> bool:
    """Whether this call is the one the PEP holds for a human (`_APPROVAL_REQUIRED`)."""
    return who in _APPROVAL_REQUIRED and method == "POST"


async def _complete_held_call(
    call: _Call,
    *,
    token: str,
    key_file: Path,
    pep_url: str,
    control_plane_url: str,
    console_url: str,
    timeout_s: float,
) -> int:
    """APICTA-03's beat: the agent asks, waits for a human, and finishes on what was granted.

    Goes through the SDK rather than raw HTTP because that is the claim — an agent holding
    only its own token collects the elevated one and retries by itself. `fit_to_grant` is on:
    if the approver lowered the amount, the agent pays what it was allowed, not nothing.
    """
    from biscuit_auth import Algorithm, PublicKey

    from agentiam_core.tokens import RootKeySet
    from agentiam_sdk import AgentIAM, EscalationError, EscalationWaitTimeout

    label, who, method, path, body = call
    key_set = RootKeySet(
        [
            PublicKey.from_bytes(  # type: ignore[call-arg]
                bytes.fromhex(key_file.read_text(encoding="utf-8").strip()),
                Algorithm.Ed25519,  # type: ignore[attr-defined]
            )
        ]
    )
    agent = AgentIAM(
        token=token, key_set=key_set, agent_id=who, control_plane_url=control_plane_url
    )
    amount = (body or {}).get("amount")
    print(f"\n{who} asks for {amount} and waits for a human ({label}).")
    print(f"  approve it: {console_url}/escalations  — sign in as Tanvir Ahmed (CFO);")
    print("  lower the amount if you like, the agent pays what it is granted.")
    try:
        response = await agent.call_with_escalation_wait(
            method, f"{pep_url}{path}", json=body, timeout_s=timeout_s, fit_to_grant=True
        )
    except EscalationWaitTimeout as exc:
        print(f"  gave up after {timeout_s:.0f}s; escalation {exc.escalation_id} is still open")
        return 1
    except EscalationError as exc:
        # A denial or an expiry is a human's answer, and the demo shows it as one.
        print(f"  {type(exc).__name__}: {exc}")
        return 0
    try:
        sent = json.loads(response.request.content or b"{}").get("amount")
    except ValueError:
        sent = None
    outcome = "completed" if response.is_success else "refused"
    print(f"  approved; {who} retried with the elevated token for {sent}: {outcome}")
    print(f"  ({response.status_code} {response.text[:120]})")
    return 0 if response.is_success else 1


def drive(
    tokens_file: Path,
    pep_url: str,
    control_plane_url: str,
    *,
    spawn_delay: float = DEFAULT_SPAWN_DELAY_S,
    call_delay: float = DEFAULT_CALL_DELAY_S,
    await_approval_s: float = 0.0,
    control_plane_api_url: str | None = None,
) -> int:
    """Phase two: send the scenario's traffic so the console pages have content.

    Paced on purpose. Open the identity tree before running this and each agent appears as
    it makes its first call; ``spawn_delay=0, call_delay=0`` sends everything at once.

    With ``await_approval_s`` the held payment is taken out of the stream and sent last,
    through the SDK, which then waits up to that long for someone to approve it in the
    console and completes it by itself (APICTA-03). ``control_plane_api_url`` is where the
    agent polls, when that differs from the address a browser uses (inside compose).
    """
    import time

    import httpx

    payload = json.loads(tokens_file.read_text(encoding="utf-8"))
    tokens = payload["tokens"]

    print(f"driving {len(_TRAFFIC)} calls through {pep_url}")
    print(f"  watch: {control_plane_url}/identity-tree?task_id={payload['task_id']}\n")
    outcomes: dict[str, int] = {}
    spawned: set[str] = set()
    escalations: list[str] = []
    unqueued: list[str] = []
    deferred: _Call | None = None
    with httpx.Client(timeout=30.0) as client:
        for label, who, method, path, body in _TRAFFIC:
            if await_approval_s > 0 and _is_held(who, method):
                deferred = (label, who, method, path, body)
                continue
            if who not in spawned:
                if spawned and spawn_delay > 0:
                    time.sleep(spawn_delay)
                spawned.add(who)
                print(f"  -- spawn {who}")
            elif call_delay > 0:
                time.sleep(call_delay)
            response = client.request(
                method,
                f"{pep_url}{path}",
                headers={"Authorization": f"Bearer {tokens[who]}"},
                json=body,
            )
            try:
                reason = response.json().get("reason_code", "OK")
            except ValueError:
                reason = "OK"
            if reason == "APPROVAL_REQUIRED":
                verdict = "held "
                escalation_id = response.json().get("escalation_id")
                # Without an id the PEP asked nobody: no sink is wired, and the queue will
                # be empty. That is a broken demo, not a quirk, so it is reported as one.
                if escalation_id:
                    escalations.append(f"{label}: {escalation_id}")
                else:
                    unqueued.append(label)
            else:
                verdict = "allow" if response.is_success else "deny "
            outcomes[reason] = outcomes.get(reason, 0) + 1
            print(f"  {verdict} {response.status_code}  {label:44s} {reason}")

    print("\nescalations opened by the PEP:")
    for line in escalations or ["(none)"]:
        print(f"  {line}")

    print("\noutcomes: " + ", ".join(f"{k}={v}" for k, v in sorted(outcomes.items())))
    print("\nNow look at:")
    print(f"  {control_plane_url}/                      overview")
    print(f"  {control_plane_url}/decisions             every call above")
    print(f"  {control_plane_url}/budgets               the pool moving")
    print(f"  {control_plane_url}/identity-tree?task_id={payload['task_id']}")
    print(f"  {control_plane_url}/escalations           approve one (sign in as the CFO)")
    if unqueued:
        print(
            "\nERROR: the PEP held these for approval but opened no escalation — is "
            "`escalation_sink` wired in pep_service? " + "; ".join(unqueued)
        )
        return 1
    if deferred is not None:
        return asyncio.run(
            _complete_held_call(
                deferred,
                token=tokens[deferred[1]],
                key_file=tokens_file.parent / "root_public_key.hex",
                pep_url=pep_url,
                control_plane_url=control_plane_api_url or control_plane_url,
                console_url=control_plane_url,
                timeout_s=await_approval_s,
            )
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI. Separate from `main` so it can be tested without side effects."""
    parser = argparse.ArgumentParser(
        prog="seed_demo", description="Seed and drive the AgentIAM demo scenario (T-057)."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=_REPO_ROOT / "deploy" / "demo-secrets",
        help="Where the bootstrap credentials live; the tokens file is written beside them.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Ledger DSN. Defaults to $DATABASE_URL, then the compose service name.",
    )
    parser.add_argument(
        "--drive",
        action="store_true",
        help="Send the scenario's traffic through a running PEP instead of seeding.",
    )
    parser.add_argument("--pep-url", default="http://localhost:8082")
    parser.add_argument(
        "--spawn-delay",
        type=float,
        default=DEFAULT_SPAWN_DELAY_S,
        help="Seconds to pause before each agent's first call, so the tree grows visibly.",
    )
    parser.add_argument(
        "--call-delay",
        type=float,
        default=DEFAULT_CALL_DELAY_S,
        help="Seconds between the other calls. 0 with --spawn-delay 0 sends all at once.",
    )
    parser.add_argument("--control-plane-url", default="http://localhost:8000")
    parser.add_argument(
        "--control-plane-api-url",
        default=None,
        help="Where the agent polls its escalation, if not --control-plane-url (in compose).",
    )
    parser.add_argument(
        "--await-approval",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="Send the held payment last and wait this long for it to be approved, then "
        "let the agent complete it on what was granted. 0 leaves it pending.",
    )
    parser.add_argument(
        "--tokens",
        type=Path,
        default=None,
        help=f"The tokens file --drive reads. Defaults to <--out>/{DEFAULT_TOKENS_FILE}.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Seed the scenario, or drive it. Returns the process exit code."""
    import os

    args = build_parser().parse_args(argv)

    if args.drive:
        return drive(
            args.tokens or (args.out / DEFAULT_TOKENS_FILE),
            args.pep_url.rstrip("/"),
            args.control_plane_url.rstrip("/"),
            spawn_delay=args.spawn_delay,
            call_delay=args.call_delay,
            await_approval_s=args.await_approval,
            control_plane_api_url=(
                args.control_plane_api_url.rstrip("/") if args.control_plane_api_url else None
            ),
        )

    database_url = (
        args.database_url
        or os.environ.get("DATABASE_URL")
        or "postgresql+asyncpg://agentiam:agentiam@postgres:5432/agentiam"
    )
    return seed(args.out, database_url)


if __name__ == "__main__":
    raise SystemExit(main())
