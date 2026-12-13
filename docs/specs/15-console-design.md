# Spec 15 — The Console's Design System and Shell

**Status:** accepted · **ADR:** ADR-100 · **Ticket:** the Builders Congress console redesign
**Code:** `agentiam_controlplane/console/static/style.css`, `console/static/ui.js`,
`console/static/icons.svg`, `console/templates/*.html`

> The console is what a judge sees for ten minutes and what an operator would use every day.
> It looked like a generated dashboard: slate greys, a sky-blue accent, monospace capitals,
> pills on everything, and copy that oversold ("Mathematical Balance Invariant Verified"). This
> spec replaces its look with Microsoft's Fluent 2 language, the one Windows 11, Teams and
> Office share, and fixes what the redesign is for: the demo's beats read from across a room,
> and an operator finds a record in two clicks.

## 1. Constraints

1. **Offline.** No CDN, web font or remote script. The demo machine may be air-gapped
   (`DEMO.md` drill F-1). Type is the system's: Segoe UI Variable on Windows 11, with Segoe UI,
   system-ui and sans-serif after it.
2. **No new runtime dependency, no build step.** Server-rendered Jinja, htmx and d3 stay.
   Icons are a vendored SVG sprite from Fluent UI System Icons (MIT), about 30 symbols,
   committed as `static/icons.svg` with its licence header (ADR-100).
3. **Nothing a test pins changes meaning.** Page text that tests assert stays; ids that
   scripts read stay. A redesign that needs a test weakened is wrong.
4. **Light theme only.** Projectors wash out dark themes; one theme done well beats two.

## 2. Tokens

All colour, type, spacing, radius and elevation come from custom properties on `:root`.
Nothing in a page's CSS names a hex value.

| Group | Tokens (Fluent 2 names in brackets) |
|---|---|
| Neutral surfaces | `--bg-canvas #F5F5F5` (neutralBackground3), `--bg-1 #FFFFFF`, `--bg-2 #FAFAFA`, `--bg-hover #F0F0F0`, `--bg-pressed #E0E0E0`, `--bg-selected #EBEBEB` |
| Strokes | `--stroke-1 #D1D1D1`, `--stroke-2 #E0E0E0`, `--stroke-3 #F0F0F0`, `--stroke-accessible #616161` |
| Text | `--fg-1 #242424`, `--fg-2 #424242`, `--fg-3 #616161`, `--fg-4 #707070`, `--fg-disabled #BDBDBD` |
| Brand (Teams indigo) | `--brand #5B5FC7`, `--brand-hover #4F52B2`, `--brand-pressed #444791`, `--brand-fg #4F52B2` (links, AA on white), `--brand-tint #E8EBFA`, `--brand-tint-2 #DCE0FA`, `--brand-stroke #9299F7` |
| Status: allowed | `--ok #0E700E` text, `--ok-bg #F1FAF1`, `--ok-stroke #9FD89F`, `--ok-solid #107C10` |
| Status: refused | `--bad #B10E1C`, `--bad-bg #FDF3F4`, `--bad-stroke #EEACB2`, `--bad-solid #C50F1F` |
| Status: escalated | `--warn #8A3707`, `--warn-bg #FFF9F5`, `--warn-stroke #FDCFB4`, `--warn-solid #DA3B01` |
| Status: neutral / info | `--info-bg #F5F5F5`, `--info-stroke #D1D1D1` |
| Type ramp | caption 12/16, body 14/20, body-strong 14/20 600, subtitle 16/22 600, title-3 20/28 600, title-2 24/32 600, title-1 28/36 600, display 40/52 600 |
| Spacing | 2, 4, 8, 12, 16, 20, 24, 32, 40 px (`--s-xxs` … `--s-xxxl`) |
| Radius | `--r-sm 2px`, `--r-md 4px` (controls), `--r-lg 6px`, `--r-xl 8px` (cards, panes) |
| Elevation | `--shadow-2`, `--shadow-4` (cards), `--shadow-8` (menus), `--shadow-16` (panes), `--shadow-28` (dialogs), Fluent's two-layer values |
| Motion | `--dur-fast 100ms`, `--dur-normal 200ms`, `--dur-slow 300ms`, `--ease cubic-bezier(.33,0,.1,1)` (decelerate); every transition is off under `prefers-reduced-motion` |

Status colour is never alone: an allowed, refused or escalated mark always carries its icon
and its word.

## 3. The shell

```
┌──────────────────────────────────────────────────────────────────────────┐
│ ▣ AgentIAM  │ demo-org            [ Search tasks, agents, records ⌘K ]  FR│ title bar 48px
├──────┬───────────────────────────────────────────────────────────────────┤
│  ⌂   │ Page title                                   page actions          │
│ Home │ One sentence on what this page is for.                             │
│  ▶   │ ───────────────────────────────────────────────────────────────── │
│ Run  │ [+ Primary] [Secondary] | [Subtle] [Subtle]        filters, density │ command bar
│  ⑆   │                                                                    │
│ Tree │                    content (cards, grids, canvas)                  │
│  …   │                                                                    │
├──────┴───────────────────────────────────────────────────────────────────┤
│ ● Ledger invariants hold · 1 pool · 1 lease · Live          120 BDT = 1 USD│ status bar 28px
└──────────────────────────────────────────────────────────────────────────┘
```

- **Title bar** (48px, `--bg-canvas`): app mark, product name, organization, a search box that
  opens the command palette (§5), and the signed-in person as a Fluent persona with a menu
  (sign out). The demo badge is a small tinted tag beside the name, not a pill.
- **Left rail** (68px, Teams-style): icon above a 10px label, one item per page. The active item
  has a 3px brand bar on its left and a filled icon. Order follows the demo: Home, Run, Tree,
  Decisions, Budgets, Escalations (with a count badge), Custody, Policy, Audit.
- **Page header**: title (title-2), one plain sentence, and actions on the right.
- **Command bar**: the page's verbs as Fluent toolbar buttons (icon plus label), grouped by
  dividers. Filters live here, not in a separate card.
- **Status bar** (28px, Office's): the ledger invariant, pools, leases, live connection and the
  display rate. It replaces the "INVARIANTS: OK" badge and the per-page footnote.
- **Details pane**: one right-side pane (400px, `--shadow-16`) for every record, decision,
  agent or escalation, with a header, sections and a footer of actions. `Esc` closes it.

## 4. Components

Each is a class in `style.css` with the states listed; pages compose them and add nothing.

| Component | Variants and states |
|---|---|
| `.btn` | primary, secondary (default), subtle, transparent; icon-only; small and medium; hover, pressed, focus-visible (2px `--stroke-accessible` ring, inset 1px white), disabled |
| `.field` (input, select, textarea) | label above, hint below, error message; Fluent's bottom-stroke that turns brand on focus |
| `.badge` | filled and tint × ok, bad, warn, brand, neutral; always icon plus word for a status |
| `.grid` (data grid) | sticky header, 40px rows (32px compact), hover, selected (brand tint plus left bar), numeric columns right-aligned with tabular figures, monospace only for ids and hashes, truncation with full value on hover and copy |
| `.card` | header (title, subtitle, action), body, footer; no coloured top borders |
| `.kpi` | label, value (title-1), unit, delta or note; never more than four in a row |
| `.message-bar` | info, success, warning, error; icon, text, optional action; inline in the page |
| `.pane` (details) | header with title, subtitle and close; scroll body of `.kv` sections; sticky footer |
| `.dialog` | for approve and deny; title, body, two buttons; focus trapped |
| `.toast` | bottom-right, 5 s, for "Approved", "Copied" and "Refused" |
| `.tabs` (pivot) | text tabs with a 2px brand underline |
| `.empty` | icon, one-line title, one sentence, one action |
| `.skeleton` | shimmer blocks for a grid row or a card while htmx loads |
| `.persona` | initials avatar, name, secondary text. The colour is Fluent's avatar palette indexed by the CRC-32 of the name (`console/avatars.py`), so a person is one colour on every screen; every palette colour carries white initials at 4.5:1 or better |

## 5. Behaviour for the demo

- **Command palette** (`Ctrl+K`): pages; commands (start a task, show refused decisions, review
  approvals, write a policy, switch who is acting); the recent tasks and agents read from the
  newest 200 audit records, a task opening its tree and an agent its audit trail; and a pasted
  task id. Grouped, keyboard-driven, built from DOM nodes only. Plain JavaScript over the routes
  the console already has.
- **The tree draws ancestors that made no calls.** `/v1/tree/{task}` is built from audit records,
  so a principal that only delegated has no node. Each node carries its token's block chain, so
  the page adds every missing ancestor as a dashed placeholder ("made no calls", "ceiling not on
  record") instead of refusing to draw.
- **Policy is an editor.** The Cedar bundle sits in a VS Code-light editor (line numbers, a
  highlighting layer under a real textarea, `Ctrl+Enter` to test, Reset, a status strip), with
  the offline compiler's six sentence shapes offered as one-click examples beside it. Results
  open on the failures, with each regression's change shown as *before → after*.
- **The tree opens on the newest task**, never on an empty overlay. A task picker in its
  command bar switches tasks.
- **Live is visible but calm:** a new decision slides into the grid with a brief brand tint;
  counts tick; nothing flashes red unless something was refused.
- **Projector check:** every page is checked at 1366×768 and 1920×1080 at 100 %, and at 820 px
  wide. Nothing scrolls sideways; the main object of the page is in the first screen.
- **Copy is plain.** "Ledger invariants hold", not "Cryptographic Verification". Every number
  says what it counts. No capitals for emphasis, no monospace for prose.

## 6. Delivery in chunks

Each chunk ends with a Playwright pass over every page it touched, at the three sizes, with
zero console errors and no sideways scroll, and with `test_controlplane_ui.py`,
`test_run_page.py` and the console integration tests green.

| Chunk | Scope |
|---|---|
| 1 | Tokens, icons, shell (title bar, rail, header, command bar, status bar), base components |
| 2 | Home (was Overview): budget pool, decisions today, escalations waiting, health list |
| 3 | Identity tree: newest task by default, task picker, node cards, docked details pane, legend |
| 4 | Decisions, Audit, Escalations: data grids, filters in the command bar, details pane, approve dialog |
| 5 | Budgets, Custody, Policy, Run: forms, the custody graph, the policy editor |
| 6 | Login, command palette, toasts, skeletons, motion; full audit at three sizes |

All six are delivered. The aliases that kept the pre-redesign variable names working
(`--surface`, `--text-3`, `--border` and the rest) are removed: no rule or template uses one.
