"""Create one Postgres login per PEP — BC-01, spec 04 §18, ADR-085.

Runs after `alembic upgrade head`, as the schema owner, in the same one-shot container or job
that migrates: migration `0011` creates the `agentiam_pep` group and its grants, and this
gives each PEP instance a login in that group. A PEP then connects with its own login, can call
`ledger_acquire`, `ledger_release` and `ledger_commit_batch`, and cannot write the ledger
tables. One login per instance is what lets the ledger refuse a PEP that releases or settles
a lease another PEP holds (§18.1 rule 3).

The logins come from deployment configuration, never from a migration (`roles.py` says why):

    AGENTIAM_PEP_DB_LOGINS="pep_1=<password>,pep_conc_a=<password>"

Comma-separated `name=password` pairs. A name is a lower-case Postgres identifier (`pep_1`,
not `pep-1`: the PEP's *id* keeps its hyphen, its *login* cannot). Running it again is safe:
an existing login keeps its identity, takes the password given, and is re-granted the group,
which a downgrade/upgrade cycle drops.

Prints the names it provisioned, never a password.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import TYPE_CHECKING, Final

from sqlalchemy.exc import SQLAlchemyError

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.roles import provision_pep_login, validate_login_name

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Matches `docker-compose.yml`'s defaults, like the other scripts.
DEFAULT_DATABASE_URL: Final = "postgresql+asyncpg://agentiam:agentiam@localhost:5432/agentiam"

#: Where the logins are read from.
LOGINS_ENV: Final = "AGENTIAM_PEP_DB_LOGINS"

#: Exit codes: "the configuration is wrong" is not "the database could not be reached".
EXIT_OK: Final = 0
EXIT_CONFIG: Final = 1
EXIT_UNAVAILABLE: Final = 2


def parse_logins(raw: str) -> dict[str, str]:
    """Parse `name=password[,name=password...]` into an ordered mapping.

    Raises:
        ValueError: An entry has no `=`, an empty password, an unusable name, or a name that
            appears twice. Refused rather than guessed at: a typo here is a PEP that cannot
            reach its ledger, found at boot instead of at the first request.
    """
    logins: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, separator, password = entry.partition("=")
        name = name.strip()
        if not separator:
            raise ValueError(f"{LOGINS_ENV} entry {name!r} has no '=password'")
        validate_login_name(name)
        if not password:
            raise ValueError(f"{LOGINS_ENV} entry {name!r} has an empty password")
        if name in logins:
            raise ValueError(f"{LOGINS_ENV} names {name!r} twice")
        logins[name] = password
    return logins


async def provision(database_url: str, logins: dict[str, str]) -> None:
    """Provision every login in `logins` against `database_url`, which must be the owner's."""
    engine = make_engine(database_url)
    try:
        factory = make_session_factory(engine)
        for name, password in logins.items():
            async with factory() as session:
                await provision_pep_login(session, name=name, password=password)
    finally:
        await engine.dispose()


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="provision_db_roles",
        description="Create or update one Postgres login per PEP (BC-01, spec 04 §18).",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL),
        help="The schema owner's Postgres URL. Defaults to $DATABASE_URL.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Read the logins from the environment and provision them."""
    args = _parse(argv)
    try:
        logins = parse_logins(os.environ.get(LOGINS_ENV, ""))
    except ValueError as exc:
        print(f"provision_db_roles: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not logins:
        # Not an error: a deployment whose PEPs still use the owner login (the dev
        # `serve_pep.py` path) has nothing to provision. Said aloud so it is not mistaken
        # for a PEP that is restricted.
        print(f"provision_db_roles: {LOGINS_ENV} is empty; no PEP logins provisioned")
        return EXIT_OK
    try:
        asyncio.run(provision(args.database_url, logins))
    except ValueError as exc:
        print(f"provision_db_roles: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except (SQLAlchemyError, OSError) as exc:
        print(f"provision_db_roles: could not reach the database: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    print(f"provision_db_roles: PEP logins ready: {', '.join(logins)}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
