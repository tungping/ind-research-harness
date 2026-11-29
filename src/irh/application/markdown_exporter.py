"""Read-only Markdown Research Briefing Exporter ('irh export' / '/export')."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from irh.application.html_visualizer import build_workspace_visualization_bundle


def render_workspace_markdown_briefing(bundle: dict[str, Any]) -> str:
    """Render a clean, structured Markdown research briefing from a workspace visualization bundle."""
    ws = bundle["workspace"]
    gov = bundle["governance_notice"]
    sm = bundle["summary"]
    ver = ws["current_state_version"]
    snap = bundle["version_snapshots"].get(str(ver), {})
    objects: dict[str, dict[str, Any]] = snap.get("objects") or {}
    links: list[dict[str, Any]] = snap.get("links") or []
    materials = bundle.get("materials") or {}
    snapshots = materials.get("snapshots") or []
    qa_gov = bundle.get("qa_and_governance") or {}
    forecasts = qa_gov.get("forecasts") or []
    failure_records = qa_gov.get("failure_records") or []

    lines: list[str] = [
        f"# IRH Epistemic Research Briefing — `{ws['topic_id']}` (State `v{ver}`)",
        "",
        f"> **Epistemic Boundary Notice**: {gov['non_trading_disclaimer']}",
        f"> **Scope**: `{gov['scope_statement']}`",
        "",
        "## 1. Executive Summary (工作区概览)",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| **Workspace ID** | `{ws['workspace_id']}` |",
        f"| **Topic ID** | `{ws['topic_id']}` |",
        f"| **Workspace Mode / Policy** | `{ws['mode']}` / `{ws['active_policy_id']}` |",
        f"| **Canonical State Version** | **`v{ver}`** (`{sm['total_commits']}` commits) |",
        f"| **Active / Total Objects** | `{sm['active_objects']}` active / `{sm['total_objects']}` total |",
        f"| **Invalidated / Retracted Objects** | `{sm['invalidated_or_review_objects']}` |",
        f"| **Saved Source Snapshots** | `{sm['snapshot_count']}` (`{sm['source_count']}` sources) |",
        f"| **Scoreable Forecasts (v0.4 WP1/WP2)** | `{len(forecasts)}` total (`{gov['resolved_scoreable_forecast_count']}` resolved, `SAMPLE_READY={str(gov['sample_ready']).lower()}`) |",
        "",
    ]

    theses = [o for o in objects.values() if str(o.get("kind", "")).lower() == "thesis"]
    claims = [o for o in objects.values() if str(o.get("kind", "")).lower() == "claim"]
    evidences = [o for o in objects.values() if str(o.get("kind", "")).lower() == "evidence"]

    lines.extend(["## 2. Theses & Epistemic Conviction (核心观点与反证状态)", ""])
    if not theses:
        lines.append("*No theses recorded in current state.*")
        lines.append("")
    else:
        for ths in theses:
            val_badge = str(ths.get("validity", "")).upper()
            lines.append(
                f"### `{ths['object_id']}` (r{ths['revision']}) — **[{val_badge}]** (Confidence: `{ths['confidence']}`)"
            )
            lines.append(f"- **Statement**: {ths['summary']}")
            if ths.get("retraction_reason"):
                lines.append(
                    f"- **⚠️ Retraction / Falsification Reason**: **{ths['retraction_reason']}**"
                )
            payload = ths.get("payload") or {}
            falsifiers = payload.get("falsifiers") or []
            if falsifiers:
                lines.append(
                    f"- **Preregistered Falsifiers**: {', '.join(str(f) for f in falsifiers)}"
                )
            lines.append("")

    lines.extend(["## 3. Verified Claims & Provenance Links (具体判断与支持/反驳关系)", ""])
    if not claims:
        lines.append("*No claims recorded in current state.*")
        lines.append("")
    else:
        lines.append("| Claim ID | Rev | Validity | Confidence | Statement |")
        lines.append("| :--- | :---: | :---: | :---: | :--- |")
        for clm in claims:
            stmt = str(clm["summary"]).replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| `{clm['object_id']}` | r{clm['revision']} | `{clm['validity']}` | `{clm['confidence']}` | {stmt} |"
            )
        lines.append("")

    if links:
        lines.extend(["### Active Epistemic Links (证据关联明细)", ""])
        for lnk in links:
            lines.append(
                f"- `{lnk['owner_id']}` (r{lnk['owner_revision']}) **`{str(lnk['relation']).upper()}`** "
                f"`{lnk['target_id']}` (r{lnk['target_revision']}) — *{lnk.get('rationale', '')}*"
            )
        lines.append("")

    lines.extend(["## 4. Grounded Evidence & Source Snapshots (原文引文与资料快照)", ""])
    if evidences:
        for ev in evidences:
            p = ev.get("payload") or {}
            quote = str(
                p.get("quote") or p.get("extracted_text") or ev.get("summary") or ""
            ).strip()
            lines.append(
                f"- **`{ev['object_id']}`** (Snapshot `{p.get('snapshot_id', 'N/A')}`, Locator `{p.get('locator', 'N/A')}`): "
                f'"{quote}"'
            )
        lines.append("")

    if snapshots:
        lines.append("| Snapshot ID | Publisher | Published | Locator / Title |")
        lines.append("| :--- | :--- | :---: | :--- |")
        for s in snapshots:
            pub_safe = (
                str(s.get("publisher", "-"))
                .replace("|", "\\|")
                .replace("\n", " ")
                .replace("\r", " ")
            )
            loc_safe = (
                str(s.get("canonical_locator", "-"))
                .replace("|", "\\|")
                .replace("`", "'")
                .replace("\n", " ")
                .replace("\r", " ")
            )
            lines.append(
                f"| `{s['snapshot_id'][:16]}...` | {pub_safe} | `{str(s.get('published_at', ''))[:10]}` | `{loc_safe}` |"
            )

    if forecasts or failure_records:
        lines.extend(["## 5. v0.4 Forecast Ledger & Failure Attribution (预测账本与异常归因)", ""])
        for fc in forecasts:
            lines.append(
                f"- **Forecast `{fc['forecast_id']}`** (r{fc['revision']}, status=`{fc['status']}`, "
                f"outcome=`{fc['outcome_label']}`, horizon=`{fc['horizon_end']}`): {fc['statement']}"
            )
        for fr in failure_records:
            lines.append(
                f"- **Failure Attribution (Run `{fr['run_id']}`)**: Category=`{fr['category']}` — {fr['summary']}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def export_workspace_markdown_briefing(
    workspace_path: Path,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Build and optionally write the Markdown research briefing for a workspace."""
    ws = workspace_path.resolve()
    bundle = build_workspace_visualization_bundle(ws)
    md_text = render_workspace_markdown_briefing(bundle)
    raw_bytes = md_text.encode("utf-8")
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    target_out: Path | None = None
    if out_path is not None:
        target_out = out_path.expanduser().resolve()
        if target_out == ws or ws in target_out.parents:
            raise ValueError("OUTPUT_INSIDE_WORKSPACE_FORBIDDEN")
        if target_out.exists() and target_out.is_dir():
            raise ValueError("OUTPUT_PATH_IS_DIRECTORY")
        target_out.parent.mkdir(parents=True, exist_ok=True)
        target_out.write_bytes(raw_bytes)
    return {
        "status": "OK",
        "workspace_id": bundle["workspace"]["workspace_id"],
        "topic_id": bundle["workspace"]["topic_id"],
        "state_version": bundle["workspace"]["current_state_version"],
        "output_path": str(target_out) if target_out else None,
        "byte_size": len(raw_bytes),
        "sha256": sha256_hex,
        "markdown": md_text,
    }
