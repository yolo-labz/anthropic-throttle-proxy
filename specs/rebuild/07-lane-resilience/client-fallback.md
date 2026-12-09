# Client fallback — when a localhost lane port refuses the connection

For `minimax-m4.ts` (`~/.pi/agent/extensions/minimax-m4.ts`), the extension that owns
`minimax` / `MiniMax-M4` and pins `baseUrl: "http://127.0.0.1:8794"` (minimax-m4.ts:186).

## 1. The incident, in the client's own terms

After the 08/12 reboot the lane proxy came back but panes still failed with
`connect ECONNREFUSED 127.0.0.1:8794`. Where that surfaces today:

- `const transport = options?.fetch ?? globalThis.fetch` (minimax-m4.ts:133) is the only
  path to the network; the URL it is called with is the registered `baseUrl` above.
- A refused socket makes `transport()` **throw**; there is no response to inspect.
- The throw lands in the wrapper's `catch (error)` (minimax-m4.ts:173) and becomes a local
  assistant error via `failLocal(...)` (minimax-m4.ts:175).

So an outage of a *local socket* is reported to the operator as an *assistant error*, per
pane, per turn. Nothing in that message says "the lane's unit is down", and it repeats
identically until a human happens to notice.

## 2. Why a hard ECONNREFUSED loop must never reach the operator

1. **It is not model or lane information.** The fleet's existing lane advisor refuses to
   auto-switch for walls on purpose (lane-failover.ts:22-23: *"DELIBERATELY NOT
   AUTO-SWITCHING … a model choice is an operator decision"*). A refused loopback port is
   the same class of non-information — repeated once per pane per turn instead of once.
2. **It points at the wrong subsystem.** Every occurrence reads like a provider failure
   while the provider is fine and the process holding the port is not running.
3. **It hides recovery.** If the pane keeps an error when the socket is already back, the
   operator cannot tell the outage from the aftermath.
4. **It multiplies.** N panes, M retries per turn, each surfacing the same transport line.
5. **It is actionable in exactly one way:** retry the same request to the provider's own
   base URL, once. If that also fails, the error is real and should surface.

## 3. The distinction that makes the fallback legitimate

Auto-switching *lanes or models* moves session content to a vendor the operator did not
choose. This fallback does not: same provider (MiniMax), same credential (`options.apiKey`,
already resolved by pi — minimax-m4.ts:121), same model id, same request body. Only the
socket in front of the provider changes — from the local lane proxy to the API endpoint the
lane itself forwards to (`THROTTLE_UPSTREAM=https://api.minimax.io/anthropic`, measured in
the live lane's environment). Nothing crosses a privacy or billing boundary.

Two honest limits, both deliberate:

- The lane's queue, pacing and single-flight are bypassed for that one turn. Acceptable
  because the lane is provably not accepting connections, and it is bounded to one turn.
- The lane's `admission.json` (plan/weekly cooldown) is not consulted on the direct path.
  The extension's own 2056 hold still is — the classification lives in this same wrapper,
  not in the URL — so a walled credential still arms the hold and still blocks.

## 4. Exact detection

Trigger **only** on a TCP refusal of the pinned loopback origin. Not on timeouts, not on
`AbortError`, not on 429/5xx, not on DNS failures (a loopback URL cannot fail DNS), and
never when a hold is already armed.

`undici` reports a refused connection as `TypeError: fetch failed` with the real cause
under `.cause`; happy-eyeballs puts per-address failures in `.cause.errors[]`. So walk the
chain (cycle-safe) and look for the one code that means "nothing is listening":

```ts
const LANE_ORIGIN = "http://127.0.0.1:8794";
const PROVIDER_ORIGIN = "https://api.minimax.io/anthropic";

/** The ECONNREFUSED buried under undici's TypeError, or undefined. */
function refused(error: unknown): boolean {
  const seen = new Set<unknown>();
  const walk = (node: any): boolean => {
    if (!node || typeof node !== "object" || seen.has(node)) return false;
    seen.add(node);
    if (node.code === "ECONNREFUSED") return true;
    if (Array.isArray(node.errors) && node.errors.some(walk)) return true;
    return walk(node.cause);
  };
  return walk(error);
}

/** Rewrite the lane origin to the provider origin, keeping path and query. */
function providerUrl(input: RequestInfo | URL): string | undefined {
  const raw = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  if (!raw.startsWith(`${LANE_ORIGIN}/`)) return undefined;
  // A Request body may already be consumed/streaming; only strings are replayed.
  if (typeof input !== "string" && !(input instanceof URL)) return undefined;
  return `${PROVIDER_ORIGIN}${raw.slice(LANE_ORIGIN.length)}`;
}
```

## 5. The single failover — minimal diff against `guardedFetch`

Declare the flag **inside** `makeMiniMaxPlanHoldStream`'s per-turn closure (next to
`terminalHold`, minimax-m4.ts:128-129) so it is one attempt per turn, not per process. Insert
the `try/catch` around the existing `const response = await transport(input, init);`
(minimax-m4.ts:144):

```ts
    let fellBack = false;               // one direct attempt per turn
    const guardedFetch: typeof fetch = async (input, init) => {
      options?.signal?.throwIfAborted();
      // ...existing hold / guard short-circuits unchanged...

      let response: Response;
      try {
        response = await transport(input, init);
      } catch (error) {
        options?.signal?.throwIfAborted();          // an abort is not an outage
        const target = refused(error) ? providerUrl(input) : undefined;
        if (!target || fellBack) throw error;       // never loop, never guess
        fellBack = true;
        mkdirSync(dirname(FALLBACK_LOG), { recursive: true, mode: 0o700 });
        appendFileSync(FALLBACK_LOG,
          `${new Date().toISOString()} lane-refused ${LANE_ORIGIN} -> ${PROVIDER_ORIGIN}\n`);
        console.warn(`[minimax] lane ${LANE_ORIGIN} refused; this turn goes direct to ${PROVIDER_ORIGIN}`);
        response = await transport(target, init);   // same key, same body, one try
      }

      if (response.status !== 429) return response;
      // ...the existing 2056 hold classification continues unchanged...
    };
```

with, at the top of the file:

```ts
import { appendFileSync } from "node:fs";                 // add to the existing import at minimax-m4.ts:7
import { dirname, join } from "node:path";                  // minimax-m4.ts:9 already imports join
const FALLBACK_LOG = join(homedir(), ".local/state/pi/minimax-lane-fallback.log");
```

Why this shape:

- The fallback sits **after** the hold checks, so a held credential never falls back — the
  hold decision (minimax-m4.ts:131) already returned.
- The response still flows through `if (response.status !== 429)` and the 2056 classifier, so
  a walled direct call still arms the hold. There is no second code path to keep in sync.
- If the direct call fails, its error propagates: the operator sees a real provider error,
  once, not two stacked ones.
- One `console.warn` + one log line per turn make the bypass auditable without claiming a
  provider header that does not exist.

## 6. What must NOT fall back

| Condition | Why |
|---|---|
| HTTP 429 / 5xx / 401 / 403 | The lane answered. That is advice about capacity or credentials, not a dead socket. |
| `AbortError` / `options.signal.aborted` | Operator cancelled the turn; a retry would defeat the cancellation. |
| request timeout (`TimeoutError`) | Ambiguous: the lane may be queueing a legitimate slow turn. Retrying it doubles the charge. |
| hold armed / guard failure | The credential is knowingly walled; direct access is the same wall. |
| second refusal in the same turn | One attempt only — a loop is what this document exists to prevent. |

## 7. Acceptance for the change

1. `systemctl --user stop minimax-throttle-proxy`; one MiniMax-M4 turn completes (direct
   path), exactly one `lane-refused` line appears in `minimax-lane-fallback.log`, and the
   pane shows **no** `ECONNREFUSED`.
2. With the lane stopped, a **walled** credential (2056) still produces `HOLD_MESSAGE`
   unchanged — the direct path is not a bypass of the hold.
3. Abort mid-turn with the lane down: `stopReason: "aborted"`, no fallback log line.
4. `systemctl --user start minimax-throttle-proxy`; the next turn goes through the lane and
   no new fallback line is written (the flag is per turn, not sticky).
