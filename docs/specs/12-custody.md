# Spec 12 — Signed Custody: Record Signatures, Checkpoints and the Offline Bundle

**Status:** accepted · **Ticket:** BC-06 (`docs/BUILDER_TICKETS.md`) · **ADR:** ADR-091
**Implements:** `PLAN.md` §6.8 ("periodic checkpoints signed by the audit service key"),
spec 08 §7 limitations 2, 3 and 4
**Depends on:** [`08-audit-chain.md`](08-audit-chain.md), [`09-decision-record.md`](09-decision-record.md),
[`04-lease-protocol.md`](04-lease-protocol.md) §18 (one database login per PEP)
**Code:** `agentiam_core.custody` (pure: statements, Merkle tree, bundle verifier, graph),
`agentiam_controlplane.db.custody` (registration, sealing, export), migration `0014`,
`scripts/verify_custody.py` (the auditor's CLI), `scripts/demo_custody.py`

> Spec 08's chain is tamper-evident to anyone who cannot write the database. This spec makes
> it evidence for someone who can't read the database either: an auditor holding one public
> key and one file can check who decided a payment, who approved it, and that nothing in
> between was changed. If a check fails, the auditor is told which one.

---

## 1. What this adds, and against whom

Spec 08 §7 lists three limitations this spec addresses.

| # (spec 08 §7) | Limitation | After this spec |
|---|---|---|
| 2 | Whoever can write the table can rewrite the chain consistently | Anything sealed in a checkpoint can no longer be rewritten undetected: changing it changes a Merkle root the audit service signed (§4) |
| 3 | No signature on records; `pep_id` is asserted, not authenticated | Every record is signed in the PEP process by a key only that process holds, and the key is bound to the PEP's database login (§3) |
| 4 | Verification is O(n); one record cannot be proved without the whole chain | One record is proved by an O(log n) Merkle path to a signed checkpoint (§4.2) |

Three adversaries matter. Each is named here, together with what this spec does *not* stop.

* **A compromised PEP** (the research scope, `research/threat-model.md` A4). Since BC-01 its
  login has `INSERT` on `audit_records` and `UPDATE` on the head row, so it can append any record
  that claims to be from any PEP. With this spec, a record that claims another PEP's `pep_id`
  fails verification. A record it signs as itself still verifies: a compromised PEP can lie
  in its own name, and the record shows that it was the one lying.
* **Someone with write access to the database** (an operator, or a stolen owner credential).
  Every record sealed before the compromise is protected. Records appended after the last
  checkpoint are not fully protected: this attacker can register a key under any login (§3.2)
  and sign new records with it. Records already signed by a real PEP key still cannot be
  altered, but new ones can be fabricated. §9 lists this limitation.
* **Someone holding the exported bundle.** Every byte of it is covered by a signature or a hash
  that the verifier recomputes, so any change is caught and the check that failed is named (§7).

---

## 2. Keys

| Key | Held by | Signs | Published as |
|---|---|---|---|
| **PEP record key** | One PEP process, in memory only; a new key at every boot | Decision records (§3) | Registered in `audit_keys` under the PEP's login, then certified by the audit service |
| **Audit service key** | The control plane (`AGENTIAM_CONTROLPLANE_AUDIT_SIGNING_KEY_PATH`) | Key certificates, checkpoints, approval attestations, bundle manifests | `audit_public_key.hex`: **the auditor's single trust anchor** |
| Root token key (spec 01) | The control plane | Biscuit tokens | `root_public_key.hex` |
| Bundle signing key (spec 05 §5.7) | The control plane | Policy bundles | `policy_public_key.hex` |

The audit service key is a fourth key, not a reuse of an existing one. `PLAN.md` §6.8 names it,
and `PolicyPublishingSettings` already explains why keys are split by purpose. A stolen policy
key must not become a way to forge the audit trail, and a stolen audit key must not become a way
to change policy.

A record key exists only in memory, so it cannot be copied off a disk, and rotation is free:
a restarted PEP registers a new key. Records signed by a key from an earlier boot keep
verifying, because the key's certificate stays in `audit_keys`.

Every signed message starts with a domain tag ending in `\n`, followed by the canonical JSON
(`hashing.canonical_json`) of a statement:

```
agentiam.audit.record.v1\n      + canonical_json(record body)          PEP record key
agentiam.audit.key.v1\n         + canonical_json(key statement)        audit service key
agentiam.audit.checkpoint.v1\n  + canonical_json(checkpoint statement) audit service key
agentiam.audit.approval.v1\n    + canonical_json(approval statement)   audit service key
agentiam.custody.manifest.v1\n  + canonical_json(manifest)             audit service key
```

The tags keep signatures from being reused across purposes. A checkpoint signature never
verifies as an approval. A policy bundle's signed payload (spec 05) is canonical JSON with no
tag, so it starts with `{` and can never equal one of these messages.

---

## 3. Record signatures

### 3.1 What is signed, and where

The PEP signs `agentiam.audit.record.v1\n ‖ canonical_json(body)`. `body` is the
`DecisionRecord.model_dump(mode="json")` that `append()` stores in `audit_records.record`, so
the signature covers exactly the stored bytes, and verification recomputes over the stored
body the same way `verify_chain` does (spec 08 §3).

Signing happens in the PEP process, in `LedgerAuditSink`, while the emitter drains its queue.
That is off the request path (spec 09 step 10), so `decide()`'s latency does not change. The
private key never leaves the process. The signature is stored next to the record in two new
columns:

```
key_id     text NULL   the signing key's id (§3.2); NULL for a record written before BC-06
signature  text NULL   128 hex characters (64-byte Ed25519)
writer     text NULL   DEFAULT session_user; not insertable by a PEP (§3.3)
```

The chain link stays `chain_hash(prev, body)`, with no signature inside it. Every record
already in the chain keeps verifying, and a record whose signature was stripped is reported as
unsigned (§7), so the signature does not need to be inside the chained structure to be
enforced.

### 3.2 A key belongs to a login

```
audit_keys(key_id PK, public_key UNIQUE, login, pep_id, registered_at, certificate NULL)
audit_register_key(p_public_key text, p_pep_id text) RETURNS text   -- SECURITY DEFINER
```

* `key_id` is the first 16 hex characters of `sha256(raw public key)`.
* `login` is `session_user`, the same binding BC-01 uses for `leases.holder`. The caller does
  not pass a login, so it cannot name a different one.
* **A `pep_id` belongs to the first login that registers it.** A later registration of the same
  `pep_id` from another login is refused (SQLSTATE `42501`). PEPs register at boot, before they
  serve, so a PEP hijacked later cannot claim a neighbour's id.
* PEP logins get `EXECUTE` on the function and no privilege on the table.

The audit service **certifies** each key the first time it seals (§4). It signs
`{key_id, public_key, login, pep_id, registered_at}`. The certificate is what a verifier
without database access trusts. What it states is "the database bound this key to this
login", and the database's own access control is what made that binding.

### 3.3 Who inserted a row

`writer` defaults to `session_user`, and migration `0014` changes the PEP group's grant on
`audit_records` to a column list that leaves `writer` out, so a PEP cannot set it. A record
that breaks the chain (BC-01 permits that) therefore names the login that inserted it. This
attribution only holds inside the database: anyone who can rewrite the table can rewrite
`writer`, which is why the signature (§3.1) exists.

---

## 4. Checkpoints

### 4.1 The statement

```
{ "id": n, "seq_from": a, "seq_to": b, "count": k,
  "head_hash": record_hash of the record at seq b,
  "root": Merkle root over the records with a ≤ seq ≤ b,
  "prev": statement hash of checkpoint n−1, or null,
  "signed_at": the audit service's clock }
```

A checkpoint is stored in `audit_checkpoints` together with its signature and its statement
hash (`sha256` of the signed message). Each checkpoint names the hash of the one before it,
so the checkpoints form a chain of their own: deleting or replacing a checkpoint breaks the
`prev` of the next one.

### 4.2 The tree

The tree is RFC 9162 §2.1, the same Merkle tree Certificate Transparency uses:

```
leaf     = canonical_json([seq, record_hash])
leaf_hash = sha256(0x00 ‖ leaf)
node     = sha256(0x01 ‖ left ‖ right)
MTH(D[n]) splits at k, the largest power of two < n
```

* **The leaf carries `seq` as well as `record_hash`**, so the proof also pins where the
  record sits in the chain.
* **The leaves are the records that actually exist in the range,** in `seq` order. A gap is
  sealed as it is, and `verify_chain` reports it. Sealing therefore never needs the range to be
  contiguous, so a compromised PEP that writes a record at seq 10⁹ cannot stop all later
  sealing (§4.3).
* **The 0x00/0x01 prefixes** keep a leaf from being presented as an interior node, which closes
  RFC 6962's second-preimage attack.

An inclusion proof is the audit path for one leaf, verified as RFC 9162 §2.1.3.2 specifies.
Its length is ⌈log₂ k⌉ hashes.

### 4.3 Sealing

`seal()` runs under `pg_advisory_xact_lock`, so two sealers cannot both take checkpoint *n*.
It reads the head row without locking it, so appends are never blocked. It then seals every
record with `last_checkpoint.seq_to < seq ≤ head.last_seq`.

**The seal records what the chain holds; it does not judge whether the chain is valid.**
Refusing to seal a broken chain would hand anyone who can break it a way to stop all later
history from being frozen. A checkpoint says "this is what the chain held at `signed_at`",
and verification (§7, `verify_chain`) says whether that is valid.

When sealing runs:

* every `AGENTIAM_CONTROLPLANE_SEAL_INTERVAL_S` seconds (default 60), from the control plane's
  lifespan, and only when there are new records;
* at the start of every export (§6), so the payment being exported is always covered.

A record appended after the last seal is not covered by any checkpoint. This is the window
in which §1's database writer can still forge records. It is at most one interval long, and it
is listed in §9.

### 4.4 Checking checkpoints against the database

`verify_checkpoints(session, audit_public_key)` takes the database as input and checks each
checkpoint in order:

* the signature verifies;
* `prev` equals the previous checkpoint's statement hash;
* the root recomputes from the records stored in the range now;
* `head_hash` equals the stored hash at `seq_to`.

It names the first checkpoint that fails and the reason. This is what catches a rewrite in
which the database writer recomputed every `record_hash` (spec 08 §7 row 2): `verify_chain`
passes, and the checkpoint does not. `scripts/verify_audit_chain.py --audit-key` runs both
checks.

---

## 5. Approval attestations

When an escalation is approved, the control plane signs this statement, in the same
transaction that resolves the escalation:

```
{ "escalation_id", "decision_id" (the escalated request), "task_id", "agent_id",
  "principal_id", "approver", "resolved_at", "scopes" (sorted), "amount",
  "elevated_root" }
```

The statement and its signature are stored in `approval_attestations`, keyed by the escalation
id. It is a table of its own rather than a column on `escalations`, because a PEP's ORM reads
and writes `escalations` under column grants, and a new column there would be one it is refused.
PEP logins have no privilege on `approval_attestations`, `audit_checkpoints` or `audit_keys`
(`test_a_pep_has_no_privilege_on_what_the_audit_service_signs`).

**`elevated_root` is the elevated token's first revocation id**, which is the signature on the
token's root block. The payment that the approval funded is the record whose `token_chain_ids`
start with that id. The link from approval to payment therefore uses a value that only the
root key could have produced, instead of matching on time or agent name.

The approver is the console session's principal (`require_session_principal`, T-043). The
attestation records which principal the control plane authenticated. It does not separately
prove that a particular person was at the keyboard.

---

## 6. The bundle

`GET /v1/custody/{decision_id}` seals, then exports the custody of the task that `decision_id`
belongs to:

```json
{
  "format": "agentiam.custody.v1",
  "subject": {"decision_id": "...", "task_id": "..."},
  "exported_at": "...",
  "audit_key_id": "...",
  "keys":        [{"statement": {...}, "signature": "..."}],
  "records":     [{"seq": 41, "prev_hash": "...", "record_hash": "...", "record": {...},
                   "key_id": "...", "signature": "...",
                   "checkpoint": 3, "leaf_index": 12, "proof": ["..."]}],
  "checkpoints": [{"statement": {...}, "signature": "..."}],
  "approvals":   [{"statement": {...}, "signature": "..."}],
  "manifest":    {"statement": {...}, "signature": "..."}
}
```

* **Records:** every record of the task, in `seq` order. A task's records are the decisions of
  every agent in its delegation tree, so the bundle covers each hop, the escalation, and the
  payment.
* **Manifest:** the audit service signs the subject, `exported_at`, and the list of
  `(seq, record_hash)`, escalation ids, checkpoint ids and key ids in the bundle. Deleting a
  record, such as the deny before an approval, or adding one, breaks the manifest signature even
  when every remaining record still verifies on its own.
* **Nothing secret:** records carry `arg_digest`, never arguments (spec 09). Approvals carry
  the elevated token's root *id*, never the token. The escalation row's `grant` column, which
  holds the token, is not exported (TM-28).

---

## 7. Offline verification

`agentiam_core.custody.verify_bundle(bundle, audit_public_key)` reads only the bundle and one
public key. It imports `cryptography` and `agentiam_core.hashing`. It opens no database or
network connection. `scripts/verify_custody.py BUNDLE --key audit_public_key.hex` wraps it.

Every check produces one `Check(subject, ok, detail)`. **The verifier runs all of the checks
and lists every failure** instead of stopping at the first one, because a changed byte usually
breaks more than one check, and the auditor should see all of them. The checks, in order:

| # | Check | What its failure names |
|---|---|---|
| 1 | The manifest signature, and that the bundle's contents are exactly what it lists | "manifest: …" |
| 2 | Each key certificate, under the audit key | key id, login, pep_id |
| 3 | Each checkpoint signature, and that its `prev` links to the checkpoint before it in the bundle | checkpoint id |
| 4 | Each record: signed, by a certified key, whose `pep_id` matches the record's | seq, decision id, the key and its login |
| 5 | Each record: `record_hash = chain_hash(prev_hash, record)` | seq |
| 6 | Each record: the Merkle path from `(seq, record_hash)` reaches its checkpoint's root | seq, checkpoint id |
| 7 | Each approval attestation, under the audit key | escalation id, approver |
| 8 | Each approval's link: some ALLOW record's `token_chain_ids[0]` is its `elevated_root`, and the escalated decision is in the bundle | escalation id |

Verification passes only if every check passes. The CLI exits 0 on a pass, 1 on a fail, and
2 if the bundle cannot be read.

**Records are not checked against one another for `prev_hash` continuity.** A task's records are
spread through the chain with other tasks' records between them, so consecutive records in a
bundle are rarely consecutive in the chain. What ties each one to the chain is its Merkle proof
(check 6).

---

## 8. The custody graph

`custody_graph(bundle, checks)` turns a verified bundle into nodes and edges. The console page
`/custody/{decision_id}` draws them, and the CLI prints them as text.

| Node | From |
|---|---|
| principal (the human the task is for) | `principal_id` |
| agent, one per delegation path | `agent_id` and `token_chain_ids` (a child's ids extend its parent's) |
| decision | each record |
| approver | each approval |
| PEP | each certified key's login and `pep_id` |
| checkpoint | each checkpoint |
| audit key | the trust anchor |

| Edge | Meaning | Verified by |
|---|---|---|
| principal → root agent | the mandate | the PEP's signature on the record that names both |
| agent → child agent | delegation | the child's chain ids extend the parent's (biscuit blocks; the PEP verified the token) |
| agent → decision | the request | the PEP's signature |
| PEP → decision | signed by | check 4 |
| decision → approver | escalated to (the held request) | check 7 |
| approver → elevated root agent | minted (the approval re-minted the mandate) | check 7 |
| approver → decision | approved (escalation → the payment) | checks 7 and 8 |
| decision → checkpoint | sealed in | checks 5 and 6 |
| checkpoint → audit key, PEP → audit key | signed by / certified by | checks 2 and 3 |

Every edge takes the result of the checks behind it, so in the graph a failed check shows up
as a red edge, and the node the check is about is marked: the decision for a record check, the
PEP or checkpoint for a certificate, the approver for an attestation. A delegation or mandate
edge fails only because the record under it did, so it marks no node of its own.

The console lays agents out as an indented tree, one agent per row, so an edge runs along its
source's row and bends only in the gap before its target and never passes behind an unrelated
node. The two approval edges, which run back across the agents, take a lane under the graph.

**The delegation hops are attested by the PEP, not re-verified.** The bundle carries each hop's
block id, and the PEP signed a record listing those ids after it verified the biscuit chain. To
re-verify the blocks themselves, an auditor needs the token. The bundle deliberately does not
carry the token, because it is a bearer credential.

---

## 9. What this proves and what it does not

| # | Limitation | Bound |
|---|---|---|
| 1 | A compromised PEP can sign false records **in its own name** | The record shows which PEP lied. BC-03 caps what that PEP can spend in the meantime |
| 2 | A database writer can register a key under any login and fabricate records **after the last checkpoint** | The window is one seal interval (default 60 s). A new key appears as a certificate with its own `registered_at`, and anything sealed before stays protected |
| 3 | The audit service key signs its own checkpoints | Anyone who holds both the database and the audit key can forge everything. Publishing checkpoint hashes externally (spec 08 §8 Q1) is future work. The bundle a regulator already holds is an external copy for the records it covers |
| 4 | Completeness of a bundle is attested, not proved | The manifest is the audit service's statement that these are all of the task's records. A per-task index committed into the checkpoint would prove it; this spec does not build one |
| 5 | Delegation blocks are attested by the PEP (§8) | An auditor with the token can re-verify it with the root public key |
| 6 | The approver is the authenticated session principal | §5 |
| 7 | Records written before BC-06 are unsigned | They are reported as unsigned, never as verified |

---

## 10. Cost

Measured on the development machine for a 1,061-byte payment record (median of five rounds,
recorded in `docs/JOURNAL.md`, BC-06). `test_custody.py::test_signing_cost` prints the signing
figure and fails above 2 ms, loose enough that a slow CI runner does not flake.

| Step | Before | After | Where |
|---|---|---|---|
| Canonical JSON of the body | inside `chain_hash` | 134 µs, once | drain task |
| Chain hash | 145 µs (canonicalizes itself) | 9 µs (`chain_hash_canonical`, from those bytes) | drain task |
| Ed25519 signature | none | 36 µs (`sign_canonical`, from those bytes) | drain task |
| **Per record** | **145 µs** | **179 µs (+34 µs)** | off the request path; `decide()` unchanged |
| Verify one record signature | none | 93 µs | auditor |

The hash and the signature share one canonicalization, so signing adds its 36 µs and nothing
else. Signing the body separately would have cost 169 µs.

A seal of *k* records reads their hashes, computes *k* leaf hashes and a tree of 2*k* − 1 nodes,
and signs once: 1.2 ms for 1,000 records, 115 ms for 10,000, 1.2 s for 100,000, almost all of it
the leaf hashes. At the default 60 s interval, 100,000 records per seal is 1,667 decisions a
second, above anything the demo or the load test drives. An inclusion proof has ⌈log₂ *k*⌉
hashes (17 for 100,000) and verifies in under 30 µs. Building one recomputes the range's
subtrees, about 10 ms per record in a 10,000-record checkpoint, so exporting a task costs
O(records in the task × checkpoint size). That is acceptable for an export an auditor asks for,
and it is not on any decision path.
