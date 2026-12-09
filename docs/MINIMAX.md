# MiniMax M4 shared plan admission

This is an opt-in profile for the existing gateway. It does not create a service,
call a model, own credentials, switch accounts, estimate token capacity, or enable
paid overage. Use the existing dedicated MiniMax listener with account routing and
API-key routing off. Other provider profiles retain their existing behavior.

## Configuration

| Variable | Meaning |
| --- | --- |
| `THROTTLE_MINIMAX_PLAN=1` | Enable this dedicated M4 Token Plan profile. |
| `THROTTLE_MINIMAX_ADMISSION_FILE` | Private JSON observation produced by the existing non-inference plan meter. |
| `THROTTLE_MINIMAX_STATE_FILE` | Gateway-owned, atomically persisted terminal/cooldown state. Keep separate from generic Retry-After state. |

If no state path is set, the profile uses
`$XDG_STATE_HOME/throttler-gateway/minimax-plan-state.json`, or the usual user
state directory when XDG_STATE_HOME is absent. The admission file is optional:
without a verified observation, a terminal error with unknown reset stays closed.

The existing fair queue, concurrency ceiling, dispatch gap and retry budget
remain in force. There is no invented MiniMax TPM/RPM ceiling. Headerless 1039 or
2062 uses the existing CONCURRENCY_COOLDOWN_S as a local pacing decision, bounded
to one through sixty seconds. A valid Retry-After delta or HTTP date takes
precedence, including zero. The cooldown is shared by the resolved credential.

## Credential scope

Anthropic SDK clients commonly send `x-api-key`; other clients use
`Authorization: Bearer KEY`. Both resolve to the same MiniMax limiter identity:

```python
fingerprint = hashlib.sha256(b"minimax\0" + resolved_raw_key.encode("utf-8")).hexdigest()
bearer_id = "minimax:" + fingerprint
```

Use the full lowercase 64-character fingerprint in meter records. Never use the
hash of an auth file, a pane/client ID, a provider label, or a guessed account ID.
The producer must bind the observation to the exact resolved credential used for
that non-inference request. Raw credentials are neither persisted nor logged.
Conflicting, duplicate or malformed credential headers are rejected before any
upstream request. Two different credentials remain isolated; this does not assert
that they belong to different provider accounts. This profile does not rotate
credentials to bypass limits.

The legacy Anthropic `api-key` grouping and OAuth hashes are unchanged when this
profile is disabled.

## Observation contract

The producer writes a private file atomically. Timestamps are Unix seconds, not
MiniMax's raw millisecond fields. Each record describes the M4 weekly window:

```json
{
  "version": 1,
  "provider": "minimax",
  "entries": {
    "<full credential fingerprint>": {
      "observed_at": 1796694021.029108,
      "source": "minimax-token-plan-remains",
      "base_status_code": 0,
      "weekly_state": "exhausted",
      "weekly_remaining_percent": 0,
      "weekly_start_at": 1796683471.601,
      "weekly_reset_at": 1797288271.601,
      "raw_weekly_status": 2
    }
  }
}
```

The sample times are incident evidence, not a reusable default. The raw status is
optional provenance; the gateway consumes the normalized state. The producer
must use evidence-backed status mappings and preserve prior closure on HTTP,
authentication, schema, or unknown-status failures. An HTTP200 alone is not
admission. Five-hour headroom cannot reopen the M4 weekly gate.

Validation requires a successful base status, finite values, a weekly remaining
percentage from zero to one hundred, start <= observed < reset, and at most five
seconds of future clock skew. Exhausted must have zero remaining; allowed must
have strictly positive remaining.

A positive observation can rearm a terminal gate only if it is newer than that
gate and no older than five minutes. This freshness rule applies to reopening,
not every ordinary request. Missing, malformed, stale, foreign-credential or
five-hour observations cannot clear a closed gate. An exhausted observation
remains authoritative through its actual weekly reset.

## Error and restart behavior

| Evidence | Action |
| --- | --- |
| 1039 or 2062 in a MiniMax error envelope | Shared bounded cooldown, existing finite retry budget, then one real-message revalidation lease. |
| 2056 or 2067 | Terminal allowance closure, no gateway retry and no AIMD shrink. Relay the code and mark `x-should-retry: false`. |
| Matching weekly reset | Remain closed only until the earlier of that timestamp and the 60-second bounded revalidation; then allow one existing real message to test reopening. |
| Newer fresh positive weekly observation | Rearm one existing real message; do not release all queued clients. |
| Unknown reset | Revalidate with one existing real message every 60 seconds. A credit top-up invalidates the wall without any observation. |
| Corrupt/unreadable persisted state | Refuse locally and report the state error. |

The terminal state is independent of Anthropic's 900-second restoration cap and
rejected-week clamp. State uses atomic replacement, mode600 temporary files,
file fsync and directory fsync. Persistence runs off the event loop. Health only
reads memory. Existing fair queue and half-open leases own scheduling; no second
scheduler is introduced.

A quota wall is never a multi-day lock. Every terminal entry carries a
`reprobe_at` of `blocked_at + 60 s`; a stored `reset_at` can only make the
revalidation earlier, never later. The probe runs only when a client request
arrives (no background provider traffic), is single-flight across the fleet, and
a confirmed 2xx clears the entry. Credits added to a plan therefore recover the
lane within one probe instead of waiting for a stale weekly reset. Entries
persisted before this contract fall back to `blocked_at + 60 s`.

The last transport check runs after pacing for ordinary requests, direct
fallbacks, retries and held SSE. A terminal response received while another
client waits therefore prevents that client's later dispatch. Priority does not
bypass the gate. Requests already sent cannot be unsent.

HTTP200 does not establish recovery by itself. Recognized JSON/SSE error
envelopes retain terminal semantics. Only the current persisted revalidation generation and its owned native probe
lease may clear the latch. An earlier inflight response cannot erase a later
quota latch, including when a delayed meter observation predates that request. Held SSE delivers a terminal error on its existing stream;
it never starts a second HTTP response or fabricates a completed generation.

## Readback

`/__throttle/health` adds `minimax_plan`, including terminal closure, per-credential
evidence, observation errors and persistence errors. Existing
`admission_closed` remains the separate quiesce control; it is not renamed or
repurposed as provider quota. Health performs no provider request or file read.

Tests use only local fake upstreams. They cover mixed SDK auth forms, shared
cooldown and one half-open lease, independent credentials, finite retries,
persistent terminal closure, authoritative reset, invalid/old/foreign evidence,
queued/paced/priority/held clients, and code-bearing HTTP200 responses.
A real successful M4 canary remains dependent on actual provider capacity;
locally refused requests while the weekly gate is closed must send zero
upstream requests.

## Primary references

- https://platform.minimax.io/docs/api-reference/errorcode
- https://platform.minimax.io/docs/m-plan/usage-rules
- https://platform.minimax.io/docs/m-plan/faq
- https://platform.minimax.io/docs/guides/rate-limits

The generic API limit table is not an account-specific subscription allowance.
The implementation deliberately does not copy that table into a hard token
bucket.
