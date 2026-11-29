# Saved-material revision comparison (offline v1)

`irh --workspace EXISTING_PATH material diff OLD_SNAPSHOT_ID NEW_SNAPSHOT_ID --json`
also accepts the global `--json` flag. Without JSON it prints endpoint context,
component statuses, metadata changes and a deterministic unified text difference.

The explicit arguments determine direction, not inferred chronology. Both IDs
must exist in one workspace and belong to the same source. Unknown IDs, missing
workspace, unsupported schema/journal/sidecars or cross-source pairs reject with
exit 20. Missing CLI arguments use normal CLI exit 2.

Raw and normalized artifacts are independently verified against CAS paths,
sizes and SHA256 before reporting CHANGED/NO_CHANGE. Body comparison uses exact
verified UTF-8 saved text, including Unicode, case, whitespace and final newline.
JSON retains complete changed lines and their line endings; text output marks
missing final LF. No truncation, casefold, Unicode normalization or reparsing.

Only comparable saved bodies produce COMPLETE_SAVED_TEXT_COMPARISON. Listing,
missing/unsupported or damaged body/lineage produces PARTIAL and body UNAVAILABLE,
including same-ID comparisons. Legacy text retains unknown-role limitations.
Metadata changes are separate: a raw change and unchanged body does not prove
that only packaging changed. Endpoint dates, precision, IDs, hashes and
observations remain visible. No industrial Fact/Claim/Proposal is generated.

Reading uses one mode=ro connection and one rollback read transaction. It does
not initialize, recover, fetch, notify or write workspace files. Database read
consistency does not promise an atomic filesystem snapshot during external writes.
This feature is offline saved-text inspection, not website/full-text, business,
deployment or version acceptance. Independent acceptance remains pending.
