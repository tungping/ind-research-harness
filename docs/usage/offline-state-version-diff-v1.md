# Canonical State version comparison (offline v1)

`irh --workspace EXISTING_PATH state diff --from-version A --to-version B --json`
also accepts the global `--json` flag. Without JSON it prints a deterministic
summary header and one tab-separated line per changed canonical object.

Both version endpoints must be integers satisfying `0 <= A <= B <= current_state_version`
in an existing rollback-journal workspace. Version `0` represents the initial
empty Canonical State before any commit. Equal versions (`A == B`, including
`0 -> 0`) report `change_status: "NO_CHANGE"` after validating workspace and
commit lineage integrity. Negative versions, reversed order (`A > B`),
nonexistent/future versions, broken commit/revision/link lineage, missing
workspace, or WAL/sidecar files are rejected with exit 20 (`REJECTED`). Missing
CLI flags use normal CLI exit 2.

Comparison reconstructs both `from_version` and `to_version` inside one
read-only SQLite connection (`?mode=ro`) and one `BEGIN ... ROLLBACK`
transaction. Revisions and links at each version `V` are filtered strictly by
commits with `state_version <= V`; commits after `V` never leak into `V`'s
effective revisions, link targets, or epistemic breakdown. Uncommitted saved
materials, observations, and unapplied proposals are not Canonical State
changes.

Changed objects are deterministically classified across `added`, `updated`,
`validity_changed`, `retracted`, and `superseded`, preserving object IDs,
revision numbers, field/payload diffs, link additions/removals/target-state
changes, and commit/run/proposal pointers across `(A, B]`. Epistemic breakdowns
at both endpoints keep accepted active objects (`claim`/`evidence`),
unconfirmed hypotheses or unknown-confidence objects (`thesis`/`unknown`), and
invalidated or `needs_review` objects separate.

Note that Item4's public `state propose` / `state commit` workflow (v1) maps
initial `revision 1` creations; subsequent retractions, cascades, supersedes,
and higher-revision updates arise from `state retract` or direct
`StateAuthority` commits. This command is read-only offline inspection and does
not constitute new domain judgment, empirical calibration, or release
acceptance.
