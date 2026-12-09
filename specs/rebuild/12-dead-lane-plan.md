# Slice 12 — dead-lane plan: what to do with the 51 panes on a dead lane

Written 09/12/2026 01:52 BRT, host `desktop`. Read-only pass: no model was changed, no unit was
touched, no pane was renamed, no seat was restarted, no HTTP call left `127.0.0.1`.
Everything below cites the measurement or the `file:line` it came from.

## 0. Three premises in the brief that the live system contradicts

1. **Z.AI does not come back on 11/12 18:00.** The 7d window reset is real
   (`quota-meter.jsonl`: `util_7d 1.0`, `status_7d rejected`, `reset_7d 1797022800` = 11/12 18:00),
   but the lane is closed by a **second** clock: `GET :8766/__throttle/admission` →
   `allow:false, state:"capped", reason:"lane closed: no-usable-bearer", retry_after_s:385104`
   ⇒ **13/12/2026 12:47**, corroborated by
   `~/.local/state/zai-throttle-proxy/anthropic-throttle-proxy/retry-after-state.json`
   = `{"1affd614": 1797176830.9}` and by `lane-health` (`worst resets 13/12 12:47`). The dead-lane
   window is **4.5 days, not 2.7**.
2. **Only 29 of the 51 panes may move at all.** 11 are pinned leadership/gate seats
   (`fleet-rebalance` `PINNED_ROLES`, `~/NixOS/user-scripts/fleet-rebalance:68-70`) and 11 more
   hold private payloads on a Chinese-frontier lane — forbidden by the standing privacy rule.
   The movable set is 25 → `deepseek/deepseek-flash` + 4 → `google-web/gemini-4-neon`.
3. **MiniMax cannot be the overflow lane by arithmetic.** Measured service time is 16.4 s per
   request at 4 slots ⇒ 0.244 req/s; the lane already publishes 30 queued / p95 wait 95.9 s for 19
   panes. See §5.

## 1. The dead lanes, and when each one actually reopens

| Lane | Port | Wall | Evidence (measured now) | Reopens |
|---|---|---|---|---|
| `zai` (glm-5.3 ×44, glm-5.4 ×2) | 8766 | 7d window rejected **+** one bearer latched on a long Retry-After | `admission.retry_after_s 385104` (4.46 d); `retry-after-state.json {"1affd614":1797176830}`; 2 bearers / 12 slots, 0 inflight | **13/12 12:47** |
| `claude-lane` (opus ×2, sonnet ×1, haiku ×1) | 8765 | 7d window rejected on the gmail account (`util_7d 1.0`, `allowed_7d 0.631`), burn `{666a53af: long_24h 1.0, short_6h 1.0}` | `admission`: `allow:false, state:"capped", reason:"lane closed: no-usable-bearer", retry_after_s≈231435` (2.68 d); 3 bearers / 24 slots, 0 inflight | **11/12 18:00** |
| `codex-subscription` (gpt-6.2-sol ×1) | — | ChatGPT Pro usage limit, no local meter | `w53:p4` transcript 09/12 01:24:36: `"You have hit your ChatGPT usage limit (pro plan). Try again in ~2054 min."` | **≈10/12 11:38** (34.2 h) |
| `mimo` (no panes) | 8773 | seat quota meter exhausted or unreadable | `lane-health`: `state:"walled"`, `why:"admission /health HTTP 503: local policy: seat quota meter is exhausted…"` | unknown |

Open and answering right now: `deepseek` (no throttle unit at all, positive balance),
`minimax` :8794 (4 inflight, 30 queued), `opencode-zen` :8774, `opencode-go` :8770, `google-web` /
`agy-cli` (ungated, Western). `ingress` :8760 is healthy but refuses by lane, e.g.
`503 {"type":"error","error":{"type":"overloaded_error","message":"Funded Fable ingress una…`.
Z.AI panes see two distinct refusal texts, both from the proxy, not from the provider:
`429 throttle-proxy: this account is closed for 14270 s (upstream Retry-After) and no other…`
(`proxy.py:2732`) and `429 upstream retry-after window is active; failing fast instead of holding
the local gateway request` (`proxy.py:5563`). Two panes also show
`503 local policy: admission is quiesced; not accepting new work` — the quiesce gate.

## 2. Every pane whose lane is dead (51)

`Last work` = last transcript event that is **real work**; `ᴬ` = an `HCP-ANCHOR-20261208`
re-anchor message landed after it at 09/12 01:24 (that timestamp is an injection, not activity).
`Idle h` is measured from that timestamp to 09/12 01:48. `Status` is `agent_status` at the same
snapshot. Privacy class comes from the seat's `cwd` (vault ⇒ private, `~/Documents/Code/…/wa*`
and `bilu-bridge` ⇒ private third-party, everything else ⇒ public fleet code).

| Pane | Workspace | Name | Model | Last work | Idle h | Status | Privacy | → Lane |
|---|---|---|---|---|---|---|---|---|
| `w20:p1K` | 🧵 Pi Commons · Issue Resolution | Commons Orchestrator | zai/glm-5.3 | 06/12 23:16 ᴬ | 51 | done | public | HOLD — pinned |
| `w20:p1G` | 🧵 Pi Commons · Issue Resolution | Dokku Storage Research | zai/glm-5.3 | 06/12 13:36 | 60 | idle | public | deepseek/deepseek-flash |
| `w20:p1J` | 🧵 Pi Commons · Issue Resolution | Pi Commons Worker | claude-lane/claude-sonnet-5-5 | 13/11 11:13 | 615 | idle | public | google-web/gemini-4-neon |
| `w2P:p2W` | 🚦 Throttler Platform | Impeccable UX | claude-lane/claude-opus-5-5 | 05/12 18:25 | 79 | idle | public | google-web/gemini-4-neon |
| `w3W:pF` | 📊 Pi Statusline | Footer Code Audit | zai/glm-5.3 | 07/12 00:25 | 49 | idle | public | deepseek/deepseek-flash |
| `w3W:pE` | 📊 Pi Statusline | Competitor TUI Code | zai/glm-5.3 | 07/12 00:21 | 49 | idle | public | deepseek/deepseek-flash |
| `w4P:p3` | 🐏 Herdr Improvements | Patch Engineering | zai/glm-5.3 | 07/12 10:55 | 39 | idle | public | deepseek/deepseek-flash |
| `w4V:p1` | 🍽️ Token Diet | Token Diet Orchestrator | zai/glm-5.3 | 08/12 09:15 | 17 | idle | public | HOLD — pinned |
| `w4V:p2` | 🍽️ Token Diet | Leak Analyst | zai/glm-5.3 | 06/12 18:25 | 55 | idle | public | deepseek/deepseek-flash |
| `w52:pA` | ⚔️ COC Bot | COC_BOT 312 Cohort Forensics | zai/glm-5.3 | 07/12 22:21 | 27 | idle | public | deepseek/deepseek-flash |
| `w52:p9` | ⚔️ COC Bot | COC_BOT 310 Navigation Readiness | zai/glm-5.3 | 07/12 16:44 | 33 | idle | public | deepseek/deepseek-flash |
| `w52:pC` | ⚔️ COC Bot | COC_BOT 364 Runner Repair | zai/glm-5.3 | 07/12 16:23 | 33 | idle | public | deepseek/deepseek-flash |
| `w52:p1` | ⚔️ COC Bot | COC Orchestrator · coc-orchestrator-bo | zai/glm-5.3 | 07/12 10:56 | 39 | idle | public | HOLD — pinned |
| `w52:p8` | ⚔️ COC Bot | COC_BOT 265 Abilities Timing | zai/glm-5.3 | 07/12 10:55 | 39 | idle | public | deepseek/deepseek-flash |
| `w52:p3` | ⚔️ COC Bot | Prep Gate | zai/glm-5.3 | 07/12 10:55 | 39 | idle | public | HOLD — pinned |
| `w52:pF` | ⚔️ COC Bot | COC Orchestrator | zai/glm-5.3 | 07/12 10:54 ᴬ | 39 | idle | public | HOLD — pinned |
| `w52:p7` | ⚔️ COC Bot | COC_BOT 261 Target Selection | zai/glm-5.3 | 07/12 10:35 | 39 | idle | public | deepseek/deepseek-flash |
| `w52:pE` | ⚔️ COC Bot | Lock Regen | zai/glm-5.3 | 07/12 10:06 | 40 | idle | public | deepseek/deepseek-flash |
| `w52:p4` | ⚔️ COC Bot | Card Identity | zai/glm-5.3 | 07/12 09:32 | 40 | idle | public | deepseek/deepseek-flash |
| `w52:p6` | ⚔️ COC Bot | COC Endcard | zai/glm-5.3 | 07/12 00:34 | 49 | idle | public | deepseek/deepseek-flash |
| `w52:pD` | ⚔️ COC Bot | UX & Operator Evidence | zai/glm-5.3 | 07/12 00:09 | 50 | idle | public | HOLD — pinned |
| `w52:p5` | ⚔️ COC Bot | Ability Timing | zai/glm-5.3 | 06/12 23:57 | 50 | idle | public | deepseek/deepseek-flash |
| `w52:pB` | ⚔️ COC Bot | COC_BOT 314 Frame Timing | zai/glm-5.3 | 06/12 23:42 | 50 | idle | public | deepseek/deepseek-flash |
| `w52:p2` | ⚔️ COC Bot | Automation Engineer | zai/glm-5.3 | 06/12 23:37 | 50 | idle | public | deepseek/deepseek-flash |
| `w53:p2` | 🕸️ Web Automation | Mobile Engineer | zai/glm-5.3 | 07/12 10:33 | 39 | idle | public | deepseek/deepseek-flash |
| `w53:p5` | 🕸️ Web Automation | Web Automation Orchestrator · web-auto | zai/glm-5.3 | 07/12 00:33 | 49 | idle | public | HOLD — pinned |
| `w53:p3` | 🕸️ Web Automation | Quality QA | zai/glm-5.3 | 06/12 18:20 | 55 | idle | public | deepseek/deepseek-flash |
| `w53:p4` | 🕸️ Web Automation | Web Automation Orchestrator | codex-subscription/gpt-6.2-sol | 05/12 18:25 ᴬ | 79 | idle | public | HOLD — pinned |
| `w53:p1` | 🕸️ Web Automation | Web Automation Product | claude-lane/claude-haiku-5-5 | 05/12 18:25 | 79 | idle | public | google-web/gemini-4-neon |
| `w54:p3` | 🤖 WA Agents | WA Agents Orchestrator | zai/glm-5.3 | 06/12 23:20 | 50 | idle | private-3p | HOLD — pinned |
| `w54:p2` | 🤖 WA Agents | WAA Mapping Worker | zai/glm-5.3 | 06/12 18:16 | 56 | idle | private-3p | HOLD — private |
| `w56:pG` | 💬 Wa Daemon | Wa Reviewer | zai/glm-5.3 | 07/12 10:54 | 39 | idle | private-vault | HOLD — pinned |
| `w56:pH` | 💬 Wa Daemon | Wa Orchestrator | zai/glm-5.3 | 07/12 09:32 | 40 | idle | private-vault | HOLD — pinned |
| `w56:pC` | 💬 Wa Daemon | Wa MCP Engineer | zai/glm-5.3 | 06/12 23:17 | 51 | idle | private-vault | HOLD — private |
| `w56:pB` | 💬 Wa Daemon | Wa Health Engineer | zai/glm-5.3 | 06/12 19:20 | 54 | idle | private-vault | HOLD — private |
| `w56:pF` | 💬 Wa Daemon | Wa Release & CI | zai/glm-5.3 | 06/12 19:11 | 55 | idle | private-vault | HOLD — private |
| `w56:pD` | 💬 Wa Daemon | Wa Admin UI Engineer | zai/glm-5.3 | 06/12 18:36 | 55 | idle | private-vault | HOLD — private |
| `w56:pE` | 💬 Wa Daemon | Wa Sonar Debt | claude-lane/claude-opus-5-5 | 05/12 18:25 | 79 | idle | private-vault | google-web/gemini-4-neon |
| `w57:p15` | 🔬 Google Models in Pi | Lane Fixer | zai/glm-5.3 | 07/12 10:13 | 40 | idle | public | deepseek/deepseek-flash |
| `w57:p1Q` | 🔬 Google Models in Pi | Loop Worker Two | zai/glm-5.3 | 07/12 10:08 | 40 | idle | public | deepseek/deepseek-flash |
| `w57:p11` | 🔬 Google Models in Pi | Reconstruction Runner B | zai/glm-5.3 | 07/12 09:47 | 40 | idle | private-vault | HOLD — private |
| `w57:p4` | 🔬 Google Models in Pi | Antigravity Runtime Map | zai/glm-5.4 | 07/12 09:40 | 40 | idle | private-vault | HOLD — private |
| `w57:p1R` | 🔬 Google Models in Pi | Loop Worker Three | zai/glm-5.3 | 07/12 09:34 | 40 | idle | public | deepseek/deepseek-flash |
| `w57:p1` | 🔬 Google Models in Pi | Google Models in Pi | zai/glm-5.3 | 07/12 09:34 | 40 | idle | private-vault | HOLD — private |
| `w57:p0` | 🔬 Google Models in Pi | Reconstruction Runner A | zai/glm-5.3 | 07/12 09:32 | 40 | idle | private-vault | HOLD — private |
| `w57:p19` | 🔬 Google Models in Pi | Surface Prober | zai/glm-5.3 | 07/12 09:24 | 40 | idle | public | deepseek/deepseek-flash |
| `w57:p1D` | 🔬 Google Models in Pi | Docs Reconciler | zai/glm-5.3 | 07/12 09:20 | 40 | idle | public | deepseek/deepseek-flash |
| `w57:p7` | 🔬 Google Models in Pi | Antigravity Workspace Seat | zai/glm-5.4 | 07/12 00:47 | 49 | idle | private-vault | HOLD — private |
| `w57:pZ` | 🔬 Google Models in Pi | Antigravity Loop Steward | zai/glm-5.3 | 06/12 23:54 | 50 | idle | public | deepseek/deepseek-flash |
| `w57:p1P` | 🔬 Google Models in Pi | Loop Worker One | zai/glm-5.3 | 06/12 18:27 | 55 | idle | public | deepseek/deepseek-flash |
| `w58:p1` | 🔗 Fleet Work Admission | Work Admission Steward | zai/glm-5.3 | 06/12 18:50 | 55 | idle | private-vault | HOLD — private |

Reading of the table: 44 + 2 panes on Z.AI, 4 on claude-lane, 1 on codex. **50 idle, 1 `done`
(`w20:p1K`), 0 `working`, 0 `blocked`** — so no seat is mid-flight and every seat is eligible for
`herdr-seat-restart` (which refuses anything that is not idle/done and refuses multi-pane tabs;
verified: all 51 live in single-pane tabs). Idle spread is 17 h … 615 h; the oldest is `w20:p1J`
(last work 13/11 11:13).

## 3. Recommended lane per pane, and why

**Rule 1 — privacy class decides the pool, not cost.** A private pane may not move to
`deepseek` / `minimax` / `zai` / `opencode` (Chinese-frontier). Private + a Western lane
(`claude-lane`, `google-web`, `agy-cli`, `codex-subscription`) is permitted.

**Rule 2 — a pinned seat is never moved by a sweep.** `fleet-rebalance`'s `PINNED_ROLES` +
`PINNED_NAME_RE` (`~/NixOS/user-scripts/fleet-rebalance:68-70`) name `head|orch|orchestrator|gate|
review|reviewer|judge|lead|leadership`. Those seats carry a ladder of their own; a lane move needs
their owner's decision, not a rebalance.

**Rule 3 — cost is not the tiebreak here, because every candidate is idle.** All 51 consume zero
tokens until they work. What matters is (a) does the lane answer, (b) does it stay inside the
privacy class, (c) will it survive the re-wake burst.

| Bucket | n | Lane | Why |
|---|---|---|---|
| public, non-pinned | 25 | `deepseek/deepseek-flash` | the only lane with **capacity and no queue** (no throttle unit, positive balance, 10 panes already answering). `zai` is closed 4.5 d, `minimax` is saturated (§5), `zen` / `go` are chinese-frontier but rider-limited by `--ungated-budget 2`. |
| Western-origin, public or Western-private | 4 | `google-web/gemini-4-neon` | Western vendor, ungated, answers today; claude reopens 11/12, codex ≈10/12. **Caveat:** `w57` already runs 3 `google-web` panes, i.e. that lane is already over `--ungated-budget 2`. Adding 4 makes 7 on one ungated lane; the honest options are "pause two `w57` seats" or "accept 7". |
| pinned leadership/gate | 11 | **HOLD** | `w20:p1K`, `w4V:p1`, `w52:p1`, `w52:p3`, `w52:pD`, `w52:pF`, `w53:p4`, `w53:p5`, `w54:p3`, `w56:pG`, `w56:pH`. `w53:p4` (gpt-6.2-sol) is the only Western walled seat with a real deadline: 10/12 11:38. |
| private + chinese-frontier lane | 11 | **HOLD** | `w54:p2`, `w56:pB`, `w56:pC`, `w56:pD`, `w56:pF`, `w57:p0`, `w57:p1`, `w57:p4`, `w57:p7`, `w57:p11`, `w58:p1`. They stay dark until 13/12 12:47 unless the operator accepts a Western lane; no Chinese-frontier lane may carry them. |

`w56:pE` (`claude-opus-5-5`, private vault) falls in the Western bucket by rule 1, but the standing
preference for private work is a Sol seat — treat that one as the operator's call; it can simply
wait 2.7 d for claude-lane.

## 4. The move commands (written, not run)

Primary shape — in-place, keeps the seat's context, verified through the roster:
`herdr-prompt -s side-projects <pane> "/model <lane>"` (the same verb `fleet-rebalance --apply`
uses at `~/NixOS/user-scripts/fleet-rebalance:375-376`). One line each, in waves of ≤6 (§5):
wave 1 = `w20:p1G w53:p3 w4V:p2 w57:p1P w52:p2 w52:pB`, wave 2 = `w57:pZ w52:p5 w3W:pE w3W:pF
w52:p6 w57:p1D`, wave 3 = `w57:p19 w52:p4 w57:p1R w52:pE w57:p1Q w57:p15`, wave 4 = `w53:p2 w52:p7
w4P:p3 w52:p8 w52:pC w52:p9`, wave 5 = `w52:pA`.

```sh
herdr-prompt -s side-projects w20:p1G "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w20:p1J "/model google-web/gemini-4-neon"
herdr-prompt -s side-projects w2P:p2W "/model google-web/gemini-4-neon"
herdr-prompt -s side-projects w3W:pF "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w3W:pE "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w4P:p3 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w4V:p2 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:pA "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p9 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:pC "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p8 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p7 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:pE "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p4 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p6 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p5 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:pB "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w52:p2 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w53:p2 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w53:p3 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w53:p1 "/model google-web/gemini-4-neon"
herdr-prompt -s side-projects w56:pE "/model google-web/gemini-4-neon"
herdr-prompt -s side-projects w57:p15 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w57:p1Q "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w57:p1R "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w57:p19 "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w57:p1D "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w57:pZ "/model deepseek/deepseek-flash"
herdr-prompt -s side-projects w57:p1P "/model deepseek/deepseek-flash"
```

Verify after each wave (read-only):

```sh
herdr-mcp call herdr_roster '{"models":true}' | jq -r '.panes[]
  | select(.pane_id|IN("w20:p1G","w53:p3","w4V:p2","w57:p1P","w52:p2","w52:pB"))
  | "\(.pane_id)\t\(.provider)/\(.model)\t\(.agent_status)"'
```

Fallback shape — only when `/model` is refused because the lane is pinned by the seat's own
environment (provider `baseUrl` and auth are baked in at spawn). Rename first so the seat keeps its
identity, then replace it with the mandated `herdr-seat-restart` verb (dry-run by default; `--apply`
is what actually restarts). This **does** start a fresh session: the transcript file on disk stays
(roster `transcript` path) and is resumable, but the pane's live context is gone — that is why it is
the fallback and not the primary.

```sh
herdr agent rename w20:p1G dokku-storage-research
herdr-seat-restart --session side-projects --workspace w20 --tab w20:t1 --pane w20:p1G --model deepseek/deepseek-flash --apply

herdr agent rename w20:p1J pi-commons-worker
herdr-seat-restart --session side-projects --workspace w20 --tab w20:t2 --pane w20:p1J --model google-web/gemini-4-neon --apply

herdr agent rename w2P:p2W impeccable-ux
herdr-seat-restart --session side-projects --workspace w2P --tab w2P:t7 --pane w2P:p2W --model google-web/gemini-4-neon --apply

herdr agent rename w3W:pF footer-code-audit
herdr-seat-restart --session side-projects --workspace w3W --tab w3W:t2 --pane w3W:pF --model deepseek/deepseek-flash --apply

herdr agent rename w3W:pE competitor-tui-code
herdr-seat-restart --session side-projects --workspace w3W --tab w3W:t5 --pane w3W:pE --model deepseek/deepseek-flash --apply

herdr agent rename w4P:p3 patch-engineering
herdr-seat-restart --session side-projects --workspace w4P --tab w4P:t2 --pane w4P:p3 --model deepseek/deepseek-flash --apply

herdr agent rename w4V:p2 leak-analyst
herdr-seat-restart --session side-projects --workspace w4V --tab w4V:t2 --pane w4V:p2 --model deepseek/deepseek-flash --apply

herdr agent rename w52:pA coc-bot-312-cohort-forensics
herdr-seat-restart --session side-projects --workspace w52 --tab w52:tB --pane w52:pA --model deepseek/deepseek-flash --apply

herdr agent rename w52:p9 coc-bot-310-navigation-readiness
herdr-seat-restart --session side-projects --workspace w52 --tab w52:tA --pane w52:p9 --model deepseek/deepseek-flash --apply

herdr agent rename w52:pC coc-bot-364-runner-repair
herdr-seat-restart --session side-projects --workspace w52 --tab w52:tD --pane w52:pC --model deepseek/deepseek-flash --apply

herdr agent rename w52:p8 coc-bot-265-abilities-timing
herdr-seat-restart --session side-projects --workspace w52 --tab w52:t9 --pane w52:p8 --model deepseek/deepseek-flash --apply

herdr agent rename w52:p7 coc-bot-261-target-selection
herdr-seat-restart --session side-projects --workspace w52 --tab w52:t8 --pane w52:p7 --model deepseek/deepseek-flash --apply

herdr agent rename w52:pE lock-regen
herdr-seat-restart --session side-projects --workspace w52 --tab w52:tF --pane w52:pE --model deepseek/deepseek-flash --apply

herdr agent rename w52:p4 card-identity
herdr-seat-restart --session side-projects --workspace w52 --tab w52:t4 --pane w52:p4 --model deepseek/deepseek-flash --apply

herdr agent rename w52:p6 coc-endcard
herdr-seat-restart --session side-projects --workspace w52 --tab w52:t7 --pane w52:p6 --model deepseek/deepseek-flash --apply

herdr agent rename w52:p5 ability-timing
herdr-seat-restart --session side-projects --workspace w52 --tab w52:t6 --pane w52:p5 --model deepseek/deepseek-flash --apply

herdr agent rename w52:pB coc-bot-314-frame-timing
herdr-seat-restart --session side-projects --workspace w52 --tab w52:tC --pane w52:pB --model deepseek/deepseek-flash --apply

herdr agent rename w52:p2 automation-engineer
herdr-seat-restart --session side-projects --workspace w52 --tab w52:t2 --pane w52:p2 --model deepseek/deepseek-flash --apply

herdr agent rename w53:p2 mobile-engineer
herdr-seat-restart --session side-projects --workspace w53 --tab w53:t3 --pane w53:p2 --model deepseek/deepseek-flash --apply

herdr agent rename w53:p3 quality-qa
herdr-seat-restart --session side-projects --workspace w53 --tab w53:t4 --pane w53:p3 --model deepseek/deepseek-flash --apply

herdr agent rename w53:p1 web-automation-product
herdr-seat-restart --session side-projects --workspace w53 --tab w53:t1 --pane w53:p1 --model google-web/gemini-4-neon --apply

herdr agent rename w56:pE wa-sonar-debt
herdr-seat-restart --session side-projects --workspace w56 --tab w56:t8 --pane w56:pE --model google-web/gemini-4-neon --apply

herdr agent rename w57:p15 lane-fixer
herdr-seat-restart --session side-projects --workspace w57 --tab w57:t7 --pane w57:p15 --model deepseek/deepseek-flash --apply

herdr agent rename w57:p1Q loop-worker-two
herdr-seat-restart --session side-projects --workspace w57 --tab w57:tF --pane w57:p1Q --model deepseek/deepseek-flash --apply

herdr agent rename w57:p1R loop-worker-three
herdr-seat-restart --session side-projects --workspace w57 --tab w57:tG --pane w57:p1R --model deepseek/deepseek-flash --apply

herdr agent rename w57:p19 surface-prober
herdr-seat-restart --session side-projects --workspace w57 --tab w57:t8 --pane w57:p19 --model deepseek/deepseek-flash --apply

herdr agent rename w57:p1D docs-reconciler
herdr-seat-restart --session side-projects --workspace w57 --tab w57:t9 --pane w57:p1D --model deepseek/deepseek-flash --apply

herdr agent rename w57:pZ antigravity-loop-steward
herdr-seat-restart --session side-projects --workspace w57 --tab w57:t3 --pane w57:pZ --model deepseek/deepseek-flash --apply

herdr agent rename w57:p1P loop-worker-one
herdr-seat-restart --session side-projects --workspace w57 --tab w57:tE --pane w57:p1P --model deepseek/deepseek-flash --apply
```

Do **not** run either block at once: 29 concurrent seat replacements is the thundering herd that
killed six panes on 07/12 (see §5). One wave, verify, next.

## 5. How many panes MiniMax-M4 can carry before queue-depth rejection

Measured on :8794 (`/metrics`, 09/12 01:48):

* `anthropic_request_duration_seconds{model="MiniMax-M4"}` → count **3099**, sum **50831.48 s**
  ⇒ service time **S = 16.40 s** (mean; buckets: 1113 ≤10 s, 2523 ≤25 s, 2977 ≤60 s). The
  histogram doc says duration excludes queue wait, so S is pure service time.
* `max_concurrent 4`, one bearer (`api-key`), `min_dispatch_gap_ms 3000`, `queue_max_wait 900 s`
  (`THROTTLE_QUEUE_MAX_WAIT_S=900` in the unit env; the code default is 30 s —
  `config.py:337`, patient bound `config.py:341`).
* Live: `inflight 4, queued 30, served 3162`, `queue.wait_p50_s 77.1, wait_p95_s 95.9,
  wait_samples 256`; `anthropic_queue_wait_timeouts_total{bearer="api-key"} 146` fast-fails.

Drain algebra (`limiter.py:570` `_starts_within`, `:628` `_admissible_ahead`, `:647`
`_compute_drain`, `:715` `max_depth = max(0, admissible)`): with `slots = 4` free now, a request of
service time `S` may start at `t, t+S, t+2S …` while `≤ horizon`, so capacity is
`slots·(⌊horizon/S⌋+1) − 1`:

| Bound | Depth | Panes (1 request each) |
|---|---|---|
| published now (`queue_admit_max_depth`, `service_time_s 10.0`, `samples 0`, `source:"config"`) | **90** | 90 — a cold estimate, not a measurement |
| correct, from measured S = 16.40 s, 4 slots, 900 s | **219** | 219 |
| acceptable wait (p95 ≤ 120 s at the measured slope) | **≈45–50** | 45–50 |
| **tokens-per-minute wall measured 07/12** (`fleet-rebalance:5,150-151`) | — | **6** (six panes ⇒ two 429 TPM deaths) |

Empirical slope from the live queue: p50 77.1 s at 30 queued ⇒ **≈2.6 s of extra wait per queued
request** (the earlier 156-queued/36 s sample gave ≈4.3 s, so the instantaneous rate is 2.6–4.3 s).
At 900 s the queue would reject at ~219 positions — the estimator's number is right for a lane
nobody is using — but long before that, 146 queue-wait fast-fails and the TPM wall make the lane
useless.

**Verdict: 6 concurrent seats, hard ceiling 8, waves of 6.** The 25 `deepseek` panes must not be
piled onto MiniMax as a "cheaper than deepseek" alternative: at S = 16.4 s a single wake of 25 seats
is 25/0.244 ≈ 102 s of pure drain and roughly 4× the measured TPM tolerance.

One defect worth recording: `:8794/__throttle/admission` reports
`allow:false, state:"capped", reason:"no bearers observed yet"` while the same process serves 4
inflight / 3162 served on a bearer named `api-key`. Its admission view holds `measured_bearers 0,
slots 0, samples 0` — any client that honours `allow` is being told to stop on a healthy lane, and
its `queue_admit_max_depth 90` is not a capacity measurement.

## 6. Panes that must NOT be moved

* **Working seats — none on a dead lane.** All 9 `working` panes are already on live lanes
  (`minimax/MiniMax-M4`: `w2P:p39`, `w28:p3J`, `w28:p39`, `w28:p36`, `w28:p43`;
  `deepseek/deepseek-flash`: `w2P:p48`, `w2P:p49`, `w2P:p4A`, `w2P:p4B`). Nothing to protect there.
* **Typed drafts — none.** A scan of all 51 panes (`herdr pane read --lines 20 --source recent`,
  splitting on the input rule) returned an empty typed-input region for every one; the only
  non-empty surface is `w20:p1J`'s selection menu (`↑↓ navigate enter select escape/ctrl+c cancel`),
  a leftover picker, not a draft.
* **11 pinned leadership/gate seats** — `w20:p1K`, `w4V:p1`, `w52:p1`, `w52:p3`, `w52:pD`, `w52:pF`,
  `w53:p4`, `w53:p5`, `w54:p3`, `w56:pG`, `w56:pH`.
* **11 private-payload seats** — `w54:p2`, `w56:pB`, `w56:pC`, `w56:pD`, `w56:pF`, `w57:p0`,
  `w57:p1`, `w57:p4`, `w57:p7`, `w57:p11`, `w58:p1`.

## 7. If nothing is moved

The 46 Z.AI panes stay dark until **13/12 12:47** (4.5 d), the 4 claude seats until **11/12 18:00**,
`w53:p4` until **≈10/12 11:38** — and every one of them fails instantly and honestly
(`429 … failing fast`, 25–57 ms per attempt) rather than hanging, so the cost is idle capacity, not
burned quota. Moving them is a capacity decision, not an incident fix.

## Reproduce

```sh
curl -s http://127.0.0.1:8766/__throttle/admission | jq -c '{allow,state,reason,retry_after_s}'
curl -s http://127.0.0.1:8765/__throttle/admission | jq -c '{allow,state,reason,retry_after_s}'
curl -s http://127.0.0.1:8794/__throttle/health   | jq -c '{inflight,queued,served,queue}'
curl -s http://127.0.0.1:8794/metrics | grep -E 'duration_seconds_(count|sum)\{model="MiniMax-M4"|queue_wait_timeouts_total'
lane-health --json | jq -c '.detail|to_entries[]|{lane:.key,state:.value.state,why:.value.why,remaining_s:.value.remaining_s}'
herdr-mcp call herdr_roster '{"models":true}' > roster.json
```
