# P4 existing publisher recovery

Claim: `vdo-p4-publisher-recovery-20261213-a1`. Primary publisher custody remains
`infra:w18:p2`; DE receiver remains `infra:w13:p1`. This helper owns only the existing
publisher executable/runtime repair. The source base is
`f198711be5c758add5939c093c14f4cbb56d0827`.

## Symptom and cause boundary

The persisted and effective `token-marts-publish.service` both reference the missing
`/nix/store/gljmk086iaaawkca678cq39ayivnp50z-publisher-1ed1e65509d6` artifact.
The unit fails with 203/EXEC. The retained publisher-build directory contains DuckDB dependency
files only; source, executable, wrapper, manifest and retaining GC root are unavailable.
The deletion mechanism is not established. A new reviewed artifact is required.

Hypothesis: repairing the existing executable and retaining its complete runtime restores the
publisher path while its proof checks continue to reject an unstable or unaccepted source.
This does not repair absent attempt-to-usage links or make old source-event timestamps fresh.

## Evidence and immutable constraints

Desktop accepted generation before repair: `lake-640448c7`, producer run
`640448c7-5937-4356-9fd5-c8cb3e03deae`.
Pointer SHA-256: `4a52053c566017d9f772373b6bd14fbb7713854d656bcebfd0d87e9639c362d9`.
Manifest SHA-256: `9c21058c9c9e088857849e8e669f135eb5f67c422cc0f45480603f6466d0f34a`.
All nine accepted members were verified by size, SHA-256, count and schema in audit job
`87e47b8f8307`. Candidate manifests with failed quality were not used.

Preactivation hold hash: `b47c4cad07454f41fb672b880e74ff7da82f8d2a17d51c35e5009d6e835f2600`.
Existing timer hash: `33d00df9b8ec1ee3f9a9fda87efa84b8a2fe8a452811b182bb450330fcebb488`.
The Throttler provider path, quotas, routing, collectors, timer and Rill activation are excluded.
Only the existing publisher's 60-immutable-publisher drop-in may be repinned.

## Candidate and tests

The replacement uses the existing snapshot reader's no-WAL/stat/receipt barrier, exact producer
counts and watermark, existing nine-mart exporter and existing verified S3 client. New tests
falsify publication on changing receipt/database, WAL, rejected quality, wrong counts/watermark,
backward or reused run identity, generation collision, corrupted member, failed remote verify,
failed mirror and concurrent publisher. Transport tests reject SSH options and cleanup paths
outside the owned temporary checkpoint directory. Missing and overlapping token categories
remain outside this publisher's job.

15 original failure-path tests passed in job `c822560886fa`; four transport and timeout boundary tests were
then added. Full required source lint, format and pytest passed in `ba04ede99e9c`: 5,168 tests
and 69 subtests. A subsequent narrow cleanup removes duplicate test setup and makes required
provenance fields explicit; the 19 publisher tests are rerun on that candidate. Nix build `e145631a4258` passed with locked DuckDB 2.0.1.
Built output: `/nix/store/k05lsnnx7xy4mbrb70c4b33gclyzrzm8-token-marts-publisher-1`.
Live read-only dry-run `55bcd168334f` exercised that binary and exited 75 because the producer
checkpoint was changing; it left the accepted pointer unchanged. This is not a publication.

## Review and deployment

Review the exact candidate commit and challenge: checkpoint consistency and immutable run binding;
nine-member verification; remote and local pointer order; retry and idempotence; held Rill input;
pinned wheel hash and interpreter closure; persisted versus effective service target; and the
runtime/output evidence required to claim completion. The independent review is advisory under
the current source runbook. Required source CI and normal `fleet-merge` remain gates.

Deploy only the verified merged revision. Build with a durable Nix out-link outside the clone,
verify its GC root and generated drop-in, atomically replace only the existing 60 drop-in, reload,
check cat/show agree, and start the existing service once. Record actual producer run and
all-nine publication verification, or the exact deferred checkpoint gate. Keep the held input and
timer hashes unchanged. No gateway restart or provider configuration change is part of this work.

Receiver coordination was sent once through normal Herdr in job `13a0e4f86717`; delivery is not an
ACK. Receiver w13:p1 was working at the latest status inspection. The request asks for the existing
accepted immutable checkpoint or its supported consistency proof; no new collector was requested.

## Independent review follow-up

PROD0's Claude-family review allowed source 84d82ab9314a92786277d54938bd54909e898283
with two should-fix findings. Review SHA-256:
51d8601a9456e3326ff336ec5ef8143a7b0c1af48c6ed7fe62eef3971c9c1663.

Both findings are addressed before activation. The packaged process pins TMPDIR and passes the
selected parent as an explicit argument to the remote helper, which no longer chooses its own
environment-derived parent. The real helper CLI falsifier changes the remote temporary environment
and verifies that the copy still uses the supplied parent. A newer completed run with a regressing
observed-through watermark is refused; its real-DuckDB falsifier preserves the accepted pointer.

These are the only review-driven behavior changes. Existing remote-before-local pointer ordering
remains explicit: remote latest follows deep-verified objects; the local accepted pointer follows
the verified local mirror. Cleanup failure can still replace a transfer error message, and an
unchanged-run check still requires a full verified copy; neither changes acceptance.

The earlier Nix outputs and dry-run receipts above belong to prior candidate phases. The final
candidate must rebuild and pass its exact-head source CI before normal merge and activation.
The release receipt records the actual final package and publication, including after hashes,
persisted/effective ExecStart and the durable GC root.
