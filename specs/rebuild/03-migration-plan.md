> Canonical copy: `~/Documents/Notes/1. Projects/Throttler/evidence/2026-12-08-rebuild/03-migration-plan.md`

# Slice 03 — strangler migration plan (read-only analysis)

Author: seat p2S, 08/12/2026 22:2x BRT. Base claim in the README: `c966774` (#159).
Read-only: nothing in `~/Documents/Code/yolo-labz/anthropic-throttle-proxy` or `~/NixOS` was edited, and no HTTP or network call was made (so every "acceptance" command below is designed and cited, not executed).

Repo citations are file:line in the proxy repo at `e4c3ffd` (what `forgejo/main` resolves to locally, and — see §0 — what the gateway is actually running). Nix citations are `~/NixOS/...` as found on disk today.

---

## 0. Measured starting state (this is the incident in numbers)

I identified every running lane binary by build output, not by the unit file, so a stale unit cannot hide:

| Port | Unit | Build (store path) | Commit it was built from | How identified |
|---|---|---|---|---|
| 8765 | `throttler-gateway` | `lvnk3d9…-throttler-gateway-0.1.0` | `e4c3ffd` (#158) | `proxy.py` blob `b5ca2e0` + present `state_paths.py`/`history.py` from #158 |
| 8760 | `throttler-ingress` | `lvnk3d9…` (same) | `e4c3ffd` | same package, same build |
| 8766 | `zai-throttle-proxy` | `hjs04x3c…` | `e71aa4b` (#156) | same `proxy.py` blob but **no** `state_paths.py` → one commit behind |
| 8794 | `minimax-throttle-proxy` | `6k20f5j6…` | `c966774` (#159) | `minimax.py` blob `dfce1c7c` == `c966774:src/anthropic_throttle_proxy/minimax.py` |
| 8773 / 8770 / 8785 | `mimo-throttle-proxy`, `opencode-{go,zen}-throttle-proxy` | `lvnk3d9…` | `e4c3ffd` | same build as :8765 |
| 8769 | `codex-lane-proxy` | `g9y2vpaj…-claude-code-proxy-0.1.30` | n/a (other project) | `ExecStart … claude-code-proxy serve --port 8769` |
| 8767 | (kimi lane listener) | not inspected | — | `ss -ltnp` shows the port open |
| 8768 | deepseek lane | **not listening** | — | `ss -ltnp`; retired at the router (below) |

**Three different builds of the same gateway run at once, from three different commits** (:8765/:8760/:8773/:8770/:8785 at `e4c3ffd`, :8766 at `e71aa4b`, :8794 at `c966774`). The MiniMax lane is one commit *ahead* of the mirror and the Z.AI lane one commit *behind*: a lane's code is already coupled to whatever rev the shared pin happened to be on at activation.

**The Nix pin is three-way inconsistent:**

- Committed pin: `rev = "b1ea3c1b…"` (proxy `#120`), `git blame` on the committed file.
- Working tree (uncommitted, dated 08/12): `rev = "75465a15…"` plus a new `hash` (`git diff pkgs/throttler-gateway/default.nix`, 2+/2−). **`75465a15` is not an object in the local proxy clone** (`git cat-file -t` fails; not reachable from `forgejo/main` = `e4c3ffd` nor `origin/main` = `c966774`), and **no store path exists that was built from it**.
- What is actually running: `e4c3ffd`, `e71aa4b`, `c966774` — i.e. **neither pin**.

So today's "pin regression" is not a wrong hash; it is that the pin is undeclared state: an uncommitted edit to the single shared source of every lane, unbuilt, unverifiable offline, while three other revs serve traffic.

**The runtime has no source identity.** `/__throttle/health` publishes `build` = the site-packages directory (`proxy.py:8927`, set at import in `src/anthropic_throttle_proxy/__init__.py:15`) and `version` = `0.1.0`. That proves *which store path is in memory*; it cannot prove *which commit*, so "running rev == Nix pin" is currently **unimplementable** without a build-time embed (§3.1).

**Configuration is not declared state either.** `~/.config/systemd/user/throttler-gateway.service.d/` holds **7** hand-written drop-ins (one of them, `zz-reset-20261114-p2M.conf`, historically pinned `ExecStart` to `32408c5`); the MiniMax unit has a drop-in that *replaces ExecStart outright* (`20-no-plan-admission.conf`, 08/12 16:10: the plan-admission module classified a credential as closed while inference answered 200, so admission was disabled by hand). `config_override_drift` (`proxy.py:8947`) detects overrides that contradict the unit; a drop-in that rewrites `ExecStart` bypasses it entirely.

**Every lane already has its own process, port and state directory** — `XDG_STATE_HOME` is per lane (`zai-throttle-proxy`, `mimo-throttle-proxy`, `opencode-throttle-proxy`, `minimax-throttle-proxy`), and only :8765 uses the default `~/.local/state/anthropic-throttle-proxy`. What is *shared* is: the code package (one `pkgs.callPackage ../../pkgs/throttler-gateway` in 8 modules — `modules/home/throttler-gateway.nix:57`, `zai-throttle-proxy.nix:16`, `opencode-throttle-proxy.nix:34`, `deepseek-throttle-proxy.nix:43`, `mimo-throttle-proxy.nix:14`, `mimo-desktop-subscription.nix:10`, `mimo-dashboard.nix:22`, `throttler-ingress.nix:53`), the pin, the `/ui` dashboard served only from :8765, and the ingress router.

**The ingress is the single point that couples providers.** `LANES` is built once at import (`src/anthropic_throttle_proxy/ingress.py:291` → `routing.default_lanes()`, `routing.py:199-330`), which hard-codes every provider URL and model remap in one table; lane saturation is process-local state with a cooldown (`ingress.py:185`); and **129 references to `http://127.0.0.1:8760` exist across `~/NixOS/modules` and `~/.pi/agent/models*.json`**, so for most clients :8760 is the front door and every provider's traffic passes one process. Only two lanes are eligible there today: `INGRESS_ANTHROPIC_LANE_URL=http://127.0.0.1:8765`, `INGRESS_GLM_LANE_URL=http://127.0.0.1:8766`, while `INGRESS_KIMI_LANE_URL=` and `INGRESS_DEEPSEEK_LANE_URL=` are explicitly empty, which `routing.py:314-325` defines as *retire the lane* — yet a listener still exists on :8767.

**Verified for the brief's item 1:** the MiniMax lane does run its own proxy instance on **:8794**, with `THROTTLE_UPSTREAM=https://api.minimax.io/anthropic`, its own state dir, its own build, and `THROTTLE_MINIMAX_ADMISSION_FILE`/`THROTTLE_MINIMAX_STATE_FILE` — a genuinely separate instance, but **not a separate code base** (same wheel) and **not a lane the router can see** (absent from `default_lanes()`, `routing.py:246-330`).

---

## 1. Cut order, and why

Rule used: **a lane moves when it already runs as its own process, its blast radius is smallest, and it exercises the mechanism the next step needs.** Never move the lane that owns the dashboard, the ledger and the interactive clients until last.

| # | Lane (port) | Why here |
|---|---|---|
| 0 | Preparation: freeze the pin, add the build-rev embed, add the three checks (§3) | Every later step compares against a pin; without an identity the checks cannot run |
| 1 | **MiniMax** (:8794) | Already the most isolated instance (own unit, state, upstream, own `minimax.py`); the move is *formalise provenance*, with no traffic to switch and no Claude Code client. It is also the only lane whose rev is ahead of the mirror, so it is the natural proof that a lane may pin its own rev |
| 2 | **MoMi** (:8773) + **OpenCode go/zen** (:8770/:8785) | Same shape, near-zero interactive blast radius, but they share `mimo-dashboard.nix:22` — moving them forces the fleet-strip decoupling that step 6 depends on |
| 3 | **Z.AI** (:8766) | Own process but a stale build (`e71aa4b`): this is the first *rebump*, i.e. the rehearsal of a bad deploy on a lane with real traffic and a measurable meter |
| 4 | **Codex** (:8769) | Not our package at all (`claude-code-proxy`): proves the lane contract is HTTP-only and does not require the Python wheel. Nothing to migrate — only to declare and pin |
| 5 | **Kimi** (:8767) | Listening but retired at the router (`INGRESS_KIMI_LANE_URL=`). Decide *retire* (stop the unit, keep the declaration) or *re-admit* (restore the URL); do not carry a listener the router cannot select |
| 6 | **Anthropic** (:8765) | Last: it owns `/ui` (only dashboard), the usage ledger, credential state, the fleet-health strip and every interactive Claude Code client |
| 7 | **Ingress** (:8760) | Only after every lane is independently reachable and own-rev'd. Two end states: a stateless config-driven dispatcher (lane table from YAML, no per-lane code) or retirement, since clients already hold per-lane URLs |

Ordering invariant: **no step may increase the number of distinct builds in service.** Steps 1–5 each end with the lane's build equal to its declared pin; step 6 is the only step where the package rev changes for the bulk of traffic, and it comes after the checks have run green on four other lanes for at least a week.

---

## 2. Per-step plan

Common shape: **new instance in parallel → traffic switch → acceptance → rollback.** "Parallel" always means a *new port, new unit, new state dir*, never an in-place restart of a serving lane (restart-during-incident is what made 08/12 worse: the gateway was restarted at 21:39 while the pin was moving).

### Step 1 — MiniMax (:8794 → declared lane)

- **Parallel:** current :8794 keeps serving. Add `modules/home/minimax-throttle-proxy.nix` (does not exist in the current `~/NixOS` tree — see §5) with `package = <pin>` as a *lane-local* option, and a shadow instance on **:8795**, own state dir, same upstream. Shadow runs `THROTTLE_QUEUE_MODE=observe` so it cannot refuse a request that the live lane would serve.
- **Traffic switch:** none in this step. The only user-visible change is that the hand-written ExecStart drop-in (`20-no-plan-admission.conf`) becomes a declared option (`planAdmission = false`) so it stops being invisible drift. Then retire the shadow and point the lane at its declared package.
- **Acceptance (all must pass):**
  1. `curl -sS 127.0.0.1:8794/__throttle/health | jq -r .rev` equals the rev pinned for the lane (needs §3.1).
  2. `.build` equals `$(systemctl --user show minimax-throttle-proxy -p ExecStart --value | grep -oE '/nix/store/[a-z0-9]+-throttler-gateway-0.1.0')`.
  3. `ls "<build>"/lib/python3*/site-packages/anthropic_throttle_proxy/minimax.py` exists (the lane's own module — this is what distinguishes :8794 from :8765 today).
  4. `systemctl --user cat minimax-throttle-proxy | grep -c '^ExecStart='` is exactly **1** and the unit has **no** drop-in under `~/.config/systemd/user/minimax-throttle-proxy.service.d/`.
  5. `/__throttle/admission` on :8794 still reports the plan admission state the operator chose, and `.config_override_drift` is empty.
- **Rollback (one command):** `nixos-smart-switch --rollback` (previous generation: the old unit and its drop-in are both in the earlier closure). Nothing in the data path moved, so there is no traffic to re-point.

### Step 2 — MoMi (:8773) + OpenCode go/zen (:8770/:8785)

- **Parallel:** bring up `mimo-throttle-proxy-next` on **:8776** and `opencode-*-next` on **:8786/:8787** (free, unused ports), own `XDG_STATE_HOME`, same upstreams (`https://token-plan-sgp.xiaomimimo.com`, `https://opencode.ai/inference/go`, zen gateway).
- **Traffic switch:** the clients' own base URLs (`~/.pi/agent/models.json` entries at 8773/8774 — one file, one `sed`, one pi restart), not the ingress.
- **Acceptance:**
  1. Step-1 checks 1–4 applied per unit.
  2. One live request through the new port returns the same status class as the old port, and a ledger row with the same `model`/`project` appears under the new `XDG_STATE_HOME` (`mimo-throttle-proxy/usage-ledger.jsonl`).
  3. The dashboard fleet strip (`THROTTLE_FLEET_HEALTH` on :8765) lists the new lane and shows a fresh `upstream_egress_last_check` — this is the decoupling test: the strip must read a lane it does not share a process with.
  4. The old units are stopped (`systemctl --user is-active mimo-throttle-proxy` = inactive) and their ports are closed.
- **Rollback (one command):** `sed -i 's/127.0.0.1:8776/127.0.0.1:8773/' ~/.pi/agent/models.json && pi restart` — the old unit was never stopped during the parallel phase, so it is still warm. (Old units are stopped only *after* acceptance.)

### Step 3 — Z.AI (:8766), the rebump rehearsal

- **Parallel:** `zai-throttle-proxy-next` on **:8768** (free; the deepseek listener is gone) with `THROTTLE_QUEUE_MODE=observe` and a *read-only* upstream credential; own state dir `/home/notroot/.local/state/zai-throttle-proxy-next`.
- **Traffic switch:** `INGRESS_GLM_LANE_URL=http://127.0.0.1:8768` (the ingress already holds the switch in one env var, `routing.py:246`), then upgrade the *live* :8766 in place only after the shadow has served 24 h of observe parity.
- **Acceptance:**
  1. Steps-1 checks, plus `.rev` for :8766 equals the single fleet pin.
  2. Parity: `POST /v1/messages` against :8766 and :8768 produce the same `upstream` and the same status class; `/__throttle/admission` differs only in counters.
  3. The GLM model remap (`routing.py:214-216`, `INGRESS_GLM_MODEL`) resolves to the same id on both.
  4. Ingress health shows **both** lanes and the spill chain (`x-anthropic-throttle-lane` header) names the new port.
  5. No 5xx above the pre-change rate for 24 h; no new `retry-after-fast-fail` source in the journal.
- **Rollback (one command):** `INGRESS_GLM_LANE_URL=http://127.0.0.1:8766` (restore the env in the module + `nixos-smart-switch`); the old process was never stopped.

### Step 4 — Codex (:8769)

- **Parallel:** none needed — it is already a separate binary. The change is declaration only: pin `claude-code-proxy` in its own module option (today it is a store path in ExecStart, `g9y2vpaj…-claude-code-proxy-0.1.30`).
- **Traffic switch:** none.
- **Acceptance:** the ingress' codex lane health shape still normalises (`health_url` default `http://127.0.0.1:8769/healthz`, `routing.py:302-311`); `INGRESS_CODEX_CODE_MODEL=gpt-6-astra` (live env) still resolves; a `code` role request reaches :8769.
- **Rollback:** none required (declaration only); `nixos-smart-switch --rollback` if the module edit is wrong.

### Step 5 — Kimi (:8767): retire or re-admit

- **Decision first, then one of two one-line changes.** Today the router retires it (`INGRESS_KIMI_LANE_URL=` empty, `routing.py:314-325`) while a listener exists.
- **Retire:** stop and disable the unit; acceptance = port closed, `default_lanes()` no longer reports `kimi` in the health payload, and no client config references :8767.
- **Re-admit:** set `INGRESS_KIMI_LANE_URL=http://127.0.0.1:8767`; acceptance = the lane appears in the ingress health with a fresh poll and a `select_lane` can name it.
- **Rollback:** the opposite of the chosen line (env var / `systemctl --user enable --now`), one command.

### Step 6 — Anthropic (:8765), the dashboard and the ledger

- **Parallel:** `throttler-gateway-next` on **:8796**, same upstream (`https://api.anthropic.com`), **separate state dir** (a copy of credential-state + retry-after-state, not a symlink), `THROTTLE_QUEUE_MODE=observe`, and *no* `/ui` exposure to users yet. Traffic mirrored by the ingress' anthropic lane pointing at :8796 for one named role only (e.g. `judge`), so a failure is bounded to non-interactive work.
- **Traffic switch (two stages):** (a) role `judge` via `INGRESS_ANTHROPIC_LANE_URL` → :8796 for 24 h; (b) interactive clients' `ANTHROPIC_BASE_URL` (126 refs to :8760 in NixOS + pi config mean most clients go through the ingress anyway; the direct ones are `modules/home/anthropic-lane.nix`'s `listenPort` and pi's `claude-lane` provider).
- **Acceptance:**
  1. Steps-1 checks **plus** the UI asset smoke (§3.2) and the build-rev check (§3.1).
  2. `/__throttle/health` field-for-field equal on both ports except counters, `served`, and `build`.
  3. One completed Opus/Sonnet summary writes a ledger row with the same schema; `usage-ledger.jsonl` on the new state dir is non-empty within 15 min.
  4. `/ui` returns 200 and every module in the page's HTML answers 200 with `?v=` equal to the build's asset revision.
  5. `config_override_drift` empty on the new lane; the 7 drop-ins are either declared options or gone.
- **Rollback (one command):** `INGRESS_ANTHROPIC_LANE_URL=http://127.0.0.1:8765` (the old process stays warm and is only stopped after 48 h of green).

### Step 7 — Ingress (:8760)

- **Parallel:** a config-only router reading a YAML lane table (URL, roles, health/admission paths, model map, `proxy_owns_key`) — the exact fields of `Lane` in `routing.py:199-330` — with no provider names in code.
- **Traffic switch:** clients already point at :8760; the switch is that the new router serves the same paths. Stage by client group, not by role.
- **Acceptance:** for each lane, the router's decision for a synthetic request of each role matches the old router's; saturation cooldown still bounds spill (`ingress.py:185`); `x-anthropic-throttle-lane` names the same lane as before for 100 sampled requests.
- **Rollback:** keep the old ingress on :8761 and flip the client base URL back (one `sed`), or `nixos-smart-switch --rollback`.

---

## 3. Deploy-safety fixes the incident proved necessary

Each is written as a check with its expected output, and each names the gap that makes it fail today.

### 3.1 Build identity: running source rev == Nix pin

**Gap (measured):** health publishes `build` (store path) and `version` (0.1.0), never a rev (`proxy.py:8927`, `__init__.py:15`). Three revs serve traffic and neither declared pin matches any of them; the working-tree pin (`75465a15`) is not even an object in the mirror.

**Fix (two parts):**
1. Build-time embed: in `~/NixOS/pkgs/throttler-gateway/default.nix`, `postPatch` writes `src/anthropic_throttle_proxy/_rev.py` with `REV = "${src.rev}"` (and `DATE = "<build date>"`), and `__init__.py` re-exports it next to `__build__`; `proxy.py:8927` publishes `"rev": _rev.REV`.
2. The check, one command per lane:

```sh
rev_pin=$(grep -oE 'rev = "[0-9a-f]{40}"' ~/NixOS/pkgs/throttler-gateway/default.nix | grep -oE '[0-9a-f]{40}')
for u in throttler-gateway zai-throttle-proxy minimax-throttle-proxy mimo-throttle-proxy; do
  port=$(systemctl --user show "$u" -p Environment --value | tr ' ' '\n' | grep -oE '^THROTTLE_PORT=[0-9]+' | cut -d= -f2)
  rev_run=$(curl -fsS "127.0.0.1:$port/__throttle/health" | jq -r .rev)
  build=$(curl -fsS "127.0.0.1:$port/__throttle/health" | jq -r .build)
  exec_start=$(systemctl --user show "$u" -p ExecStart --value | grep -oE '/nix/store/[a-z0-9]+-throttler-gateway-0.1.0')
  [ "$rev_run" = "$rev_pin" ] || echo "FAIL $u rev=$rev_run pin=$rev_pin"
  case "$build" in "$exec_start"*) ;; *) echo "FAIL $u build=$build exec=$exec_start" ;; esac
done
```

The second test (already possible today, from the runbook's §7b) catches *activated-but-not-restarted*; only the first catches *stale pin*. Both must pass before any step in §2 is declared done.

### 3.2 UI asset smoke: every module in `/ui/static` answers 200

**Gap (measured):** modules are served by `static_module` (`ui/routes.py:159`, route at `1915`, `add_static` at `1916`), versioned by `_ASSET_V`, a content hash of `ui/static/` + templates + `routes.py` + every `*.py` in the package (`ui/routes.py:106-145`). The incident's symptom — live modules 404 while the service is "up" — is exactly what a page that references a module the running build does not contain looks like. `ui/static/` holds 8 files today (`favicon.svg`, `observatory.css`, `observatory_live_charts.js`, `observatory_live_dashboard.js`, `observatory_live.js`, `observatory-shell.css`, `observatory-visuals.css`, `style.css`).

**Check (enumerate from the running build, never a hard-coded list):**

```sh
build=$(curl -fsS 127.0.0.1:8765/__throttle/health | jq -r .build)
for f in "$build"/ui/static/*; do
  n=$(basename "$f"); code=$(curl -s -o /dev/null -w '%{http_code}' "127.0.0.1:8765/ui/static/$n")
  [ "$code" = 200 ] || echo "FAIL $n -> $code"
done
# and every module the page actually references, with its pinned version:
curl -fsS 127.0.0.1:8765/ui | grep -oE '/ui/static/[A-Za-z0-9_.-]+\.js[^"]*' | sort -u |
  while read -r u; do
    c=$(curl -s -o /dev/null -w '%{http_code}' "127.0.0.1:8765$u"); [ "$c" = 200 ] || echo "FAIL $u -> $c"
  done
```

Acceptance: zero `FAIL` lines and exactly 8 files enumerated. Run it *after every activation*, per lane that serves `/ui` (today only :8765), in the same script as 3.1.

### 3.3 A stale pin cannot be activated silently

**Gap (measured):** the pin line is uncommitted in a shared GitButler checkout (`git blame` → "Not Committed Yet", 08/12), and the rev it names is absent from the mirror. Nothing in the build path refuses that.

**Fix:** extend the existing check rather than adding a new mechanism — `flake-modules/checks/pi.nix:1392` already asserts package identity across the fleet (`assert gatewayPackage == config.packages.anthropic-throttle-proxy`, plus `legacyCandidate.src.rev`). Add to the same check:

1. **Reachable:** `git -C <mirror checkout> cat-file -e "<pin>^{commit}"` — fails the check when the pin is not an object in the mirror (today: fails on `75465a15`).
2. **Ancestor:** `git merge-base --is-ancestor <pin> forgejo/main` — fails when the pin is off the mirror's main (a force-push or a foreign rev).
3. **Committed:** the pin line comes from `HEAD:pkgs/throttler-gateway/default.nix`, not the worktree; a dirty pin prints `FAIL pin is uncommitted` and the check runs against HEAD. This is the guard against *this* incident's shape.
4. **Per-lane:** every `modules/home/*.nix` that calls `pkgs.callPackage ../../pkgs/throttler-gateway` either inherits the shared pin or declares a lane pin from the same allow-list; no lane may pin a rev the check has not verified (so the MiniMax lane's `c966774` becomes *declared*, not accidental).
5. **Runtime agreement:** wraps 3.1 — the check cannot pass while a lane's `.rev` differs from its declared pin.

Also fold in the drift the incident exposed: a unit whose effective `ExecStart` differs from the store path of its declared package **fails**, which makes the 7 gateway drop-ins and the MiniMax ExecStart replacement either declared options or visible failures.

---

## 4. What must stay in Python during the transition, and for how long

**Stays for the whole transition (all 7 steps) and after, no rewrite deadline:**

1. **The streaming hot path and its measurement** — `proxy.py::handler` forwarding, SSE `usage` parsing (`_record_usage`), cost/points accounting. This is the only place that measures what a provider actually charged, and every regime, meter and share depends on it.
2. **Per-bearer admission** — `limiter.py` (fair queue, lease accounting, drain estimate, AIMD, retry-probe). It encodes 30+ incidents (07/07 phantom-401, 01/09 drain admission, 26/10 wall quoting) and is the thing that must *not* be perturbed while providers are being separated.
3. **The Anthropic-specific classifiers** — unified-window parsing, entitlement-refusal detection (`_is_oauth_entitlement_refusal` and its four signals), the reject-cap Retry-After clamp. Each is provider behaviour learned from a measured response shape; the entitlement gate in particular is not a documented protocol.
4. **The ingress decision function** — role inference and `select_lane` (`routing.py:459`), so lane policy stays one auditable function while the *table* becomes data.

**Moves out of Python first (this is where the coupling actually is), and it is data, not code:**

- `default_lanes()` (`routing.py:199-330`): URLs, roles, health/admission paths, model maps, `proxy_owns_key` → one YAML per lane, loaded by the router. `INGRESS_<LANE>_LANE_URL` already proves the switch is env-shaped; `routing.py:314-325` already defines "empty URL = retired".
- `THROTTLE_FLEET_HEALTH` (a single URL list on :8765, `modules/home/throttler-gateway.nix:430-438`) → each lane publishes its own health, the dashboard aggregates. Today the strip is the only cross-provider read on the request-independent path.

**Time bound, stated as a condition rather than a date:** the Python runtime stays until (a) every lane's configuration is data, (b) two lanes are served by an implementation that is *not* this wheel (the codex sidecar at :8769 already demonstrates the HTTP-only lane contract, so this is achievable, not speculative), and (c) 3.1–3.3 have run green for a full week across all lanes. The migration's success criterion is **process, port and build isolation** — a provider crash, wall or bad deploy touching exactly one lane — not a language change. Rewriting the hot path would trade a solved isolation problem for an unsolved measurement one.

---

## 5. Open items I could not resolve (stated, not guessed)

1. **`75465a15` is unverifiable offline** — absent from the local clone and from both local mirrors; I made no network call. Whether it is a real commit on GitHub `main` needs one `git fetch` by an owner.
2. **The MiniMax unit's definition is not in the current `~/NixOS` tree.** `grep -rn 'minimax-throttle-proxy' ~/NixOS --include=*.nix` and `git log -S` over `modules/` find nothing, yet `nix-store -qR /run/current-system` contains `jd83fzn…-minimax-throttle-proxy.service` and two home-manager-files generations reference it. So it is activated from a state this checkout no longer contains — a provenance gap that step 1 must close before that lane can be called "declared". (Same shape for `minimax-throttle-launch`.)
3. **Build→commit mapping is by module blob identity** (`proxy.py`, `minimax.py`, presence of `state_paths.py`), verified per file, not a full-tree hash: `zai = e71aa4b` rests on `proxy.py` + the missing #158 files.
4. **The 8767 listener's owner was not identified** (no PID in `ss` output for these ports); treat "retire or re-admit" as a decision, not an assumption.
5. **Every acceptance command in §2–§3 is designed, not executed** — the brief forbids network calls, so nothing here was run against the live gateway.
