# Test plan — a lane outage must be visible in the dashboard, for that lane only

Scope: the MiniMax lane (:8794) as the example, but every assertion is per-lane, so the same
cases apply to z.ai (:8766), mimo (:8773), opencode (:8770/:8774).

## 0. What "visible" has to mean (three falsifiable statements)

1. **Named.** The dead lane has its own row in the provider table, and that row says the lane is
   not reachable — not a blank strip, not a count.
2. **Correct.** The row distinguishes "nothing is listening" from "listening and walled". A wall
   is not a transport failure.
3. **Isolated.** Every other lane's row is unchanged by that outage, and the API lane's request
   path is untouched. A dashboard row changing is fine; a second provider's *behaviour* changing
   is not.

## 1. T0 — inventory: today the MiniMax outage is invisible **by construction** (fails now)

The fleet strip is the only per-lane display, and it is driven solely by
`THROTTLE_FLEET_HEALTH` (config.py:668, consumed at fleet.py:148 / routes.py:1221) because no
`fleet-ui.yaml` exists on this host (default path
`~/.local/state/anthropic-throttle-proxy/fleet-ui.yaml`, fleet_ui_config.py:29).

```sh
systemctl --user show throttler-gateway -p Environment --value \
  | tr ' ' '\n' | grep '^THROTTLE_FLEET_HEALTH='
```

Measured 09/12/2026 — four siblings, **no minimax**:

```text
THROTTLE_FLEET_HEALTH=mimo:http://127.0.0.1:8773/__throttle/health?telemetry=1,
opencode:http://127.0.0.1:8770/__throttle/health,
opencode-zen:http://127.0.0.1:8774/__throttle/health,
zai:http://127.0.0.1:8766/__throttle/health
```

**Expected: FAIL.** Nothing renders the MiniMax lane, so the 08/12 outage could not have appeared
in the dashboard at all. The plan starts with the enabler, not with a probe.

## 2. T1 — enabler: declare the lane in the strip (one option, one line)

`~/NixOS/modules/home/throttler-gateway.nix:430` (`fleetHealthUrls`, rendered into
`THROTTLE_FLEET_HEALTH`) gains:

```nix
"minimax:http://127.0.0.1:8794/__throttle/health"
```

Same shape the four live siblings already use. Nothing else in the module changes.

## 3. T2 — data layer: a refused sibling is `ok=False` + `"sibling unreachable"`, the others unaffected

Existing proof of the mechanism: `tests/test_fleet.py:91`
`test_refresh_returns_env_order_and_marks_down_sibling` (a down sibling comes back in env order
with `ok=False`), and `tests/test_fleet.py:128` (`http non-200 is not ok`). A transport failure
maps to status `0` (ui_http.py:36-37) and then to the literal string at fleet.py:140.

New case to add (mirrors :91, two siblings in one call so isolation is asserted at the same time):

```python
async def test_minimax_down_does_not_touch_the_zai_row(monkeypatch):
    monkeypatch.setattr(config, "FLEET_HEALTH_URLS",
        "minimax:http://127.0.0.1:8794/__throttle/health,zai:http://127.0.0.1:8766/__throttle/health")
    good = {"upstream": "https://api.z.ai", "served": 7, "upstream_egress_ok": True}
    async def fake(url):
        return (0, None) if "8794" in url else (200, good)
    monkeypatch.setattr(fleet, "_fetch_json", fake)
    rows = {r["name"]: r for r in await fleet.refresh(0.0)}
    assert rows["minimax"]["ok"] is False
    assert rows["minimax"]["status"] == 0
    assert rows["minimax"]["err"] == "sibling unreachable"      # fleet.py:140
    assert rows["zai"]["ok"] is True and rows["zai"]["served"] == 7
```

Run (targeted, no live unit, well under 100 s):

```sh
cd ~/Documents/Code/yolo-labz/anthropic-throttle-proxy
UV_PROJECT_ENVIRONMENT=$PI_SCRATCH_DIR/venv07 uv run --frozen pytest -q -p no:cacheprovider tests/test_fleet.py
```

## 4. T3 — render layer: the row says it in words, and only that row changes

`_sibling_provider_row` (routes.py:666) maps a failed probe to `level="idle"` on purpose
(routes.py:681-685: *"a dead lane is never pixel-identical to a rate-limited-but-serving
primary"*), and the status cell renders `transport down` plus the error text
(stats.html:489-491).

Assertions on the rendered HTML (Jinja render in a test, or the live `/ui` in T5):

- exactly one `transport down` in the whole provider table;
- it is inside the `minimax` row (`prov-where` shows `127.0.0.1:8794`);
- the `zai`/`mimo`/`opencode` rows are byte-identical to the pre-outage capture.

## 5. T4 — defect this plan exposes: a **walled** lane renders as *transport down*

A lane that answers `503` is alive — `proxy.py:9102` returns
`status=200 if upstream_egress_ok else 503` — but the strip collapses both cases:

- fleet.py:83 sets `"ok": status == 200`, so 503 → `ok=False`;
- routes.py:668 `ok = f.get("ok") is True` → row `ok=False`;
- stats.html:489-491 then prints **`transport down`** for a lane whose transport is fine.

Evidence that this is recognised elsewhere and lost here: the primary row keeps transport, DNS
and capacity as three separate facts (stats.html:481-488) and `_sibling_provider_row` carries a
`crit` level for exactly this (routes.py:669-689), yet the status *word* is chosen from `ok`
alone. So `minimax` walled (TPM 429 → 503) would be indistinguishable from `minimax` dead —
the two incidents in the README collapse into one display.

Minimal correction (one condition, not a redesign): treat status `0` as the only transport
failure — `reachable = f.get("status") != 0` (ui_http.py:37 is the only producer of `0`) — and
render 503 as `transport ok` with its own `err` text. Test both directions:

```python
assert row_down["status"] == 0                                   # renders "transport down"
assert row_walled["status"] == 503 and row_walled["err"]          # renders "transport ok" + wall text
```

Keep `tests/test_fleet.py:69` (`test_health_503_retains_diagnosis_without_claiming_healthy`)
green: it asserts the diagnosis survives, not the dashboard word.

## 6. T5 — live proof (operator-run; one lane, no gateway restart)

Timing context so the waits are justified: cross-fetch TTL 5 s (fleet.py:26), probe timeout 1.5 s
(fleet.py:27), partial re-render every 2 s (fleet.py:23), and a cached row is declared stale only
after `3 * TTL_S` = 15 s (routes.py:1223-1228). So an outage appears on the **first render after
5 s**; before that the last good sample is shown, and if the render loop itself stops the row
degrades to `sibling sample stale` at 15 s.

```sh
# 0. baseline
curl -fsS http://127.0.0.1:8765/ui > /tmp/ui-before.html

# 1. take down one lane only
systemctl --user stop minimax-throttle-proxy

# 2. wait past the TTL, then look
sleep 6
curl -fsS http://127.0.0.1:8765/ui > /tmp/ui-down.html
grep -c 'transport down' /tmp/ui-down.html            # expect 1
grep -o '127\.0\.0\.1:8794' /tmp/ui-down.html | head -1
grep -c 'sibling unreachable' /tmp/ui-down.html       # expect >= 1

# 3. every other provider row unchanged
diff <(grep -o 'prov-where[^<]*<[^<]*' /tmp/ui-before.html) \
     <(grep -o 'prov-where[^<]*<[^<]*' /tmp/ui-down.html)

# 4. restore
systemctl --user start minimax-throttle-proxy
sleep 6 && curl -fsS http://127.0.0.1:8765/ui | grep -c 'transport down'   # expect 0
```

Wedge variant (a lane that holds the port but never answers — the case `Restart=on-failure` cannot
see): freeze that one process (`systemctl --user kill -s STOP minimax-throttle-proxy`), then step 2
above; the probe times out at 1.5 s → status `0` → same row. Restore with `-s CONT`.

## 7. T6 — isolation proof: the outage is displayed, not propagated

While MiniMax is down, all of the following must hold:

| Check | Command | Expected |
|---|---|---|
| API lane still serves | `curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8765/__throttle/health` | `200` |
| One real turn completes | one Claude/pi request through :8765 | completes, no new 5xx |
| Gateway was not restarted | `systemctl --user show throttler-gateway -p NRestarts --value` | unchanged |
| No sibling restarted | `systemctl --user show zai-throttle-proxy mimo-throttle-proxy -p NRestarts --value` | unchanged |

Why this is structural, not luck: `fleet.py` is a UI-only surface — *"the hot path never imports
this module. Every fetch is failure-tolerant — a down sibling renders as `ok=False` and never
breaks the dashboard render"* (fleet.py:12-16). The strip cannot reach `/v1/messages`.

## 8. T7 — the two other pieces stay consistent with this test

- **Watchdog must not fight T5.** The watchdog treats any HTTP status as alive (watchdog.sh header),
  so a walled lane (503) is never restarted — proven by the 503/401/200 probe cases run in this
  slice. A `transport down` row therefore means either a stopped unit (`inactive + Result=success`
  → watchdog deliberately skips) or a wedge (watchdog restarts it, row clears within 5 s plus one
  30 s timer period).
- **Socket activation changes the T5 signal.** With `minimax-throttle-proxy.socket` active, step 1
  of T5 produces a *connect-then-hang*, not a refusal, and `fleet.py` still shows `transport down`
  only after the 1.5 s probe timeout — same row, slower. The client fallback of
  `client-fallback.md` stops firing in that state (nothing refuses); see that document §4.

## 9. Pass criteria (all must hold)

| # | Assertion | Owner |
|---|---|---|
| T1 | `THROTTLE_FLEET_HEALTH` on :8765 contains `minimax:http://127.0.0.1:8794/__throttle/health` | NixOS |
| T2 | refused sibling → `ok=False`, `status=0`, `err="sibling unreachable"`; sibling beside it unaffected | repo test |
| T3 | exactly one `transport down`, inside the minimax row; other rows byte-identical | repo test |
| T4 | 503 renders as `transport ok` (not `transport down`), diagnosis preserved | repo test |
| T5 | live stop → row visible ≤ 6 s; restore → cleared ≤ 6 s | operator |
| T6 | :8765 health `200`, `NRestarts` unchanged for every other lane | operator |
