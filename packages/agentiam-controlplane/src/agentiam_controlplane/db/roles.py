"""Database logins for PEPs — BC-01, spec 04 §18, ADR-085.

A PEP connects to Postgres as **its own login**, a member of the group role `agentiam_pep`.
Migration `0011` creates the group and grants it the ledger's three functions and nothing
else on the ledger tables; this module creates the per-PEP logins and attaches them. It runs
as the schema owner, after migrations, from `scripts/provision_db_roles.py`.

Logins are cluster-wide objects with passwords, so they are provisioned from deployment
configuration rather than by a migration: a migration is code anyone can read, and the group
it creates is dropped and recreated by a downgrade/upgrade cycle while the logins persist.
That is also why `provision_pep_login` re-grants membership every time it runs.
"""

from __future__ import annotations

import re
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: The group every PEP login belongs to. Created by migration `0011`; `NOLOGIN`.
PEP_GROUP_ROLE: Final = "agentiam_pep"

#: A login name we are willing to put in DDL: a plain lower-case Postgres identifier. Anything
#: else is refused rather than quoted, so a deployment typo cannot become a surprising role.
_LOGIN_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")

#: Names a PEP login must never take: the group itself, and the built-in superuser.
_RESERVED: Final = frozenset({PEP_GROUP_ROLE, "postgres"})


def validate_login_name(name: str) -> str:
    """Return `name` if it is usable as a PEP login, else raise `ValueError`."""
    if not _LOGIN_NAME.fullmatch(name):
        raise ValueError(
            f"PEP login name {name!r} must be a lower-case identifier: letters, digits and "
            "underscores, starting with a letter or underscore, at most 63 characters"
        )
    if name in _RESERVED:
        raise ValueError(f"{name!r} is reserved and cannot be a PEP login")
    return name


async def provision_pep_login(session: AsyncSession, *, name: str, password: str) -> None:
    """Create or update the login `name`, set its password, and make it a PEP.

    Idempotent: an existing login keeps its identity, gets `password`, and is (re)granted
    membership of `agentiam_pep`. Refuses to touch a login that is a superuser or can create
    roles, so a misconfigured name cannot quietly demote an administrator's password.

    The DDL is built by the server's own `format('%I', '%L')`, so the password is quoted by
    Postgres rather than by string concatenation here: utility statements take no bind
    parameters, and this is the one place a secret meets SQL text.

    Raises:
        ValueError: `name` is not a valid login name, `password` is empty, or `name` is an
            existing privileged role.
    """
    validate_login_name(name)
    if not password:
        raise ValueError(f"PEP login {name!r} needs a non-empty password")

    async with session.begin():
        existing = (
            await session.execute(
                text("SELECT rolsuper, rolcreaterole FROM pg_roles WHERE rolname = :name"),
                {"name": name},
            )
        ).one_or_none()
        if existing is not None and (existing.rolsuper or existing.rolcreaterole):
            raise ValueError(f"{name!r} is a privileged role and cannot be provisioned as a PEP")

        verb = "ALTER" if existing is not None else "CREATE"
        statement = await session.scalar(
            text(
                f"SELECT format('{verb} ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "INHERIT PASSWORD %L', CAST(:name AS text), CAST(:password AS text))"
            ),
            {"name": name, "password": password},
        )
        await session.execute(text(str(statement)))
        grant = await session.scalar(
            text("SELECT format('GRANT %I TO %I', CAST(:group AS text), CAST(:name AS text))"),
            {"group": PEP_GROUP_ROLE, "name": name},
        )
        await session.execute(text(str(grant)))
