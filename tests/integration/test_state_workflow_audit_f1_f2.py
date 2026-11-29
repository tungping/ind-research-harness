"""Fresh synthetic audit F1/F2 regressions; no historical fixture is changed."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import select

from irh.application import planner, state_workflow
from irh.application.context_builder import build_context_slice
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.runner import ControlledRunner
from irh.application.state_authority import StateAuthority
from irh.application.workspace import load_workspace_config
from irh.contracts.canonical import CanonicalRevision, ConfidenceLevel, ObjectKind, ValidityStatus
from irh.contracts.diff import CreateRevisionOp, RetractOp, StateDiff, SupersedeOp
from irh.contracts.result import ProposedLink
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewResultItem, ReviewVerdict
from irh.infrastructure.persistence.models import CanonicalRevisionModel
from irh.ports.clock import SimulatedClock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "state_v1_fixture", ROOT / "tests/integration/test_state_workflow.py"
)
assert SPEC is not None and SPEC.loader is not None
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)
CLOCK = SimulatedClock("2030-01-01T00:00:00Z")


def revision(object_id, topic, number=1, kind=ObjectKind.CLAIM):
    return CanonicalRevision(
        object_id=object_id,
        revision=number,
        kind=kind,
        topic_id=topic,
        validity=ValidityStatus.ACTIVE,
        confidence=ConfidenceLevel.MEDIUM,
        payload={
            "question_text": "Synthetic question",
            "required_evidence": "Synthetic evidence",
            "resolution_criteria": "Synthetic criterion",
            "trigger_condition": "Synthetic trigger",
        }
        if kind == ObjectKind.QUESTION
        else {
            "claim_type": "source_statement",
            "subject": "Synthetic dependency",
            "statement": f"Synthetic revision {number}",
            "time_scope": None,
            "applicable_scope": "general",
        },
        search_text="Synthetic fixture only",
    )


def submit(workspace, topic, policy, operations, name):
    auth = StateAuthority(workspace, clock=CLOCK)
    try:
        return auth.submit_diff(
            StateDiff(
                diff_id=name,
                topic_id=topic,
                base_state_version=auth.get_current_state_version(),
                policy_version=policy,
                idempotency_key=name,
                operations=operations,
                reason="Synthetic test setup; not independently validated empirical knowledge",
            )
        )
    finally:
        auth.close()


def setup(tmp_path, status="active", base=2, dependency=True):
    workspace, _, initial, package, review = FIXTURE.saved.__wrapped__(tmp_path)
    topic = initial.topic_id
    target = revision(
        "external-old",
        "wrong-topic" if status == "topic" else topic,
        kind=ObjectKind.QUESTION if status == "kind" else ObjectKind.CLAIM,
    )
    first = revision("other", topic) if status in {"missing", "future"} else target
    submit(workspace, topic, initial.policy_id, [CreateRevisionOp(revision=first)], "seed-1")
    if base == 2:
        if status == "retracted":
            operations = [
                RetractOp(
                    object_id="external-old", target_revision=1, reason="Synthetic withdrawal"
                )
            ]
        elif status == "superseded":
            operations = [
                CreateRevisionOp(revision=revision("replacement", topic)),
                SupersedeOp(
                    object_id="external-old",
                    old_revision=1,
                    new_object_id="replacement",
                    reason="Synthetic replacement",
                ),
            ]
        elif status == "active2":
            operations = [CreateRevisionOp(revision=revision("external-old", topic, 2))]
        else:
            operations = [CreateRevisionOp(revision=revision("unrelated", topic))]
        submit(workspace, topic, initial.policy_id, operations, "seed-2")
    runner = ControlledRunner(workspace, clock=CLOCK)
    run_id, contract = runner.create_run(
        initial.question,
        run_id="native-nonzero-run",
        permitted_source_ids=initial.permitted_source_ids,
        permitted_artifact_hashes=initial.permitted_artifact_hashes,
    )
    assert load_workspace_config(workspace).state_version == 0
    assert contract.base_state_version == contract.context.base_state_version == base
    if status == "future":
        submit(workspace, topic, initial.policy_id, [CreateRevisionOp(revision=target)], "future")
    package = package.model_copy(deep=True)
    package.contract_id, package.contract_hash, package.run_id = (
        contract.contract_id,
        contract.compute_hash(),
        run_id,
    )
    if dependency:
        package.proposed_links.append(
            ProposedLink(source_id="claim-new", target_id="external-old", relation="depends_on")
        )
    runner.execute_run(run_id, result_package=package, stop_at_review=True)
    runner.close()
    blind_task = build_blind_review_task(workspace, contract, clock=CLOCK)
    blind = ReviewResult(
        result_id="native-blind",
        task_id=blind_task.task_id,
        task_hash=blind_task.compute_hash(),
        reviewer_id="fixture-reviewer",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id=req,
                verdict=ReviewVerdict.APPROVE,
                rule_id="FIXTURE",
                reason="Synthetic protocol only, not a real semantic judgment",
                citations=[FIXTURE.QUOTE],
            )
            for req in contract.requirement_ids
        ],
        simulated=True,
        created_at=CLOCK.now_iso(),
    )
    task = build_compare_review_task(
        workspace, contract, package, blind.compute_hash(), clock=CLOCK
    )
    review = review.model_copy(deep=True)
    review.result_id, review.task_id, review.task_hash = (
        "native-compare",
        task.task_id,
        task.compute_hash(),
    )
    for result in (blind, review):
        (workspace / "review_results" / (result.result_id + ".json")).write_text(
            result.canonical_json()
        )
        (workspace / "review_materials" / (result.result_id + ".json")).write_bytes(
            (workspace / "review_materials/compare.json").read_bytes()
        )
    print(
        "F1F2_NATIVE_INPUTS "
        + json.dumps(
            {
                "workspace": str(workspace),
                "run_id": run_id,
                "contract": contract.model_dump(mode="json"),
                "package": package.model_dump(mode="json"),
                "tree": FIXTURE.tree(workspace),
                "tables": FIXTURE.tables(workspace),
                "review_inputs": {
                    str(p.relative_to(workspace)): p.read_text()
                    for folder in ("review_tasks", "review_results", "review_materials")
                    for p in sorted((workspace / folder).glob("*.json"))
                },
            }
        )
    )
    return workspace, run_id, contract, package, workspace / "review_results/native-compare.json"


def preview_and_prepare(workspace, run_id, review):
    before_tree, before = FIXTURE.tree(workspace), FIXTURE.tables(workspace)
    result, preview = FIXTURE.cli(workspace, "propose", run_id, "--review", str(review))
    assert result.returncode == 0 and preview["can_apply"], preview
    assert FIXTURE.tree(workspace) == before_tree and FIXTURE.tables(workspace) == before
    result, prepared = FIXTURE.cli(
        workspace,
        "propose",
        run_id,
        "--review",
        str(review),
        "--apply",
        "--expected-preview-hash",
        preview["preview_hash"],
    )
    assert result.returncode == 0, prepared
    after = FIXTURE.tables(workspace)
    assert {name for name in before if before[name] != after[name]} == {
        "runs",
        "run_records",
        "proposals",
    }
    print(
        "F1F2_PREPARE "
        + json.dumps(
            {
                "before_tree": before_tree,
                "after_tree": FIXTURE.tree(workspace),
                "before": before,
                "after": after,
                "preview": preview,
                "prepared": prepared,
            }
        )
    )
    return prepared


def apply(workspace, prepared):
    return FIXTURE.cli(
        workspace,
        "commit",
        prepared["proposal_id"],
        "--apply",
        "--expected-diff-hash",
        prepared["diff_hash"],
        "--expected-base-version",
        str(prepared["diff"]["base_state_version"]),
    )


@pytest.mark.parametrize("base", [1, 2])
def test_native_nonzero_complete_public_flow(tmp_path, base):
    workspace, run_id, contract, _, review = setup(tmp_path, base=base)
    assert {c.object_id for c in contract.context.claims} == (
        {"external-old"} if base == 1 else {"external-old", "unrelated"}
    )
    direct = build_context_slice(workspace)
    assert direct.base_state_version == base and direct.claims == contract.context.claims
    prepared = preview_and_prepare(workspace, run_id, review)
    before = FIXTURE.tree(workspace)
    result, _ = FIXTURE.cli(workspace, "commit", prepared["proposal_id"])
    assert result.returncode == 0 and FIXTURE.tree(workspace) == before
    result, committed = apply(workspace, prepared)
    assert result.returncode == 0 and committed["outcome"]["resulting_state_version"] == base + 1
    final = FIXTURE.tables(workspace)
    links = final["canonical_links"]
    assert any(row[0] == "claim-new" and row[2:4] == ("external-old", 1) for row in links)
    print(
        "F1F2_COMMITTED "
        + json.dumps(
            {"contract": contract.model_dump(mode="json"), "committed": committed, "tables": final}
        )
    )


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("retracted", "inactive at contract base"),
        ("superseded", "inactive at contract base"),
        ("active2", "UNSUPPORTED_TARGET_REVISION"),
        ("missing", "outside the allowed base"),
        ("future", "outside the allowed base"),
        ("topic", "topic mismatch"),
        ("kind", "direction/type mismatch"),
    ],
)
def test_effective_invalid_dependency_rejected_for_exact_reason(tmp_path, status, reason):
    workspace, run_id, _, _, review = setup(tmp_path, status=status)
    before_tree, before = FIXTURE.tree(workspace), FIXTURE.tables(workspace)
    result, output = FIXTURE.cli(workspace, "propose", run_id, "--review", str(review))
    assert result.returncode == 20 and reason in output["message"], output
    assert FIXTURE.tree(workspace) == before_tree
    result, explicit = FIXTURE.cli(
        workspace,
        "propose",
        run_id,
        "--review",
        str(review),
        "--apply",
        "--expected-preview-hash",
        "0" * 64,
    )
    assert result.returncode == 20 and reason in explicit["message"], explicit
    after = FIXTURE.tables(workspace)
    assert after == before
    print(
        "F1F2_REJECTION "
        + json.dumps(
            {
                "status": status,
                "reason": reason,
                "before_tree": before_tree,
                "after_tree": FIXTURE.tree(workspace),
                "before": before,
                "after": after,
                "preview": output,
                "apply": explicit,
            }
        )
    )


@pytest.mark.parametrize("future_status", ["retracted", "superseded"])
def test_durable_replay_uses_original_base_not_future_revision(tmp_path, future_status):
    workspace, run_id, contract, _, review = setup(tmp_path)
    prepared = preview_and_prepare(workspace, run_id, review)
    result, original = apply(workspace, prepared)
    assert result.returncode == 0
    if future_status == "retracted":
        operations = [
            RetractOp(object_id="external-old", target_revision=1, reason="Future withdrawal")
        ]
    else:
        operations = [
            CreateRevisionOp(revision=revision("replacement", contract.topic_id)),
            SupersedeOp(
                object_id="external-old",
                old_revision=1,
                new_object_id="replacement",
                reason="Future replacement",
            ),
        ]
    submit(workspace, contract.topic_id, contract.policy_id, operations, "after-durable")
    before, before_tree = FIXTURE.tables(workspace), FIXTURE.tree(workspace)
    result, read = FIXTURE.cli(workspace, "commit", prepared["proposal_id"])
    assert result.returncode == 0 and read["outcome"] == original["outcome"], read
    assert FIXTURE.tree(workspace) == before_tree
    result, replay = apply(workspace, prepared)
    assert result.returncode == 0 and replay["outcome"] == original["outcome"], replay
    assert FIXTURE.tables(workspace) == before
    print(
        "F1F2_REPLAY "
        + json.dumps(
            {
                "future_status": future_status,
                "before": before,
                "after": FIXTURE.tables(workspace),
                "original": original,
                "replay": replay,
            }
        )
    )
    material = workspace / "review_materials/native-compare.json"
    material.write_text(material.read_text() + " ")
    changed = FIXTURE.tables(workspace)
    result, rejected = apply(workspace, prepared)
    assert result.returncode == 21 and "changed" in rejected["message"]
    assert FIXTURE.tables(workspace) == changed


def test_context_snapshot_excludes_later_content(tmp_path, monkeypatch):
    workspace, _, initial, _, _ = FIXTURE.saved.__wrapped__(tmp_path)
    submit(
        workspace,
        initial.topic_id,
        initial.policy_id,
        [CreateRevisionOp(revision=revision("external-old", initial.topic_id))],
        "first",
    )
    original = planner.build_context_slice
    seen = {}

    def advance_then_read(path, **kwargs):
        # Planner already read base1 in its transaction. Inject new data in that
        # same synthetic transaction: even visible later rows must be excluded.
        session = kwargs["session"]
        from irh.infrastructure.persistence.models import CommitModel, WorkspaceMetaModel

        old_commit = session.scalars(select(CommitModel)).first()
        later = CommitModel(
            commit_id="injected-future",
            state_version=2,
            parent_version=1,
            run_id=None,
            proposal_id=None,
            policy_id=initial.policy_id,
            committed_at=CLOCK.now_iso(),
        )
        # Explicit setup uses actual model columns, not altered product queries.
        session.add(later)
        session.flush()
        row = session.get(CanonicalRevisionModel, ("external-old", 1))
        future = {c.name: getattr(row, c.name) for c in row.__table__.columns}
        future.update(revision=2, validity="retracted", commit_id=later.commit_id)
        session.add(CanonicalRevisionModel(**future))
        session.get(WorkspaceMetaModel, load_workspace_config(path).workspace_id).state_version = 2
        session.flush()
        seen["old_commit"] = old_commit.commit_id
        return original(path, **kwargs)

    monkeypatch.setattr(planner, "build_context_slice", advance_then_read)
    planned = planner.ContractPlanner(workspace).plan_contract("As-of fixture", run_id="asof-run")
    assert planned.base_state_version == planned.context.base_state_version == 1
    assert (
        planned.context.claims[0].revision == 1
        and planned.context.claims[0].validity == ValidityStatus.ACTIVE
    )
    current = build_context_slice(workspace)
    assert current.base_state_version == 2 and current.claims[0].revision == 2
    print(
        "F1_CONTEXT_ASOF "
        + json.dumps(
            {
                "contract": planned.model_dump(mode="json"),
                "current": current.model_dump(mode="json"),
                "tables": FIXTURE.tables(workspace),
            }
        )
    )


def test_context_binding_guard_is_not_weakened(tmp_path):
    workspace, run_id, contract, _, review = setup(tmp_path)
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        row = db.execute(
            "SELECT record_id,payload_json FROM run_records WHERE run_id=? AND record_kind='research_contract'",
            (run_id,),
        ).fetchone()
        payload = json.loads(row[1])
        payload["context"]["base_state_version"] = 0
        db.execute(
            "UPDATE run_records SET payload_json=? WHERE record_id=?", (json.dumps(payload), row[0])
        )
    before = FIXTURE.tree(workspace)
    result, rejected = FIXTURE.cli(workspace, "propose", run_id, "--review", str(review))
    assert result.returncode == 20 and "binding mismatch" in rejected["message"]
    assert FIXTURE.tree(workspace) == before


def test_final_transaction_rechecks_effective_target_and_rolls_back(tmp_path, monkeypatch):
    workspace, run_id, _, _, review = setup(tmp_path)
    prepared = preview_and_prepare(workspace, run_id, review)
    before = FIXTURE.tables(workspace)
    original = StateAuthority.submit_diff
    observed = {}

    def invoke(authority, diff, run_id=None, *, precondition=None):
        def alter_inside_transaction(session, durable):
            row = session.get(CanonicalRevisionModel, ("external-old", 1))
            values = {column.name: getattr(row, column.name) for column in row.__table__.columns}
            from irh.infrastructure.persistence.models import CommitModel

            base_commit = session.scalars(
                select(CommitModel).where(CommitModel.state_version == 2)
            ).one()
            values.update(revision=2, validity="retracted", commit_id=base_commit.commit_id)
            session.add(CanonicalRevisionModel(**values))
            session.flush()
            observed["same_session"] = session.in_transaction()
            precondition(session, durable)

        return original(authority, diff, run_id, precondition=alter_inside_transaction)

    monkeypatch.setattr(StateAuthority, "submit_diff", invoke)
    with pytest.raises(ValueError, match="inactive at contract base"):
        state_workflow.commit_state(
            workspace,
            prepared["proposal_id"],
            apply=True,
            expected_diff_hash=prepared["diff_hash"],
            expected_base_version=2,
        )
    assert observed["same_session"] and FIXTURE.tables(workspace) == before
    print(
        "F2_TRANSACTION_ROLLBACK "
        + json.dumps({"before": before, "after": FIXTURE.tables(workspace), "observed": observed})
    )
