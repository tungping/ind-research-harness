# Offline saved-material browser v1

Use an existing rollback-journal workspace. These commands do not initialize,
migrate, fetch, parse source HTML/XML again, or write the workspace:

```text
irh --workspace PATH material list --source SOURCE_ID --limit 50 --offset 0 --json
irh --workspace PATH material show SNAPSHOT_ID --json
irh --workspace PATH --json material search '中文 %_.*' --limit 10
```

Global and command-level `--json` are supported. Without JSON, commands display
saved identifiers, titles, body status, scope limitations and issues; show prints
the verified saved body, or explicitly reports that none is available.

One row means one SourceSnapshot, with sorted associated observations. Valid
timezone-aware acquired times sort newest first in UTC, tied IDs ascending;
unknown/invalid times sort last. Pagination follows sorting and full scoped
search. Each call reads a single DB transaction; pages across separate calls do
not promise a common snapshot while another process is writing.

Search is a literal `str.casefold()` substring over saved titles and verified
saved text. It does not normalize Unicode, tokenize, interpret SQL/regex
characters, perform semantic search, or search unsaved official content. The
snippet is the first 240 saved characters of the matching body or title.

`COMPLETE_SAVED_CONTENT_SCOPE` means all selected candidates were inspected,
not that every source has a saved full article. Declared listings and empty
articles retain their no-body limitations. Legacy text/plain artifacts retain
unknown role/title and do not become official full text. Other legacy formats
are explicitly unsupported/metadata-only.

Missing/corrupt/oversize artifacts or inconsistent bindings return `PARTIAL`
with `complete=false`, including issues from candidates outside the returned
page or from an otherwise empty search. Damaged material never falls back to
the provenance body; show returns no verified body for it. These limited results
exit 0 so callers can inspect their issues; they must inspect status/complete.
Invalid arguments, workspace/config/schema/IDs or blocked WAL/sidecars exit 20
(Typer parameter-range errors exit 2). No operation attempts journal recovery.

All material remains acquisition evidence, not facts, QA decisions, Canonical
State changes, semantic acceptance, or SAMPLE_READY. Real deployment and
official-full-text retrieval are unverified. This document describes the
candidate interface; independent acceptance is recorded separately.
