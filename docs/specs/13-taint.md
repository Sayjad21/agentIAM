# Spec 13 — Taint: Where a Payee Came From, and the Payee an Approval Names

**Status:** accepted · **Ticket:** BC-07 (`docs/BUILDER_TICKETS.md`) · **ADR:** ADR-092
**Depends on:** [`09-decision-record.md`](09-decision-record.md) (the pipeline and its steps),
[`10-scope-extraction.md`](10-scope-extraction.md) (routes and argument labels),
[`01-token-format.md`](01-token-format.md) §5 (the authority block),
[`07-revocation.md`](07-revocation.md) §5 (how state reaches every PEP)
**Code:** `agentiam_core.taint` (pure: normalization, the per-task index, the verdict),
`agentiam_pep.taint` (observation, sharing across PEPs), migration `0015`,
`scripts/demo_taint.py`, `scripts/bench_taint.py`

> APICTA-05 showed a prompt injection refused because the agent that read it never held
> `payment:initiate`. This spec covers the case that beat does not: the content reaches an
> agent that *does* hold it. A value that came out of a document from outside, and that no
> system of record vouches for, may not choose who receives money or data without a person
> seeing where it came from.

---

## 1. What this adds, and against whom

The adversary is **A0, the content attacker** (`research/threat-model.md`): it controls text
an agent reads, such as an invoice's description or an email body, and nothing else. It cannot
run code and never sees a token. Its only lever is to get a model to act on what it wrote. For
money, that lever has one shape that matters: **the attacker's account must end up as the
payee.** The attacker can make the model choose an amount, a time or a reason, but if the money
goes to an account the attacker does not control, the attack has gained nothing.

The PEP mediates both ends of that path. It serves the invoice the reader asked for, and it
decides the payment the payer asks for. It does not see what the agents say to each other.
This spec connects the two ends **by value**: if the payee in a payment appears in a response
the PEP served from an untrusted source in the same task, and in no response from a trusted
one, the payment escalates. The record names the read the value came from and the agent that
made it.

Two simpler designs were measured first (`scripts/bench_taint.py`, §10) and rejected:

| Design | What it escalates | Why not |
|---|---|---|
| **Lineage**: once any agent in a task reads untrusted content, every later payment in the task escalates | Every invoice payment, because every payment follows an invoice read | It flags the honest payment and the injected one alike, which is the same as requiring approval for every payment |
| **Payee allow-list**: a payment to an account not on a vendor list escalates | Any new payee | It needs a curated list kept in step with the vendor master, and it escalates a payee the principal named in the task itself. It cannot say *why* a payee is suspect |
| **Provenance (this spec)** | A payee that came from untrusted content and that nothing trusted vouches for | It needs two route declarations. It misses a value the model *computes* rather than copies (§9) |

---

## 2. Declarations

A route (spec 10) gains two optional members:

```json
{ "method": "GET", "path": "/invoices/{id}", "scope": "invoice:read", ..., "taint": "untrusted" }
{ "method": "GET", "path": "/vendors/{id}",  "scope": "vendor:read",  ..., "taint": "trusted" }
{ "method": "POST", "path": "/payments", "scope": "payment:initiate", ...,
  "args": {"payment.amount": "body.amount:number", "payment.to": "body.recipient.account_id"},
  "sinks": ["payment.to"] }
```

* **`taint: "untrusted"`**: the response carries content from outside the trust boundary,
  such as documents, email, web pages or anything a vendor wrote.
* **`taint: "trusted"`**: the response is a system of record, such as the vendor master. A
  value it returns is *vouched for* in that task.
* **`sinks`**: argument labels, from the route's own `args`, that choose **who receives**
  money or data. A label not in `args` is refused when the table loads, and so is a `:number`
  label: a sink is matched as text.

A route with neither member behaves as before, and its rule hashes into `mapping_version`
exactly as it did; a route with either does not, because a declaration changes what a request
may do. The MCP twin of a route declares the same members as its REST twin. A route cannot be both a source and a sink. That is refused at
load as well, because a route that both serves content and spends is one this design cannot
order.

---

## 3. Observation

When a request on a declared source route is **allowed**, the PEP tees the upstream's
response. It forwards each chunk once the next has arrived, so the response still streams, and a
copy goes into a buffer capped at `AGENTIAM_PEP_TAINT_MAX_BODY_BYTES` (default 256 KiB). When
the upstream's body ends, and **before the last chunk is released to the agent**, the PEP
indexes the buffer (§4) under the request's task and shares it (§7). So by the time an agent
holds the whole response, the PEP that served it already knows what was in it.

A stream that ends early, because the client went away or the upstream was cut off, is indexed
as far as it got, including the one chunk held back. That is more than the agent received,
which can only add a match. A truncated JSON body is no longer JSON, so it is indexed as text.

Decoding:

1. `content-encoding` other than `identity` (or absent) means the body cannot be read. This
   proxy forwards raw bytes (spec 10, `app.py`) and does not decompress.
2. A JSON body is parsed. Every string leaf is indexed, and so is any string leaf that itself
   parses as a JSON object or array, recursively (MCP wraps a tool's JSON result in a text
   field). Parsing first matters: indexing raw JSON text would miss `offshore-acct`,
   which a model reads as `offshore-acct`.
3. Anything else that decodes as UTF-8 is indexed as text.

**An untrusted response the PEP cannot read is not ignored.** If the body is over the cap, is
encoded, or is neither JSON nor UTF-8, the task records an *unreadable untrusted read*, and
every sink in that task escalates (§5) until the task ends. A response the PEP could not see
into is one it cannot clear. An unreadable *trusted* response vouches for nothing, and nothing
else happens.

---

## 4. The index, and when a value is tainted

Normalization, applied to response text and to sink values alike:

* `norm(s)`: NFKC, then case-folded, then trimmed.
* `tokens(s)`: the maximal runs of letters, digits, and `_ - . @ + : /` in `norm(s)`, with
  trailing `. : /` stripped.
* `compact(s)`: `norm(s)` with every character that is not a letter or digit removed.

For each source response, the index keeps, as 8-byte BLAKE2b digests:

* untrusted: the digest of `norm(leaf)` for every string leaf, of every token, and of every
  6-character window of `compact(text)`;
* trusted: the digest of `norm(leaf)`, of `compact(leaf)` and of every token.

**Text is never stored, only digests.** Each distinct string is hashed once. On the wire
(§7) each set is one base64 string of the concatenated 8-byte digests, sorted. The 6-character windows let `offshore acct 99` in an
invoice match a payee of `offshore-acct-99`. Six characters is the shortest window that still
separates the demo's account ids from the rest of the demo's text. The cost of that choice is in
§9.

A sink value `v` is:

* **from untrusted content** if some single untrusted response contains `norm(v)` as a leaf or
  token, or, when `compact(v)` has at least 6 characters, every 6-character window of
  `compact(v)`;
* **vouched for** if a trusted response in the same task contains `norm(v)` or `compact(v)`
  as a whole leaf or token, or if the token's authority block pins that argument to exactly
  `v` (§6);
* **tainted** if it is from untrusted content and not vouched for.

Vouching takes a *whole* value. A run of windows is enough to raise suspicion but not to
clear it, so a payee assembled from fragments of the vendor master is not vouched for.

---

## 5. The decision

The taint check runs on a request to a route with `sinks`, at the point where a caveat's
escalation is returned (spec 09 step 6). It runs after every deny check of steps 3 to 6, and
before budget:

| Condition | Outcome | Reason code |
|---|---|---|
| A sink value is tainted | `ESCALATE` | `TAINTED_ARGUMENT`. The detail names the argument, the read the value came from (its decision id, agent and tool), and says that no trusted source in the task lists it |
| The task has an unreadable untrusted read | `ESCALATE` | `TAINT_UNKNOWN`, naming that read |
| This PEP's taint state is stale (§7) | `ESCALATE` | `TAINT_UNKNOWN`: "taint state is N s old" |
| Otherwise | the request continues to step 7 | |

It escalates rather than denies because the payment may be honest: a vendor that really did
change banks looks exactly like this. A person sees the payee, where it came from and who
read it, and decides.

**The record carries where the value came from, never the value** (spec 09, NFR-5):

```
DecisionRecord.taint = {
  "exposure": "untrusted" | "trusted" | null,        # this request's route declaration
  "flows": [{"arg": "payment.to", "from_decision": "...", "from_agent": "agt-doc-reader",
             "from_tool": "invoice_api"}],
  "unknown_from": ["<decision id of an unreadable read>", ...]
}
```

A read on an untrusted route records `exposure: "untrusted"`, which the console draws as an
agent exposed to outside content. The response has not arrived when the record is written
(spec 09: the record is emitted before the upstream call), so `exposure` is the route's
declaration, not a claim about the body.

---

## 6. An approval pins the payee it approved

The escalation stores the request's sink arguments in `escalations.pinned_args` (migration
`0015`), and the console shows them to the approver next to the taint flows. When the
approver approves, the elevated token's **authority block** carries one fact per pinned
argument:

```
pinned_arg("payment.to", "offshore-acct-99");
```

`verify()` reads these facts into `VerifiedToken.pinned_args`, and `decide()` enforces them
at step 4, alongside scope and intent. A request under that token whose argument is absent or
different is denied with `PINNED_ARGUMENT_MISMATCH`. The pin also counts as vouching (§4), so
the retry the approval was for is no longer tainted.

This closes a gap that has nothing to do with taint and that exists today. An approval of
৳75,000 to `acct_1002` re-mints a token that may pay ৳75,000 to **any** payee. With the pin, it
can pay only the one the approver saw. Every escalation on a route with sinks pins its sinks,
whatever caused it.

**Only the authority block can pin.** A pin is trusted because only the root key signs that
block. A holder can attenuate its own token offline (spec 03), so a pin an agent added in a
later block would be a way for injected content to vouch for itself. A later block's
`pinned_arg` fact is ignored, and `verify()` never reads one.

---

## 7. Sharing across PEPs

The reader and the payer may be served by different PEPs. The shape is revocation's
(spec 07 §5), and so is the reason for it: the decision path stays in memory.

* On indexing a response, the PEP writes its digests to the Redis hash
  `agentiam:taint:{task_id}` (one field per response, TTL 24 h) and publishes the field on
  `agentiam:taint`. All of this happens before the last chunk is released (§3).
* Every PEP subscribes and merges what arrives into its in-memory index. At boot, and every
  `AGENTIAM_PEP_TAINT_PULL_INTERVAL_S` (default 15 s) as a backstop, it re-reads every
  `agentiam:taint:*` hash.
* **Staleness fails closed.** If no pull has succeeded within
  `AGENTIAM_PEP_TAINT_MAX_STALENESS_S` (default 60 s, four missed pulls), a sink request
  escalates with `TAINT_UNKNOWN` (§5). So does every sink request before the boot load has
  succeeded. Only a pull moves this clock: a subscription can look alive on a dead connection,
  and the pull is what proves the PEP has read Redis. Requests that are not sinks are
  unaffected, so a Redis outage escalates payments and blocks nothing else.
* **A failed publish does not hold the response.** Sharing one read is bounded at 1 s. If it
  fails or times out, the read is already in this PEP's own index, and it is queued and
  written again after every successful pull until Redis takes it.
* A PEP with no Redis configured is the only PEP, its own index is complete, and it is never
  stale. `/readyz` reports `taint`: whether state is shared, tasks held, the age of the last
  pull, reads waiting to be shared, and counts of reads indexed, unreadable, merged and failed
  to publish.

**The remaining windows are delivery latency and a one-sided partition.** A payment decided on PEP B in the milliseconds
between PEP A indexing a response and B receiving the message is not caught. In the agent flow
this spec is about, a model reads, thinks and then pays, which takes seconds. And a PEP cut off
from Redis while the other PEPs are not keeps its reads to itself until the partition heals: the
others' pulls still succeed, so they are not stale, and they cannot see what they were never
sent. Both windows are stated, not closed (§9).

---

## 8. The graph

`GET /v1/taint/{task_id}` reads the task's decision records and returns:

* the agents **exposed**: those with a record whose `taint.exposure` is `untrusted`;
* the **flows**: `from_agent → agent`, labelled with the argument, from each record with
  `taint.flows`, and the outcome of that record;
* the escalations those flows opened, and how each was resolved: its state, who resolved
  it, and the *labels* it pinned. Never a value: the approver sees the payee on the escalation
  screen, where the approval is made.

The identity tree draws it as an overlay. An exposed agent has an orange ring, an agent whose
request carried a tainted value is filled orange, and each flow is an orange edge from the
agent that read the value to the agent that tried to use it. That edge often joins two
siblings, which the delegation tree has no edge between: it is the reader's output reaching
the payer.

---

## 9. What this catches and what it does not

| # | Limitation | Bound |
|---|---|---|
| 1 | **A value the model computes** (decodes base64, reverses, spells out, combines from parts across documents) is not found in any response | Measured in §10's table. A compact substring catches separators, case, spacing and full-width characters. It does not catch encoding. The approval pin (§6) still binds what was approved |
| 2 | Only sinks are checked. A tainted **amount** paid to a vouched-for payee is not caught | The ceiling and the pool bound it (BC-03, BC-04), and the money reaches a payee the system of record lists |
| 3 | Taint is per task. Content read in one task and used in another is not linked | Tokens are per task, so an agent acting in two tasks holds two tokens |
| 4 | Content that enters through an **undeclared** route, or through the agent's own prompt, is not indexed | Declaring sources is the deployment's job. The task intent comes from the principal and is trusted by design |
| 5 | A delivery-latency window between PEPs (§7) | Milliseconds, against an agent flow measured in seconds |
| 6 | Six-character windows can match by coincidence. A run of windows found in one response raises a false alarm, never a miss | A false alarm escalates, and a person sees the source |
| 7 | Digests are not a privacy guarantee. Six-character windows of short text can be brute-forced by whoever reads Redis | No text is stored, and the hashes expire with the task (24 h) |
| 8 | A PEP cut off from Redis while the others are not keeps its reads to itself (§7) | Until the partition heals; its own queued reads are written on the first pull that succeeds |
| 9 | Indexing costs time on the response path of an untrusted read: about 0.8 ms for a 1 KB invoice and 12 ms for 18 KB on the machine that measured it (§10) | Only declared source routes pay it, and the 256 KiB cap bounds it |

---

## 10. Cost and evaluation

`scripts/bench_taint.py` runs the same scenario through three designs: none, lineage and
provenance. One honest invoice and one injected invoice are read by the reader and handed to
the payer. The injected payee comes in eight forms: exact, spaced, upper-case, full-width,
JSON-escaped, split across two fields, base64-encoded, and reversed. The script counts the
injected payments each design escalates and the honest payments it escalates. The results are
in `docs/benchmarks/taint.md`, as measured, including the forms provenance misses. As run on
2026-12-04: provenance escalates 6 of 8 injected forms and misses the two a model has to
compute (base64 and reversed); lineage escalates all 8 and all 4 honest payments; provenance
escalates 1 of the 4 honest payments, an invoice that names the vendor's real account in a task
where nobody read the vendor master.

Indexing a response and checking a sink are measured there too. Indexing runs on the response
path of declared source routes only. The check runs on the decision path of sink routes only,
as in-memory set lookups.
