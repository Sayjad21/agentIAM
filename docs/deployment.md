# Deployment

Three ways to run AgentIAM, in increasing order of how much of the real system they show,
and the rollback procedure for the two that matter operationally.

| | Brings up | Use for |
|---|---|---|
| `make up` | Postgres, Redis, Keycloak | Local development against real infrastructure |
| `make demo-up` | The above + the built image, three ways (bootstrap, migrate, controlplane, pep, tools) | The one-command enforcement demo (NFR-8) |
| `kubectl apply -k deploy/k3s/` | The same deployable shape on a real orchestrator | Showing this runs outside Compose |

`deploy/k3s/README.md` covers bring-up, secret handling, and what is/is not proven for
the k3s manifests specifically. This document covers what neither of those does: image
provenance, rollback, and turning on a witnessed payment rail (§3).

---

## 1. Image provenance

`.github/workflows/release.yml` runs on `git push --tags` of a `v*` tag — never on an
ordinary push to `main` — and:

1. Builds the single image (`Dockerfile`, ADR-056 §5.1 — one image, three entrypoints
   selected by `command:`) and pushes it to `ghcr.io/sayjad21/agentiam` tagged both
   `vX.Y.Z` and `latest`. **Hardcoded, not `${{ github.repository }}`**: Docker/OCI image
   references must be lowercase, this repository's owner is `Sayjad21` (mixed case), and
   GitHub Actions' expression syntax has no `toLower()` — checked against GitHub's own
   documented function list rather than assumed, since guessing one wrong here would have
   shipped a release job that fails on every push with "invalid reference format."
2. Signs it **keylessly** with `cosign sign`: the job exchanges its short-lived GitHub
   OIDC token for a Fulcio certificate and logs the signature to the public Rekor
   transparency log. No private signing key is generated, stored, or rotated anywhere in
   this repository or its secrets — the identity that did the signing is
   `https://github.com/Sayjad21/agentIAM/.github/workflows/release.yml@<ref>`, which
   `cosign verify` checks against, not a key anyone has to protect. **Note the case
   difference from the image path above**: the certificate identity comes from the OIDC
   token's `repository` claim, which carries the repository's real stored casing
   (`Sayjad21/agentIAM`, matching `git remote -v`), not the lowercased image reference —
   they are two different strings checked by two different mechanisms, and the workflow
   itself builds this one from the live `${{ github.repository }}` context value rather
   than hardcoding it, so it is always correct regardless of this document.
3. Attests the SBOM: `cosign attest --predicate docs/evidence/sbom.json --type
   cyclonedx` against the same digest. The attested predicate is the same CycloneDX file
   T-054 already produces and a judge can already open — not a second SBOM invented for
   this workflow.
4. **Verifies its own output in the same job**, immediately: `cosign verify` and `cosign
   verify-attestation` against the digest just pushed, using the identity above. A broken
   keyless setup fails the release rather than shipping a signature nobody can actually
   check.

A consumer verifies the same way, after `cosign` is installed:

```bash
IMAGE="ghcr.io/sayjad21/agentiam@sha256:<digest>"

cosign verify \
  --certificate-identity-regexp "^https://github.com/Sayjad21/agentIAM/.github/workflows/release.yml@.*$" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  "$IMAGE"

cosign verify-attestation \
  --type cyclonedx \
  --certificate-identity-regexp "^https://github.com/Sayjad21/agentIAM/.github/workflows/release.yml@.*$" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com" \
  "$IMAGE" | jq -r '.payload' | base64 -d | jq '.predicate'
```

**What this is not.** The workflow's YAML was parsed and its action version pins
(`docker/login-action@v4`, `docker/setup-buildx-action@v4`, `docker/build-push-action@v7`,
`sigstore/cosign-installer@v4.1.2`) were checked against the real GitHub API before being
written down — the same discipline that caught the missing `v` prefix on `trivy-action` in
T-055 — rather than guessed. It has not been exercised end to end: doing that needs a real
`vX.Y.Z` tag pushed to the real repository, which publishes a public package under the
project's real identity and is exactly the class of visible, hard-to-reverse action this
project's own working rules hold back for explicit confirmation before taking. State that
plainly rather than claim a measurement that was not made. A local dry run of the `cosign`
CLI syntax was also attempted and could not complete — this sandbox's network egress could
not reach GitHub's release-asset host to install the binary — so the flag syntax
(`--predicate`, `--type cyclonedx`, `--certificate-identity`, `--certificate-oidc-issuer`)
rests on cosign's documented stable interface, not a local invocation.

Using kustomize to point at a published image, once one exists:

```bash
kubectl kustomize deploy/k3s/ | \
  sed 's|agentiam:latest|ghcr.io/sayjad21/agentiam:vX.Y.Z|' | \
  kubectl apply -f -
```

---

## 2. Rollback

Two things can need rolling back independently: the **image** (application code) and the
**schema** (Alembic revision). They are not always the same operation.

### 2.1 Image rollback

```bash
# Compose — docker-compose.demo.yml always `build:`s from the checked-out source
# (verified: no service in it has an `image:` line), so a compose rollback is a source
# rollback, not an image-tag swap.
git checkout v1.2.2 -- Dockerfile packages/ scripts/
docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build

# k3s — this is the one that actually swaps a published, signed image by tag.
kubectl set image deployment/controlplane controlplane=ghcr.io/sayjad21/agentiam:v1.2.2 -n agentiam
kubectl set image deployment/pep pep=ghcr.io/sayjad21/agentiam:v1.2.2 -n agentiam
kubectl rollout status deployment/controlplane deployment/pep -n agentiam
```

**Is it safe to roll the image back without touching the schema?** Only when nothing
between the two versions changed what a query means, not just what columns exist. Every
migration under `packages/agentiam-controlplane/.../migrations/versions/` adds columns or
tables — additive at the DDL level — but `0004_budget_split.py` is the counter-example
worth naming explicitly: it does not just add the `allocated` column, it **changes the
pool invariant** old code enforces (`committed + leased <= total` becomes `committed +
leased + allocated <= total`). An image rolled back to before 0004, run against a database
still at 0004 or later, would compute the older, narrower invariant and could under-count
committed capacity if any allocation rows exist by then. **Check what the target
migration's own docstring says before assuming an image-only rollback is safe** — this
project's migrations document exactly this when it applies (0004's docstring is explicit),
rather than leaving it for the next reader to work out from the diff.

### 2.2 Schema rollback

```bash
kubectl run migrate-rollback -n agentiam --rm -i --restart=Never \
  --image=ghcr.io/sayjad21/agentiam:v1.2.2 \
  --command -- sh -c \
  "cd /app/packages/agentiam-controlplane && alembic downgrade <target-revision>"
```

`downgrade()` is implemented for every migration (0001 through 0007) — this is not a gap.
What it is not, is safe by default: `0004`'s `downgrade()` drops the `allocated`,
`parent_budget_id` and split-tracking columns outright, and its own docstring states the
consequence plainly — **"this destroys data, and there is no version of it that does
not"** — any allocation row, its leases, its settled reservations, and any reconciliation
anomaly referencing it is gone, not archived. Back up (`pg_dump`) before downgrading past
any revision whose docstring says the same.

### 2.3 The part that is not obvious: a rollback's own shutdown is slow under a partition

Both rollback paths above stop old pods (`kubectl set image` triggers a rolling update;
`docker compose up -d` recreates changed services) and every stop sends the PEP a
`SIGTERM`. **T-052's chaos suite (CH-4, ADR-050) measured that this can go badly under a
Postgres partition specifically, and the finding governs how this rollback is executed,
not just how it is described:**

`LeasePool.aclose()` drains in-flight top-ups and releases every held lease, and both need
the ledger. Until ADR-095 nothing bounded that under a partition: an
`asyncio.wait_for(..., timeout=5)` around it was measured stuck for five minutes, because
the cancellation landed inside SQLAlchemy's greenlet bridge while `asyncpg` waited on a dead
socket, and only healing the partition released it. Since ADR-095 every ledger statement and
connect is bounded at 5 s and a timed-out connection is aborted, so the shutdown ends on its
own: **35.1 s** into a black hole in CH-4
(`test_ch04_partition.py::test_a_partitioned_pep_shuts_down_within_a_bound`), almost all of it
ADR-094's 30 s wait for an owed settlement, after which the lease is left to the reaper.

**Consequence for this runbook:** a PEP whose Postgres is unreachable takes about 35 s to
stop, which is past Kubernetes' default 30 s `terminationGracePeriodSeconds`, so it is
`SIGKILL`ed a few seconds early. That is safe (see below) and the manifests' default is
correct as shipped. Do not raise the grace period "to be safe": the last few seconds would
only end in keeping the owed lease for the reaper anyway, which is what the `SIGKILL`
already produces. Do not assume `kubectl rollout status` completing on schedule means every
old pod exited cleanly.

**A `SIGKILL` mid-rollback does not lose money, and the lease comes back on its own.** A
lease stranded by a force-killed pod stays `leased` until its TTL passes — reachable by nobody,
but not lost, since `committed` (what was actually spent, per ADR-049) is unaffected. The
control plane's lifespan then reclaims it: `reap()` runs every
`AGENTIAM_CONTROLPLANE_REAPER_INTERVAL_S` seconds (default 15, spec 04 §4.6's TTL/4). It lives
in the control plane rather than the PEP because a PEP that died cannot reap its own lease.

This was not always true. When this runbook was first written, grepping every non-test call
site of `reap()` found none — only the chaos harness called it, against an injected clock —
so this section prescribed running it by hand (gap 27, closed since; see `JOURNAL.md`). The
manual invocation is still useful if the reaper is disabled (`..._REAPER_INTERVAL_S=0`, for a
deployment that runs `reap()` some other way, such as a k8s `CronJob`):

```bash
uv run python -c "
import asyncio
from datetime import UTC, datetime
from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import reap

async def main() -> None:
    engine = make_engine('postgresql+asyncpg://agentiam:agentiam@<host>:5432/agentiam')
    session_factory = make_session_factory(engine)
    async with session_factory() as session:
        reclaimed = await reap(session, now=datetime.now(UTC))
        print(f'reclaimed {len(reclaimed)} lease(s)')
    await engine.dispose()

asyncio.run(main())
"
```

Confirm recovery the way T-052's invariant sidecar does: the budget dashboard
(`console/budgets.html`) should show the pre-rollback total once the lease's TTL has passed
and one reaper sweep has run.

### 2.4 Rollback checklist

1. Confirm Postgres is reachable from the target namespace/host *before* starting — a
   rollback attempted during the exact outage §2.3 describes is the one case where
   `kubectl rollout undo` can itself hang.
2. Read the docstring of every migration between the current revision and the rollback
   target. If any of them describes a semantic change (like 0004's) rather than a pure
   addition, roll back the schema too (§2.2) and expect the data loss it documents, or
   stay on the current schema and roll the image forward again once fixed instead.
3. Roll back the image (§2.1). Do not raise `terminationGracePeriodSeconds` past the
   shipped default while doing this (§2.3).
4. Watch `kubectl rollout status` / `docker compose ps` to completion.
5. If any pod was `SIGKILL`ed rather than exiting cleanly, wait one lease TTL plus one
   reaper sweep (§2.3), then check the budget dashboard shows the pre-incident total. If
   the reaper is disabled, run `reap()` by hand.

---

## 3. A witnessed payment rail (spec 14, ADR-096, ADR-098)

Off by default: `make demo-up` serves the rail without a witness and seeds no witnessed
budget. A witness makes the service that moves the money count it against a per-lease voucher,
so a compromised PEP that under-reports moves at most its share per window
(`docs/benchmarks/compromised-pep.md`). To turn it on:

1. **A witness login.** In the migrate job, beside `AGENTIAM_PEP_DB_LOGINS`, set
   `AGENTIAM_WITNESS_DB_LOGINS="rail=<password>"`. `provision_db_roles` makes it a member of
   `agentiam_witness`, which may claim vouchers and report redemptions and nothing else, and
   refuses a name that is also a PEP's.
2. **The rail.** Serve it with
   `AGENTIAM_TOOLS_WITNESS_DATABASE_URL=postgresql+asyncpg://rail:<password>@postgres:5432/agentiam`
   in its environment, never on its command line, and with **one worker**:
   `scripts/serve_tools.py` refuses more, because each worker would keep its own count.
   Set **`AGENTIAM_TOOLS_WITNESS_JOURNAL`** to a file on a volume local to the rail's host,
   for example `/var/lib/agentiam/witness.journal` on a named volume. The witness writes every
   payment there, synced, before the rail moves money (spec 14 §5.1), so a crash forgets
   nothing; the rail refuses to start without it. Not a network file system: SQLite's WAL
   needs shared memory beside the file. One journal per rail, never shared or copied between
   rails, and never restored from an older backup: a journal rolled back to an earlier count
   lets the difference be spent again.
3. **The budget.** As the schema owner, `UPDATE budgets SET witnessed = true WHERE id = …`.
   Leases granted from then on carry a voucher, which the PEP sends only with calls that
   reserve spend; a payment without one is refused with `402 voucher_required`.

What an operator then watches:

- **A witness that is down holds what it claimed.** A closed lease it claimed stays `leased`
  until it reports again: availability, never money. Alarm on
  `SELECT count(*) FROM leases WHERE redeemer IS NOT NULL AND finalized_at IS NULL AND state <> 'active' AND closed_at < now() - interval '2 seconds'`
  being above zero (two report intervals).
- **A rail that cannot write its journal refuses every payment** with
  `402 witness_unavailable` and logs `could not write the witness journal`. Alarm on either;
  the cause is the disk (full, read-only, gone).
- **Unreported spend, by PEP login.**
  `SELECT holder, sum(redeemed - settled) FROM leases WHERE finalized_at IS NOT NULL AND redeemed > settled GROUP BY holder`
  names every login whose witness counted more than it settled.
- **Rollback past migration `0017`** drops the voucher columns, and a lease still held for a
  witness then keeps its budget `leased` for good. Set `witnessed = false` on every budget,
  wait one lease TTL, and run the downgrade only once the alarm query above and
  `SELECT count(*) FROM leases WHERE redeemer IS NOT NULL AND finalized_at IS NULL` both
  return zero. The journal is then empty and can be deleted.
