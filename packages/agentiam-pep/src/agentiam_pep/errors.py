"""Errors raised by the PEP itself, as opposed to by the correctness core.

Mirrors `agentiam_sdk.errors` and `agentiam_controlplane.errors`: subclasses `AgentIAMError`
so a caller can catch one exception type across packages, and carries a `reason_code`.
"""

from __future__ import annotations

from agentiam_core.errors import AgentIAMError, ReasonCode


class PepError(AgentIAMError):
    """Base for every error originating in the PEP rather than the core."""


class ReservationInsufficientError(PepError):
    """`RESERVE` could not hold `amount` locally — spec 04 §4.2's `Insufficient` outcome.

    One reason code covers all three causes named in the spec — the lease left `active`,
    the caller is inside the clock-skew margin (`now >= expires_at - S`, spec 04 §9), or
    `remaining_local` is short — because the spec itself returns the same `Insufficient`
    for all three; the caller decides what to do next (trigger an async top-up, escalate,
    or simply deny), not this exception.
    """

    reason_code = ReasonCode.LEASE_UNAVAILABLE


class UnknownMandateError(PepError):
    """The ledger holds no budget for this mandate — APICTA-02.

    Raised by a `LedgerClient` whose `ACQUIRE` found no budget row, so the pool can tell a
    mandate nobody funded from a ledger it could not reach. The two were one exception
    (`NoResultFound` and a dead socket both landed in `acquire_failures`), and the pool must
    treat them oppositely: an outage is retried on the next request, an unknown mandate is
    refused.
    """

    reason_code = ReasonCode.MANDATE_UNKNOWN


class ShareCappedError(PepError):
    """The ledger refused this PEP's login: it has drawn its share of the pool — BC-03.

    Raised by a `LedgerClient` whose `ACQUIRE` came back `capped` (spec 04 §18.3). The pool
    still has budget, so this is neither an empty mandate (`None`, which marks it exhausted)
    nor an outage (counted in `acquire_failures`): the request is told to retry, and the
    mandate is not reported spent while other PEPs can still draw from it.
    """

    reason_code = ReasonCode.LEASE_UNAVAILABLE


__all__ = [
    "PepError",
    "ReservationInsufficientError",
    "ShareCappedError",
    "UnknownMandateError",
]
