# P4 filesystem follow-up

Parent claim: vdo-p4-publisher-recovery-20261213-a1.
Primary publisher owner: infra:w18:p2. Receiver: infra:w13:p1.
Base: 0ea37104a36cd46f6ef8c143513a3e332a79f7bb (PR169, merged normally).

The merged package was retained and activated successfully, with persisted/effective ExecStart
matching the package and unchanged Rill-hold, timer and base-unit hashes. Its first real publication
failed with OSError errno18 at the source rename. The accepted pointer did not change:
SHA256 4a52053c566017d9f772373b6bd14fbb7713854d656bcebfd0d87e9639c362d9.

Live filesystem evidence: state, marts and mirror use device66305. warehouse-modeler is an
existing symlink to /mnt/ssd/work/token-usage-lake/warehouse-modeler on device66307.
The publisher staged the copied DuckDB below state, then attempted a cross-device rename.

The fix stages the DuckDB on the warehouse filesystem, the marts on their destination filesystem,
and the downloaded mirror on its destination filesystem. The final operations remain atomic
renames; no direct copy into an accepted generation or pointer-order change is introduced.
The source path, existing symlink/mount, producer contract, timer, Rill hold and provider behavior
remain under their current controls.

The regression test uses two actual Linux filesystems and independently places warehouse, marts
and mirror across the boundary. It verifies a complete publication for each layout. This reproduces
the real failure rather than mocking rename or changing the storage layout.

Diagnostic job: d16e7a28937b. Filesystem evidence and fresh-clone job: d4cbd5e14050.
Runtime activation receipt remains in the parent claim's persistent recovery directory.
A final generation is not claimed until the follow-up passes exact-head CI, normal source merge,
retained activation and all-nine publication verification.
