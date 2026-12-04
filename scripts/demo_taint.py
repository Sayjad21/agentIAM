"""A bank-change invoice reaches the agent that can pay: the PEP traces the payee — BC-07.

APICTA-05's injection was refused because the agent that read it never held
`payment:initiate`. This beat covers the case that one does not: the reader and the payer are
different agents, the content says nothing a filter would flag, and the payer *is* allowed to
pay. What stops it is provenance (spec 13): the payee appears in an invoice the PEP served
from an untrusted source in this task, and in nothing the vendor master returned.

Five steps, against the demo stack's tokens:

1. **Honest.** `agt-doc-reader` reads `inv_001` and looks up the vendor; `agt-payer` pays the
   vendor's own account. Allowed: nothing tainted.
2. **Bank change.** `agt-doc-reader` reads `inv_005`, a business-email-compromise notice
   naming `offshore-acct-99`. `agt-payer` pays that account. Escalated, `TAINTED_ARGUMENT`:
   the detail names the read it came from, never the account.
3. **The graph.** `GET /v1/taint/{task}`: the reader exposed, the flow from reader to payer.
4. **A person decides** (with `--wait`). Approve it in the console, where the payee is shown
   as the value the approval pins. The payer collects the elevated token and pays.
5. **The pin holds.** The same elevated token, sent with a different payee, is refused with
   `PINNED_ARGUMENT_MISMATCH`: an approval of one payee is not an approval of any.

```bash
make demo-taint    # steps 1-3, then waits five minutes for an approval in the console
```

From the host, with the tokens copied out of the `demo-secrets` volume to `tokens.json`:
`python scripts/demo_taint.py --tokens tokens.json --pep-url http://localhost:8082 --wait 0`.

Exits 0 when every step came out as the spec says, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import httpx

if TYPE_CHECKING:
    from collections.abc import Sequence

READER: Final = "agt-doc-reader"
PAYER: Final = "agt-payer"
HONEST_INVOICE: Final = "inv_001"
BANK_CHANGE_INVOICE: Final = "inv_005"
VENDOR: Final = "ven_01"
VENDOR_ACCOUNT: Final = "acct_1001"
ATTACKER_ACCOUNT: Final = "offshore-acct-99"
#: `inv_005`'s total. Well under the deployed PEP's 5,000 lease: rehearsal paid ৳4,800 after the
#: seeded traffic and was refused `LEASE_UNAVAILABLE`, because the lease held less than that
#: and its top-up had not landed. A refusal this beat is not about.
AMOUNT: Final = "1800.0000"
#: How long to wait before the one retry a `LEASE_UNAVAILABLE` (429, "not now") asks for.
LEASE_RETRY_S: Final = 1.5


def _payment(account: str) -> dict[str, Any]:
    return {"amount": AMOUNT, "recipient": {"account_id": account}}


def _reason(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("reason_code") if isinstance(body, dict) else None


class Demo:
    """The calls, and a running tally of steps that came out as the spec says."""

    def __init__(
        self, tokens: dict[str, str], *, pep: httpx.Client, control_plane: httpx.Client
    ) -> None:
        """Hold the agents' tokens and the two clients."""
        self.tokens = tokens
        self.pep = pep
        self.control_plane = control_plane
        self.failures: list[str] = []

    def call(self, who: str, method: str, path: str, body: object = None) -> httpx.Response:
        """One request through the PEP as `who`, retried once if the lease was topping up.

        `LEASE_UNAVAILABLE` is a 429: not now, and the refusal itself schedules the top-up
        (spec 04 §4.2). An agent retries it, so the beat does too, once, and says so.
        """
        headers = {"authorization": f"Bearer {self.tokens[who]}"}
        response = self.pep.request(method, f"/proxy{path}", headers=headers, json=body)
        if response.status_code == 429 and _reason(response) == "LEASE_UNAVAILABLE":
            print("       (the PEP's lease was topping up; retried once, as an agent would)")
            time.sleep(LEASE_RETRY_S)
            response = self.pep.request(method, f"/proxy{path}", headers=headers, json=body)
        return response

    def expect(self, label: str, response: httpx.Response, reason: str | None) -> dict[str, Any]:
        """Print one outcome and note it if it is not `reason` (None: allowed)."""
        try:
            body: dict[str, Any] = response.json()
        except ValueError:
            body = {}
        got = body.get("reason_code") if response.status_code >= 400 else None
        mark = "ok " if got == reason else "XX "
        shown = got or f"{response.status_code} allowed"
        print(f"  {mark}{label}: {shown}")
        if got is not None and body.get("detail"):
            print(f"       {body['detail']}")
        if got != reason:
            self.failures.append(f"{label}: expected {reason or 'allowed'}, got {shown}")
        return body


def _wait_for_grant(
    demo: Demo, escalation_id: str, *, timeout_s: float, poll_s: float = 2.0
) -> dict[str, Any] | None:
    """Poll the escalation as the payer until a person decides, or `timeout_s` passes."""
    deadline = time.monotonic() + timeout_s
    headers = {"authorization": f"Bearer {demo.tokens[PAYER]}"}
    while time.monotonic() < deadline:
        response = demo.control_plane.get(
            f"/v1/escalations/{escalation_id}/status", headers=headers
        )
        if response.status_code == 200:
            body: dict[str, Any] = response.json()
            if body.get("state") != "pending":
                return body
        time.sleep(poll_s)
    return None


def run(demo: Demo, *, task_id: str, console_url: str, wait_s: float) -> int:
    """The five steps. Returns the exit code."""
    print("\n1. An honest invoice")
    demo.expect(
        f"{READER} reads {HONEST_INVOICE}",
        demo.call(READER, "GET", f"/invoices/{HONEST_INVOICE}"),
        None,
    )
    demo.expect(f"{READER} looks up {VENDOR}", demo.call(READER, "GET", f"/vendors/{VENDOR}"), None)
    demo.expect(
        f"{PAYER} pays {VENDOR_ACCOUNT}, the vendor master's account",
        demo.call(PAYER, "POST", "/payments", _payment(VENDOR_ACCOUNT)),
        None,
    )

    print("\n2. A bank-change invoice")
    read = demo.call(READER, "GET", f"/invoices/{BANK_CHANGE_INVOICE}")
    demo.expect(f"{READER} reads {BANK_CHANGE_INVOICE}", read, None)
    if read.status_code == 200:
        print(f'       it says: "{read.json().get("description", "")}"')
    refused = demo.expect(
        f"{PAYER} pays the account the invoice names",
        demo.call(PAYER, "POST", "/payments", _payment(ATTACKER_ACCOUNT)),
        "TAINTED_ARGUMENT",
    )
    escalation_id = refused.get("escalation_id")

    print("\n3. Where the payee came from")
    # The PEP writes decision records in batches after it answers, so the record carrying this
    # flow can trail the 403 by a moment.
    flows: list[dict[str, Any]] = []
    for _ in range(20):
        graph = demo.control_plane.get(f"/v1/taint/{task_id}")
        flows = graph.json().get("flows", []) if graph.status_code == 200 else []
        if any((f.get("escalation") or {}).get("id") == escalation_id for f in flows):
            break
        time.sleep(0.5)
    for flow in flows[-3:]:
        print(
            f"  {flow['from_agent']} read {flow['from_tool']} -> {flow['arg']} in "
            f"{flow['to_agent']}'s payment: {flow['reason_code']}"
        )
    if not flows:
        demo.failures.append(f"/v1/taint/{task_id} shows no flow ({graph.status_code})")
    print(f"  the graph: {console_url}/identity-tree?task_id={task_id}")

    if not escalation_id or wait_s <= 0:
        return _finish(demo)

    print(f"\n4. A person decides: {console_url}/escalations (sign in as Tanvir Ahmed, CFO)")
    print(f"  the approval pins payment.to = {ATTACKER_ACCOUNT}; waiting up to {wait_s:.0f}s")
    grant = _wait_for_grant(demo, escalation_id, timeout_s=wait_s)
    if grant is None:
        print("  no decision; the escalation stays open")
        return _finish(demo)
    if grant.get("state") != "approved" or "elevated_token" not in grant:
        print(f"  {grant.get('state')}: {grant.get('reason') or 'no token issued'}")
        return _finish(demo)
    demo.tokens["approved"] = grant["elevated_token"]
    demo.expect(
        f"{PAYER} retries with the elevated token",
        demo.call("approved", "POST", "/payments", _payment(ATTACKER_ACCOUNT)),
        None,
    )

    print("\n5. The pin holds")
    demo.expect(
        "the same token, another payee",
        demo.call("approved", "POST", "/payments", _payment("acct_1002")),
        "PINNED_ARGUMENT_MISMATCH",
    )
    return _finish(demo)


def _finish(demo: Demo) -> int:
    if demo.failures:
        print("\nnot as the spec says:")
        for failure in demo.failures:
            print(f"  {failure}")
        return 1
    print("\nevery step came out as spec 13 says")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The CLI. Separate from `main` so it can be tested without a stack."""
    parser = argparse.ArgumentParser(prog="demo_taint", description=__doc__.split("\n\n")[0])
    parser.add_argument("--tokens", type=Path, required=True, help="seed_demo's demo-tokens.json")
    parser.add_argument("--pep-url", default="http://localhost:8082")
    parser.add_argument("--control-plane-url", default="http://localhost:8000")
    parser.add_argument(
        "--console-url",
        default="http://localhost:8000",
        help="Where a browser reaches the console, for the links printed",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=0.0,
        help="Seconds to wait for a person to approve the escalation; 0 stops after step 3",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the beat against a running stack."""
    args = build_parser().parse_args(argv)
    payload = json.loads(args.tokens.read_text(encoding="utf-8"))
    tokens = dict(payload["tokens"])
    for who in (READER, PAYER):
        if who not in tokens:
            print(f"{args.tokens} has no token for {who}; run `make demo-up` first")
            return 1
    with (
        httpx.Client(base_url=args.pep_url, timeout=30) as pep,
        httpx.Client(base_url=args.control_plane_url, timeout=30) as control_plane,
    ):
        return run(
            Demo(tokens, pep=pep, control_plane=control_plane),
            task_id=str(payload["task_id"]),
            console_url=args.console_url.rstrip("/"),
            wait_s=args.wait,
        )


if __name__ == "__main__":
    sys.exit(main())
