/* Console UI primitives. No framework, no build step — the console is served as static
 * files from the control plane itself and has to keep working on an air-gapped demo
 * machine (DEMO.md drill F-1).
 *
 * Three things live here because three pages need them:
 *   tick()    — animates a number toward a new value instead of snapping to it
 *   drawer()  — the record inspector that slides in over a live feed
 *   kv()      — builds the label/value grid both drawers are made of
 */
(function (global) {
    "use strict";

    var reduceMotion = global.matchMedia
        ? global.matchMedia("(prefers-reduced-motion: reduce)").matches
        : false;

    function format(value, decimals) {
        return Number(value).toLocaleString(undefined, {
            minimumFractionDigits: decimals,
            maximumFractionDigits: decimals,
        });
    }

    /* Animate `el` from whatever it currently reads to `value`.
     *
     * The element keeps the last value on a property rather than re-parsing its own
     * text: the text is formatted with separators, and parsing it back is how you get a
     * counter that reads 1,234 and animates from 1. */
    function tick(el, value, options) {
        if (!el) return;
        var opts = options || {};
        var decimals = opts.decimals === undefined ? 0 : opts.decimals;
        var target = Number(value);
        if (!isFinite(target)) {
            el.textContent = "–";
            el._tickValue = 0;
            return;
        }

        var from = typeof el._tickValue === "number" ? el._tickValue : 0;
        el._tickValue = target;
        if (from === target) {
            el.textContent = format(target, decimals);
            return;
        }
        if (reduceMotion) {
            el.textContent = format(target, decimals);
            return;
        }

        if (el._tickFrame) global.cancelAnimationFrame(el._tickFrame);

        var duration = opts.duration || 520;
        var start = null;

        function frame(now) {
            if (start === null) start = now;
            var t = Math.min(1, (now - start) / duration);
            // easeOutExpo: fast commit, long settle. A linear count looks mechanical;
            // a bouncy one looks like a toy.
            var eased = t === 1 ? 1 : 1 - Math.pow(2, -10 * t);
            el.textContent = format(from + (target - from) * eased, decimals);
            if (t < 1) {
                el._tickFrame = global.requestAnimationFrame(frame);
            } else {
                el._tickFrame = null;
                el.textContent = format(target, decimals);
            }
        }
        el._tickFrame = global.requestAnimationFrame(frame);
    }

    /* Wire a drawer element and its backdrop once; returns { open, close }.
     *
     * Escape closes it and focus moves to the close button, because an operator who
     * opened a record with the keyboard should not have to reach for the mouse to get
     * back to the feed. */
    function drawer(drawerEl, backdropEl) {
        if (!drawerEl) return { open: function () {}, close: function () {} };

        function close() {
            drawerEl.classList.remove("open");
            drawerEl.setAttribute("aria-hidden", "true");
            if (backdropEl) backdropEl.classList.remove("open");
            var marked = document.querySelectorAll("tr.selected");
            for (var i = 0; i < marked.length; i++) marked[i].classList.remove("selected");
        }

        function open() {
            drawerEl.classList.add("open");
            drawerEl.setAttribute("aria-hidden", "false");
            if (backdropEl) backdropEl.classList.add("open");
            var closeBtn = drawerEl.querySelector(".close");
            if (closeBtn) closeBtn.focus();
        }

        if (backdropEl) backdropEl.addEventListener("click", close);
        var closeBtn = drawerEl.querySelector(".close");
        if (closeBtn) closeBtn.addEventListener("click", close);
        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape" && drawerEl.classList.contains("open")) close();
        });

        drawerEl.setAttribute("aria-hidden", "true");
        return { open: open, close: close };
    }

    /* Build a <dl class="kv"> body from [label, value, opts] triples. Entries whose
     * value is null/undefined/"" are dropped rather than rendered as blank rows: an
     * inspector full of empty fields hides the fields that are actually populated. */
    function kv(container, pairs) {
        if (!container) return;
        container.textContent = "";
        for (var i = 0; i < pairs.length; i++) {
            var label = pairs[i][0];
            var value = pairs[i][1];
            var opts = pairs[i][2] || {};
            if (value === null || value === undefined || value === "") continue;

            var dt = document.createElement("dt");
            dt.textContent = label;
            var dd = document.createElement("dd");
            if (opts.plain) dd.className = "plain";
            if (opts.node) {
                dd.appendChild(value);
            } else {
                dd.textContent = String(value);
            }
            container.append(dt, dd);
        }
    }

    /* A decision's outcome as a status badge: icon (from CSS) plus a word, never colour alone. */
    var OUTCOME_WORDS = { allow: "Allowed", deny: "Refused", escalate: "Escalated" };
    function pill(outcome) {
        var span = document.createElement("span");
        var key = String(outcome || "").toLowerCase();
        span.className = "pill " + key;
        span.textContent = OUTCOME_WORDS[key] || outcome || "?";
        return span;
    }

    /* `<svg class="icon"><use href="…#i-name"/></svg>`, for scripts that draw icons. */
    function icon(name, cls) {
        var ns = "http://www.w3.org/2000/svg";
        var svg = document.createElementNS(ns, "svg");
        svg.setAttribute("class", "icon " + (cls || ""));
        svg.setAttribute("aria-hidden", "true");
        var use = document.createElementNS(ns, "use");
        use.setAttribute("href", "/static/icons.svg#i-" + name);
        svg.appendChild(use);
        return svg;
    }

    /* A transient note in the corner: "Copied", "Approved". */
    function toast(text, kind) {
        var host = document.getElementById("toasts");
        if (!host) return;
        var el = document.createElement("div");
        el.className = "toast";
        el.setAttribute("role", "status");
        var names = { ok: "checkmark-circle-f", bad: "dismiss-circle-f", warn: "warning-f" };
        var ico = icon(names[kind] || "info");
        ico.style.color = kind === "bad" ? "var(--bad-solid)" : kind === "warn" ? "var(--warn-solid)"
            : kind === "ok" ? "var(--ok-solid)" : "var(--brand)";
        var msg = document.createElement("span");
        msg.textContent = text;
        el.append(ico, msg);
        host.appendChild(el);
        setTimeout(function () { el.remove(); }, 5000);
    }

    /* The shell: the search palette, the ledger status in the status bar, and the count of
     * escalations waiting on the rail. Every figure here is fetched from the control plane;
     * when a fetch fails the bar says so instead of keeping an old green. */
    function shell(config) {
        var pages = (config && config.pages) || [];
        var UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

        var backdrop = document.getElementById("palette-backdrop");
        var box = document.getElementById("palette");
        var input = document.getElementById("palette-input");
        var list = document.getElementById("palette-list");
        var opener = document.getElementById("open-palette");
        var items = [];
        var selected = 0;

        // Things a person does from anywhere, not only pages.
        var COMMANDS = [
            { label: "Start a task", sub: "Approve a ceiling and hand authority to agents", href: "/run", icon: "play" },
            { label: "Show refused decisions", sub: "Live decisions, filtered to deny", href: "/decisions?outcome=deny", icon: "dismiss-circle" },
            { label: "Review approvals", sub: "Escalations waiting for a person", href: "/escalations", icon: "approvals-app" },
            { label: "Write a policy in English", sub: "Compile, test against the corpus, activate", href: "/policy", icon: "document-bullet-list" },
            { label: "Switch who is acting", sub: "Sign in as another persona", href: "/auth/login", icon: "person" }
        ];

        // Recent tasks and agents, read from the newest audit records; kept for 30 seconds.
        var recent = null, recentAt = 0;
        function loadRecent() {
            if (recent && Date.now() - recentAt < 30000) return;
            recentAt = Date.now();
            fetch("/v1/audit/search?limit=200", { cache: "no-store" }).then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            }).then(function (d) {
                var tasks = new Map(), agents = new Map();
                (d.results || []).forEach(function (row) {
                    if (row.task_id) {
                        var t = tasks.get(row.task_id) || { id: row.task_id, n: 0, last: row.timestamp };
                        t.n += 1; tasks.set(row.task_id, t);
                    }
                    if (row.agent_id) {
                        var a = agents.get(row.agent_id) || { id: row.agent_id, n: 0, deny: 0 };
                        a.n += 1; if (row.outcome === "deny") a.deny += 1; agents.set(row.agent_id, a);
                    }
                });
                recent = { tasks: Array.from(tasks.values()).slice(0, 6), agents: Array.from(agents.values()).slice(0, 8) };
                if (box && box.classList.contains("open")) render();
            }).catch(function () { recent = { tasks: [], agents: [] }; });
        }
        function plural(n, one, many) { return n + " " + (n === 1 ? one : many); }
        function clock(ts) {
            var t = new Date(ts);
            return isNaN(t) ? "" : t.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
        }

        function render() {
            var q = input.value.trim();
            var ql = q.toLowerCase();
            function match() {
                if (!ql) return true;
                for (var i = 0; i < arguments.length; i++) {
                    if (String(arguments[i] || "").toLowerCase().indexOf(ql) !== -1) return true;
                }
                return false;
            }
            var groups = [];
            if (UUID.test(q)) {
                groups.push(["Task id", [
                    { label: "Open the identity tree for task " + q.slice(0, 8) + "…",
                      href: "/identity-tree?task_id=" + encodeURIComponent(q), icon: "organization", hint: "Tree" },
                    { label: "Search the audit chain for " + q.slice(0, 8) + "…",
                      href: "/audit?task_id=" + encodeURIComponent(q), icon: "history", hint: "Audit" }
                ]]);
            }
            groups.push(["Pages", pages.filter(function (p) { return match(p[2], p[1]); }).map(function (p) {
                return { label: p[2], href: p[0], icon: p[3], hint: "Page" };
            })]);
            groups.push(["Commands", COMMANDS.filter(function (c) { return ql && match(c.label, c.sub); }).map(function (c) {
                return { label: c.label, sub: c.sub, href: c.href, icon: c.icon, hint: "Command" };
            })]);
            if (recent) {
                groups.push(["Recent tasks", recent.tasks.filter(function (t) { return match(t.id); }).map(function (t) {
                    return { label: "Task " + t.id.slice(0, 8), sub: plural(t.n, "decision", "decisions") + " · last at " + clock(t.last),
                             href: "/identity-tree?task_id=" + encodeURIComponent(t.id), icon: "organization", hint: "Tree", mono: true };
                })]);
                groups.push(["Agents", recent.agents.filter(function (a) { return match(a.id); }).map(function (a) {
                    return { label: a.id, sub: plural(a.n, "decision", "decisions") + (a.deny ? " · " + a.deny + " refused" : ""),
                             href: "/audit?agent_id=" + encodeURIComponent(a.id), icon: "person", hint: "Audit", mono: true };
                })]);
            }
            items = [];
            list.replaceChildren();
            groups.forEach(function (g) {
                if (!g[1].length) return;
                var head = document.createElement("li");
                head.className = "group";
                head.setAttribute("role", "presentation");
                head.textContent = g[0];
                list.appendChild(head);
                g[1].forEach(function (it) {
                    var i = items.length;
                    items.push(it);
                    var li = document.createElement("li");
                    li.setAttribute("role", "option");
                    li.setAttribute("aria-selected", i === selected ? "true" : "false");
                    var text = document.createElement("span");
                    text.className = "text";
                    var label = document.createElement("span");
                    label.className = "label" + (it.mono ? " mono" : "");
                    label.textContent = it.label;
                    text.appendChild(label);
                    if (it.sub) {
                        var sub = document.createElement("span");
                        sub.className = "sub";
                        sub.textContent = it.sub;
                        text.appendChild(sub);
                    }
                    var hint = document.createElement("span");
                    hint.className = "hint";
                    hint.textContent = it.hint;
                    li.append(icon(it.icon), text, hint);
                    li.addEventListener("click", function () { location.href = it.href; });
                    li.addEventListener("mousemove", function () { if (selected !== i) { selected = i; mark(); } });
                    list.appendChild(li);
                });
            });
            if (!items.length) {
                var none = document.createElement("li");
                none.className = "group";
                none.setAttribute("role", "presentation");
                none.textContent = "Nothing matches “" + q + "”. Paste a full task id to open it.";
                list.appendChild(none);
            }
        }
        function mark() {
            Array.prototype.forEach.call(list.querySelectorAll('[role="option"]'), function (li, i) {
                li.setAttribute("aria-selected", i === selected ? "true" : "false");
                if (i === selected) li.scrollIntoView({ block: "nearest" });
            });
        }
        function open() {
            if (!box) return;
            backdrop.classList.add("open");
            box.classList.add("open");
            input.value = "";
            selected = 0;
            render();
            loadRecent();
            input.focus();
        }
        function close() {
            if (!box) return;
            backdrop.classList.remove("open");
            box.classList.remove("open");
        }
        if (box) {
            opener && opener.addEventListener("click", open);
            backdrop.addEventListener("click", close);
            input.addEventListener("input", function () { selected = 0; render(); });
            input.addEventListener("keydown", function (e) {
                if (e.key === "ArrowDown") { selected = Math.min(selected + 1, items.length - 1); mark(); e.preventDefault(); }
                else if (e.key === "ArrowUp") { selected = Math.max(selected - 1, 0); mark(); e.preventDefault(); }
                else if (e.key === "Enter" && items[selected]) { location.href = items[selected].href; }
                else if (e.key === "Escape") { close(); }
            });
            document.addEventListener("keydown", function (e) {
                if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K")) { e.preventDefault(); open(); }
            });
        }

        var ledger = document.getElementById("sb-ledger");
        var pools = document.getElementById("sb-pools");
        function setLedger(state, text, title) {
            if (!ledger) return;
            var names = { ok: "checkmark-circle-f", bad: "dismiss-circle-f", unknown: "info" };
            var ico = icon(names[state], "st-" + state);
            var span = document.createElement("span");
            span.textContent = text;
            ledger.replaceChildren(ico, span);
            if (title) ledger.title = title;
        }
        function refreshLedger() {
            fetch("/v1/budgets/dashboard", { cache: "no-store" }).then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            }).then(function (d) {
                var when = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
                if (d.invariants_ok) setLedger("ok", "Ledger invariants hold", "Checked " + when + " across " + d.budgets_checked + " budget(s)");
                else setLedger("bad", (d.violations || []).length + " ledger invariant violation(s)", "Checked " + when);
                if (pools) {
                    var leases = (d.gauges || []).reduce(function (n, g) { return n + (g.active_leases || 0); }, 0);
                    var n = (d.gauges || []).length;
                    pools.textContent = n + (n === 1 ? " budget pool · " : " budget pools · ") +
                        leases + (leases === 1 ? " active lease" : " active leases");
                }
            }).catch(function () {
                setLedger("unknown", "Ledger not reachable", "The control plane could not read the ledger");
                if (pools) pools.textContent = "";
            });
        }

        var count = document.getElementById("rail-escalations");
        function refreshEscalations() {
            if (!count) return;
            fetch("/v1/escalations", { cache: "no-store" }).then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            }).then(function (rows) {
                var n = Array.isArray(rows) ? rows.length : 0;
                count.textContent = String(n);
                count.hidden = n === 0;
                count.title = n + " waiting for a person";
            }).catch(function () { count.hidden = true; });
        }

        refreshLedger();
        refreshEscalations();
        setInterval(refreshLedger, 15000);
        setInterval(refreshEscalations, 15000);
    }

    /* 1-click clipboard copy affordance with transient success feedback */
    function copy(text, btn) {
        if (!text) return;
        navigator.clipboard.writeText(text).then(function () {
            if (!btn) return;
            btn.classList.add("copied");
            btn.setAttribute("title", "Copied to clipboard!");
            setTimeout(function () {
                btn.classList.remove("copied");
                btn.setAttribute("title", "Copy to clipboard");
            }, 1800);
        }).catch(function () {
            // Fallback for non-secure contexts
            var ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            try { document.execCommand("copy"); } catch (_) {}
            document.body.removeChild(ta);
            if (btn) {
                btn.classList.add("copied");
                setTimeout(function () { btn.classList.remove("copied"); }, 1800);
            }
        });
    }

    /* `৳500,000 ($4,167)` — the same string `console/money.py` renders on the server.
     *
     * The rate comes from `<body data-bdt-per-usd>`, which the server sets from its own
     * configuration, so the two can never disagree about it. Display only: every budget is
     * held and enforced in BDT. Taka whole when whole, else to two places; dollars whole
     * from $1,000 and to the cent below, so a small amount is not rounded into a wrong one. */
    function bdt(value) {
        var amount = Number(value);
        if (!isFinite(amount)) return "–";
        var rate = Number((document.body && document.body.dataset.bdtPerUsd) || 120);
        if (!(rate > 0)) rate = 120;
        var whole = Math.round(amount * 100) % 100 === 0;
        var taka = amount.toLocaleString("en-US", {
            minimumFractionDigits: whole ? 0 : 2,
            maximumFractionDigits: whole ? 0 : 2,
        });
        var usd = amount / rate;
        var big = Math.abs(usd) >= 1000;
        var dollars = usd.toLocaleString("en-US", {
            minimumFractionDigits: big ? 0 : 2,
            maximumFractionDigits: big ? 0 : 2,
        });
        return "\u09F3" + taka + " ($" + dollars + ")";
    }

    /* Row density for a grid: 40px by default, 32px compact. A page opts in with a toggle of
       its own; nothing is applied globally, so a table keeps the height its CSS gives it. */
    function setDensity(table, compact) {
        if (table) table.classList.toggle("density-compact", !!compact);
    }

    /* Truncated entity ID with 1-click clipboard copy affordance. Built from nodes, never
       innerHTML: the text is an id from the API and must stay text. */
    function copyChip(fullText, label) {
        if (!fullText) {
            var empty = document.createElement("span");
            empty.className = "muted";
            empty.textContent = "—";
            return empty;
        }
        var display = label || (fullText.length > 20 ? (fullText.slice(0, 8) + "…" + fullText.slice(-4)) : fullText);
        var span = document.createElement("span");
        span.className = "copy-chip";
        span.title = fullText + " (Click to copy)";
        span.onclick = function (e) {
            e.stopPropagation();
            copy(fullText, span);
        };
        var val = document.createElement("span");
        val.className = "chip-val mono";
        val.textContent = display;
        span.append(val, icon("copy", "chip-icon"));
        return span;
    }

    /* Policy results: show all, only failing, or only passing rows of the corpus tables. */
    function filterTests(mode) {
        document.querySelectorAll("table.results-table.filterable tbody tr").forEach(function (tr) {
            var isFail = tr.classList.contains("row-fail");
            tr.hidden = (mode === "failed" && !isFail) || (mode === "passed" && isFail);
        });
        document.querySelectorAll(".test-filter [data-mode]").forEach(function (btn) {
            btn.setAttribute("aria-selected", btn.getAttribute("data-mode") === mode ? "true" : "false");
        });
    }

    global.AgentIAM = {
        tick: tick,
        drawer: drawer,
        kv: kv,
        pill: pill,
        icon: icon,
        toast: toast,
        shell: shell,
        copy: copy,
        copyChip: copyChip,
        bdt: bdt,
        setDensity: setDensity,
        filterTests: filterTests,
        reduceMotion: reduceMotion
    };
})(window);
