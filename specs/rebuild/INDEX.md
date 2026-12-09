# Rebuild: per-provider isolation

**Opened 08/12/2026 · base `c966774` (#159)**

Three failures compounded on 07-08/12 and each reached lanes it had nothing to
do with: Anthropic credit and quota walls, a MiniMax tokens-per-minute wall
(`429 rate_limit_error "rate limit exceeded(TPM) (1039)"`, no `Retry-After`),
a Nix pin regression that reverted the desktop gateway to an August build (the
Observatory's live modules answered 404 while the page still answered 200), and
a reboot that left the MiniMax lane refusing connections until it came back.

Directive: rebuild so each provider is a fully separated structure. A provider
crash, rate wall or bad deploy must not touch another provider.

## Contents

| File | What it establishes |
|---|---|
| `01-provider-contracts.md` | Per-provider contract: auth, paths, rate-limit signals, error taxonomy, quota model, pricing, and the state that leaks between providers today. |
| `02-coupling-proof.md` | Every place one provider's outcome mutates state another provider reads, with the mutator, the shared object and the reader. |
| `harness/test_coupling_evidence.py` | Runnable evidence for that coupling against today's gateway. |
| `03-migration-plan.md` | Strangler order, per-step acceptance and one-command rollback, plus the deploy-safety checks the incident proved necessary. |
| `elixir_scaffold/` | A minimal BEAM skeleton with one supervision subtree per provider and a test that a 429 lane does not delay a healthy lane. |
| `05-acceptance.md` | The blast-radius suite the rebuild must pass (revision 2: the oracle was redesigned after revision 1 was measured to be fakeable; revision 1 is kept in `_superseded/`). |
| `harness/test_blast_radius.py` | That suite, runnable against the current gateway (expected to fail) and against the rebuild. **Lands with the review fixes**: it currently declares the port the rebuilt gateway must implement, and the adversarial review is still deciding what that port must expose. |

| `06-thrviz-open-rows.md` | The 28 open THRVIZ rows mapped to production reality, each with its blocker and a verdict. |
| `07-lane-resilience/` | Watchdog script and units, the client-side fallback for a refused localhost lane, socket-activation analysis and a lane-outage visibility test plan. |
| `08-review.md` | Adversarial review of 01-03: 17 defects, including two false build-identity claims and one live failed unit the sweep missed. **01-03 in this directory are the corrected versions.** |
| `12-dead-lane-plan.md` | Every pane on a dead lane, the recommended lane with its reason, the exact command to move it, and a MiniMax saturation estimate. |
| `09-review-scaffold.md` | Adversarial review of the scaffold and the blast-radius suite, with measured runs (11 scaffold tests pass; the suite gives 4 failed / 2 passed against today). |

## Verification

On the branch head: `uv run ruff check src tests` and `uv run ruff format
--check src tests` are clean, and the full suite passes (**5140 passed, 60
subtests**). The first CI run on this head failed after 35 s, before pytest
collected anything; a local full run on the same tree is green.

## Status

Slices 01-12 are in this directory. 01-03 are the versions corrected against
`08-review.md`; 05 is revision 2, redesigned after `09-review-scaffold.md`
measured revision 1 to be fakeable by a lying adapter (revision 1 is preserved
in `_superseded/`). The blast-radius harness itself lands with the rebuild: it
declares the port the rebuilt gateway must implement, and a file that ships
unimplemented methods is not reviewable work.

Still open from the reviews: reconcile whether the target is process isolation or
a language change, and whether the suite's residual trust boundary (an adapter
written against these fixtures could still lie) is acceptable.

Nothing in this directory changes runtime behaviour. The gateway is untouched.
