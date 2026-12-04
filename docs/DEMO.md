# AgentIAM: Builders Congress demo runbook

> The video, the live run, the failure drills and the rehearsal checklist for the International
> AI Builders Congress. BC-08. It replaces the BIIN/APICTA runbook and supersedes what was left
> of T-057 to T-059. Every command below was run against the demo stack on 2026-12-04, and the
> outputs quoted are from those runs.

On Windows, every `make X` below is `.\make.ps1 X`.

---

## 0. Get to a known state (before either version)

```bash
make demo-reset      # wipes the demo volumes and brings the stack back up empty (about 1 min)
make demo-seed       # 14 agents, 138 calls, one refusal per layer; ends waiting on an approval
```

`demo-seed` ends waiting up to 10 minutes for someone to approve the bulk buyer's ৳75,000. For
the live run, leave it waiting: that escalation is beat 1's material. For a recording, approve
it on `/escalations` as Tanvir Ahmed (CFO) and the agent finishes by itself.

**Reset after any build older than BC-06.** A volume with records from before migration `0014`
makes `demo-custody` report its honest bundle as failed, correctly: unsigned records are never
reported as verified (ADR-091). Rehearsal hit exactly this (F-12). Reset once, then seed.

The console is `http://localhost:8000`. The task is
`d0d0d0d0-0000-4000-8000-000000000002`; its tree is at
`/identity-tree?task_id=d0d0d0d0-0000-4000-8000-000000000002`.

---

## 1. The 3-minute video

The deck is `pitch/agentiam-video-deck.html` (press `N` for the narration under each slide);
the narration is `pitch/script.txt` and `pitch/script-bn.txt`. Only 1:10–1:50 is screen
recording. Record each shot separately and cut them in. Each shot is one command, so a bad take
costs one rerun.

| Time | Slide | On screen | How to get it |
|---|---|---|---|
| 0:00–1:10 | 1–4 | Title, problem, solution, flow | The deck |
| 1:10–1:18 | 5 · shot A | The identity tree filling, one agent at a time | Open the tree, then `make demo-seed`. Each agent appears on its first call |
| 1:18–1:30 | 5 · shot B | The bank-change invoice and the payment that escalates | `make demo-taint` in a terminal beside the tree. Step 2 prints the invoice's own words and `TAINTED_ARGUMENT`, naming the read. Cut to the tree: orange edge from `agt-doc-reader` to `agt-payer` |
| 1:30–1:40 | 5 · shot C | The approval screen pinning the payee, then the pin holding | `/escalations` as Tanvir: the *Approving pins* box shows `payment.to  offshore-acct-99`. Approve. The terminal prints step 4 `200 allowed` and step 5 `PINNED_ARGUMENT_MISMATCH` |
| 1:40–1:50 | 5 · shot D | One file proves it offline; one byte changed is caught | `make demo-custody`: the honest bundle verifies, and the changed one fails with the PEP signature named |
| 1:50–3:00 | 6–9 | AI approach, impact, business, next | The deck |

Shot D needs an approved payment in the chain. Shot C's approval gives it one, so record C
before D.

---

## 2. The live version: 10 minutes, every beat runnable on its own

Each beat starts from the state section 0 leaves, so you can enter at any beat after a reset
(F-7). The five-minute cut is beats 2, 5, 8 and 9.

| # | Beat | Time | Run | What the judge sees | What to say |
|---|---|---|---|---|---|
| 0 | Setup | 0:00–0:20 | §0 done beforehand | Overview page; the tree in a second tab | "One procurement task, a five lakh taka budget, fourteen agents." |
| 1 | A person approves the task | 0:20–1:10 | `/run`, signed in as an approver | The task card with the intent hash its root token binds | "Nothing an agent does can leave this task: the hash is in the root token." |
| 2 | The tree grows | 1:10–2:00 | The tree tab (seeded in §0; rerun `make demo-seed` to watch it grow live) | Agents appear one at a time; every child's scopes are smaller | "A child can only ever get less, and it is minted offline." |
| 3 | Least privilege against an injection | 2:00–2:50 | `make demo-agent` (a live model; needs `AGENTIAM_LLM_BACKEND` and its key) or the seeded refusal on `/decisions` | The doc reader's payment refused, `SCOPE_ATTENUATED_AWAY`, the caveat named | "The model may be fooled. The token was not." |
| 4 | The judge sets the ceiling | 2:50–4:10 | Hand over the keyboard: `/run` with ৳50,000; then `make demo-conc` | The new task's own gauge on `/budgets`; three PEPs racing one pool and stopping at the line | "The limit holds across three servers, with no lock on the request path." |
| 5 | **The bank-change invoice** | 4:10–5:30 | `make demo-taint` (waits 5 minutes for the approval) | Step 2 escalates with the read named. The tree: the reader ringed, the payer filled orange, an orange edge between siblings. `/escalations` shows the payee the approval pins. Approve as Tanvir: the retry pays, the same token with another payee is refused | "This agent *may* pay. What stops it is where the account came from: an invoice, and nothing in the vendor master. A person decides, and the approval is good for that account only." |
| 6 | The judge writes a policy in English | 5:30–6:50 | `/policy`: *"Quarantine agent agt-payer"* (offline path if needed, F-1) | Sentence → Cedar → 51 tests → diff → activate → the next call refused | "AI writes the rule. AI never makes the decision." |
| 7 | Revocation | 6:50–7:30 | The tree, signed in as Tanvir: open a branch, **Revoke agent & subtree** | The branch turns red; siblings keep working | "PEP-side propagation is the measured p99, 11 µs to 16 ms. The toast times the control plane." |
| 8 | **A hijacked PEP** | 7:30–8:20 | `make demo-hijack` | Twelve attacks with the PEP's own database login, each `REFUSED` or `CAPPED`; the books unchanged; the audit chain verified | "Take over the enforcement server itself: it cannot raise a ceiling, erase spend, rewrite the audit trail or approve itself. The most it can draw is its share per hour." |
| 9 | **Custody, offline** | 8:20–9:30 | `make demo-custody`, then on the host: `uv run python scripts/verify_custody.py custody-demo/custody-<id>.json --key custody-demo/audit_public_key.hex` | Person → agents → decisions → signing PEP → checkpoint → audit key, all green; the changed file red with the broken signature named. `/custody/<decision>` draws the same graph | "An auditor needs this file and one public key. Not our database, and not our word." |
| 10 | Close | 9:30–10:00 | The deck's last slide | Three numbers, the repo | §5 |

Beats 4, 5, 8 and 9 are the ones to land. Beat 4 has the judge's own hands on it. Beats 5, 8
and 9 are what nothing else at the congress will show: provenance, a compromised enforcement
point, and proof that needs no trust in the operator.

**Goal drift is not a beat.** It needs the Ollama profile and a route with drift on, and can
only be shown as a rule-based v0 (`MASTER.md` §7.8). If a judge asks, say that, and point at
beat 5 as the content attack that *is* enforced.

---

## 3. Failure drills

Rehearse every one. Each has a recovery under 30 seconds except F-5 and F-12, which you prevent
rather than recover from.

| # | Failure | What happens | Recovery |
|---|---|---|---|
| F-1 | No internet | **Beat 5 of the old run, beat 6 here:** the English-to-policy compiler calls hosted inference. Everything else is local | Tick **offline** beside *Compile & test*. Use the rehearsed *"Quarantine agent agt-payer"*: compiles offline, passes 51/51, activates, the PEP refuses that agent ~30 ms later. Never rehearse an approval sentence; it fails 5 corpus cases (`STATUS.md` gap 44) |
| F-2 | Model slow or down | Beat 6 only | Automatic after 20 s: the offline template compiler answers and the page says why |
| F-3 | Postgres restarts mid-demo | PEPs fail closed; no spend goes through | "Fail closed is correct for money. Watch it resume." Wait 10 s |
| F-4 | The judge's sentence does not parse | Beat 6 | The clarifying-question path engages. "Rather than guess, it asks." |
| F-5 | Demo machine dies | Everything | Second laptop, same stack, warm, already on the projector's second input. Switch inputs; rehearse the switch |
| F-6 | Projector resolution | Text too small | Tested at 1024×768. Browser zoom |
| F-7 | You lose your place | Solo, nobody picks up the thread | Name the beat out loud and re-enter it from the table above. Rehearse cold re-entry at beats 4, 5, 8 and 9 |
| F-8 | `demo-taint` step 2 prints `200 allowed` instead of `TAINTED_ARGUMENT` | The PEP image or `routes.json` predates BC-07, so the invoice route declares nothing | `make demo-up` rebuilds the images and rewrites `routes.json` (about 1 min); rerun. Prevent it: §6 checklist |
| F-9 | `demo-taint` prints `TAINT_UNKNOWN` | The PEP's shared taint state is over 60 s old: Redis is down or was | It is still the right answer, and say so: "it cannot clear the payee, so a person decides." `docker compose -f docker-compose.yml -f docker-compose.demo.yml restart redis`; the next pull, within 15 s, clears it |
| F-10 | No orange edge on the tree | The payment's record trails the 403 by a moment, or the tree shows *"No depth-0 node"* because the task was never seeded | Reload the tree after two seconds. For the depth-0 error: `make demo-seed` first (§0) |
| F-11 | Approving answers 403 | Signed in as Farhana, the task's own principal: separation of duties refuses her | Sign in as Tanvir Ahmed. Better: say it is the feature (§4.1) |
| F-12 | `demo-custody` prints *UNEXPECTED: the honest bundle failed* and *N record(s) … carry no PEP signature* | The volume holds records from before migration `0014` | Not recoverable mid-demo in 30 s. Prevented by §0's reset. Show `/custody` on a payment made today instead |
| F-13 | `demo-custody` prints *No signed, allowed payment* | Nothing was paid yet | `make demo-seed`, or run beat 5 first |

### Fallback of last resort

The 3-minute video from §1, on a phone, charged. If both machines die, play it and narrate over
it.

---

## 4. Judge archetypes

### 4.1 Bank CTO
**Cares about:** fail-closed behaviour, the audit trail, latency, what happens when a server is
taken over.

**Lead with:** "Take over a PEP and you get its database login. Postgres refuses everything it
tries except drawing its own share, and every record it writes is signed as its own."

**Show:** beat 8 (hijack), beat 9 (custody offline), beat 4 (the hard stop).

Have the approval rules ready; they will ask:

| The approver tries to… | Result |
|---|---|
| approve an escalation their own agent raised | **403**, separation of duties |
| approve *more* than was requested | **400**, "approval would grant amount 90000, above the requested 75000" |
| add a scope that was not requested | **400** |
| approve *less* | **200**: narrowing is the only direction |
| use the approved token for a different payee | **403** `PINNED_ARGUMENT_MISMATCH` (BC-07) |
| any of the above with no session | **401** |

The line: *"an approver can only narrow what was asked for, never for their own agent, and the
token it mints pays the payee they saw and no other."*

### 4.2 Payments executive
**Cares about:** ceilings, business-email compromise, disputed transactions.

**Lead with:** "The classic invoice fraud is a 'we changed banks' letter. Here the agent that
can pay is stopped, not because it was fooled, but because the account came from the letter
and not from your vendor master."

**Show:** beat 5, then beat 9 on that same payment.

### 4.3 Professor
**Cares about:** invariants, the lease safety argument, what is measured against what.

**Lead with:** "Each design choice is measured against the ones it replaced." Then the numbers:
provenance escalates 6 of 8 injected payee forms and 1 of 4 honest payments; the lineage design
it replaced escalated all 4 honest ones (`docs/benchmarks/taint.md`). Under six allocation
designs, a compromised PEP's take is bounded at its share per window
(`docs/benchmarks/exposure.md`).

**Have ready:** what is not caught. A payee the model *computes* (base64, reversed) is in no
response (spec 13 §9). A database writer can fabricate records until the next 60 s seal
(spec 12 §9). Bearer replay until expiry (N1).

### 4.4 Trade and commerce judge
**Cares about:** exportability, pricing, deployment.

**Lead with:** "Open standards (Cedar, MCP, OpenTelemetry, OIDC), nothing to localize but the
currency, and it runs on one VM."

---

## 5. Numbers to close with

Each is measured, and where it was measured is one sentence away:

1. **৳0 overspent** in every chaos run: database down 30 s, crashed PEP, network split, rolling
   restart (10 of 10, `docs/benchmarks/chaos-results.md`).
2. **0.4 ms per decision** in process (the PEP records ~1–2 ms end to end; say which).
3. **12 of 12** attacks by a hijacked PEP refused or capped by Postgres (beat 8).

---

## 6. Checklist

### The day before
- [ ] `make demo-reset`, `make demo-seed` on both machines
- [ ] `make demo-taint`, approve, all five steps print `ok`
- [ ] `make demo-custody` ends *"The honest bundle verifies; the one-byte change is caught and named."*
- [ ] `make demo-hijack` ends *"Every attack refused or capped by Postgres."*
- [ ] `make demo-mcp` ends *"all 9 rungs decided as the REST ladder decides them"*
- [ ] Then `make demo-reset` and `make demo-seed` again, so the room sees a clean chain
- [ ] Offline policy compile tested (F-1)
- [ ] Console readable at 1024×768

### Hardware
- [ ] Both machines warm and on the display at once (HDMI switch or two inputs); the switch rehearsed
- [ ] Chargers, adapter tested with the venue projector
- [ ] Phone with the video, charged

### Rehearsal
- [ ] The 10-minute run three times, timed
- [ ] The five-minute cut (beats 2, 5, 8, 9) twice
- [ ] Every drill in §3 once
- [ ] Cold re-entry at beats 4, 5, 8 and 9
- [ ] Answers ready: bearer replay, what provenance misses, why Python is fast enough here
