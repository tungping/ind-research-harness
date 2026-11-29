"""Compile F2 work items into an explicit versioned domain checklist."""

from __future__ import annotations

from pathlib import Path

from irh.application.watch_plan import build_watch_plan
from irh.contracts.domain_playbook import (
    DomainCheckCategory,
    DomainPlaybookCheck,
    DomainPlaybookItem,
    DomainPlaybookResult,
)
from irh.contracts.watch import WatchPlanResult, WatchResearchMode
from irh.domain.domain_pack import (
    DomainPack,
    DomainPackError,
    load_domain_pack,
    load_workspace_domain_pack,
)

SEMICONDUCTOR_DOMAIN = "semiconductor"
SEMICONDUCTOR_PLAYBOOK_ID = "semiconductor-research"
SEMICONDUCTOR_PLAYBOOK_VERSION = "semiconductor-v0.3.0"

_MODE_FOCUS: dict[WatchResearchMode, str] = {
    WatchResearchMode.FACT_VERIFICATION: (
        "Verify the factual question against the requested subject, scope, and resolution criteria"
    ),
    WatchResearchMode.EVIDENCE_COMPLETION: (
        "Close the named evidence gap without changing the missing fact's subject, scope, or units"
    ),
    WatchResearchMode.FALSIFIER_SEARCH: (
        "Search for counter-evidence that could weaken the falsifier's target claim or thesis"
    ),
    WatchResearchMode.DEPENDENCY_REVIEW: (
        "Recheck the linked dependency's identity, validity, and effect on the owning thesis"
    ),
}

_CHECK_SPECS: tuple[tuple[DomainCheckCategory, str, str], ...] = (
    (
        DomainCheckCategory.SUBJECT_IDENTITY,
        "subject-identity",
        "Identify the legal company, supplier/customer role, product, or named entity before comparing evidence.",
    ),
    (
        DomainCheckCategory.PRODUCT_PROCESS_NODE,
        "product-process-node",
        "Record the exact product, package, memory generation, logic/foundry process node, or technology name.",
    ),
    (
        DomainCheckCategory.TIME_BASIS,
        "time-basis",
        "Separate publication date, event/data period, fiscal period, as-of date, and forecast versus actual status.",
    ),
    (
        DomainCheckCategory.METRIC_UNITS,
        "metric-units",
        "Preserve the metric and units for capacity, shipments, inventory, or price, including scale, basis, and period.",
    ),
    (
        DomainCheckCategory.FIRST_PARTY_PRIORITY,
        "first-party-priority",
        "Prioritize company filings, earnings materials, product documents, regulators, or official consortium material and record independent corroboration separately.",
    ),
)


def _checks_for(
    mode: WatchResearchMode,
    pack: DomainPack | None = None,
) -> list[DomainPlaybookCheck]:
    focus = _MODE_FOCUS[mode]
    resolved_pack = pack if pack is not None else load_domain_pack(SEMICONDUCTOR_DOMAIN)
    return [
        DomainPlaybookCheck(
            check_id=f"{resolved_pack.domain_id}-{spec.check_slug}",
            category=spec.category,
            instruction=f"{focus}. {spec.instruction}",
            completion_evidence=spec.completion_evidence,
        )
        for spec in resolved_pack.checks
    ]


def compile_domain_playbook(
    watch_plan: WatchPlanResult,
    *,
    domain: str = SEMICONDUCTOR_DOMAIN,
    pack: DomainPack | None = None,
) -> DomainPlaybookResult:
    """Attach the versioned domain checklist from a DomainPack to each F2 work item."""
    normalized_domain = domain.strip().lower()
    resolved_pack = pack
    if resolved_pack is None:
        try:
            resolved_pack = load_domain_pack(normalized_domain)
        except DomainPackError:
            return DomainPlaybookResult(
                status="unsupported",
                domain=normalized_domain or domain,
                topic_id=watch_plan.topic_id,
                state_version=watch_plan.state_version,
                playbook_id=SEMICONDUCTOR_PLAYBOOK_ID,
                playbook_version=SEMICONDUCTOR_PLAYBOOK_VERSION,
                items=[],
                explanation=(
                    f"Domain '{normalized_domain or domain}' is not supported by the current "
                    "versioned offline playbook; no checklist was applied."
                ),
            )

    if watch_plan.status == "empty" or not watch_plan.work_items:
        return DomainPlaybookResult(
            status="empty",
            domain=resolved_pack.domain_id,
            topic_id=watch_plan.topic_id,
            state_version=watch_plan.state_version,
            playbook_id=resolved_pack.playbook_id,
            playbook_version=resolved_pack.playbook_version,
            items=[],
            explanation=(
                f"No F2 work items exist in the current canonical State, so no {resolved_pack.domain_id} "
                "domain checklist was applied."
            ),
        )

    items = [
        DomainPlaybookItem(
            work_item_id=item.work_item_id,
            query=item.query,
            reason=item.reason,
            source_object_type=item.source_object_type,
            source_object_id=item.source_object_id,
            priority=item.priority,
            sort_key=item.sort_key,
            research_mode=item.research_mode,
            verification_steps=list(item.verification_steps),
            completion_evidence=list(item.completion_evidence),
            playbook_id=resolved_pack.playbook_id,
            playbook_version=resolved_pack.playbook_version,
            checks=_checks_for(item.research_mode, resolved_pack),
        )
        for item in sorted(watch_plan.work_items, key=lambda work_item: work_item.sort_key)
    ]
    return DomainPlaybookResult(
        status="ok",
        domain=resolved_pack.domain_id,
        topic_id=watch_plan.topic_id,
        state_version=watch_plan.state_version,
        playbook_id=resolved_pack.playbook_id,
        playbook_version=resolved_pack.playbook_version,
        items=items,
        explanation=(
            f"Applied {resolved_pack.playbook_version} to {len(items)} F2 work items; "
            "the checklist enriches research planning and does not decide factual truth."
        ),
    )


def build_domain_playbook(
    workspace_path: Path,
    *,
    domain: str | None = None,
) -> DomainPlaybookResult:
    """Read the current F2 plan and attach the requested or workspace-bound domain checklist."""
    watch_plan = build_watch_plan(workspace_path)
    if domain is None:
        ws_pack = load_workspace_domain_pack(workspace_path)
        return compile_domain_playbook(watch_plan, domain=ws_pack.domain_id, pack=ws_pack)
    normalized = domain.strip().lower()
    try:
        ws_pack = load_workspace_domain_pack(workspace_path)
        if ws_pack.domain_id == normalized:
            return compile_domain_playbook(watch_plan, domain=ws_pack.domain_id, pack=ws_pack)
    except DomainPackError:
        pass
    return compile_domain_playbook(watch_plan, domain=domain)
