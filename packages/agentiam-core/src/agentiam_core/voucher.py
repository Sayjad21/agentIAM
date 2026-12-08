"""Spend vouchers on the wire — spec 14 §4, ADR-096.

The ledger issues a lease of a witnessed budget a voucher. The PEP sends it with each request
that reserved spend against that lease, and the witness (the service that moves the money)
reads it before paying. One name, here, because three packages meet on it: the PEP writes the
header, the witness and the demo rail read it.
"""

from __future__ import annotations

from typing import Final

#: The header a PEP carries a lease's voucher in. Lower case, as HTTP/2 sends header names.
VOUCHER_HEADER: Final = "agentiam-voucher"
