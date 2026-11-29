"""File Relay exchange protocol: export and import research exchange packages."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from sqlalchemy import select

from irh.application.backup import _resolve_contained_path
from irh.application.workspace import load_workspace_config
from irh.contracts.exchange import ExchangeFile, ExchangeKind, ExchangeManifest
from irh.contracts.research import ResearchContract
from irh.contracts.result import ResultPackage
from irh.domain.common import IdFactory
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import ContractModel, SourceSnapshotModel
from irh.ports.clock import Clock, SystemClock

RELAY_INSTRUCTIONS_TEMPLATE = """# Research Task Instructions

You are acting as an offline research agent. Your task is to investigate the question specified in `contract.json` using ONLY the permitted materials provided in the `sources/` directory.

## Constraints & Requirements:
1. **Return Proposals Only**: Propose claims, links, theses, or evidence in `result.json` conforming to `schemas/result-package.schema.json`.
2. **Explicit Citations**: Every proposed claim MUST cite raw source locator IDs, text hashes, and verbatim quotes from the permitted sources.
3. **No Direct State Writes**: Do NOT output canonical write commands. Output only structured proposals.
4. **Transparent Boundaries**: If a requirement cannot be fulfilled or a search fails, explicitly record it under `failed_searches` and `unmet_requirements`.
5. **No Network Access**: Do not attempt to access external websites or tools not provided in this package.
"""


class RelayError(Exception):
    """Error during relay package export or import."""


def export_research_relay(
    workspace_path: Path,
    contract_id: str,
    export_dir: Path,
    clock: Clock | None = None,
) -> ExchangeManifest:
    """Export a self-contained research relay directory for offline execution."""
    clock = clock or SystemClock()
    ws_config = load_workspace_config(workspace_path)
    store = ArtifactStore(workspace_path)

    # 1. Load contract from DB
    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    source_bindings: list[dict[str, str]] = []
    with session_factory() as session:
        c_model = (
            session.execute(select(ContractModel).where(ContractModel.contract_id == contract_id))
            .scalars()
            .first()
        )
        if not c_model:
            raise RelayError(f"Contract '{contract_id}' not found in database.")

        # Also retrieve contract JSON from run_records
        from irh.infrastructure.persistence.models import RunRecordModel

        rec = (
            session.execute(
                select(RunRecordModel).where(
                    RunRecordModel.run_id == c_model.run_id,
                    RunRecordModel.record_kind == "research_contract",
                )
            )
            .scalars()
            .first()
        )
        if not rec:
            raise RelayError(f"Research contract record not found for run '{c_model.run_id}'.")

        contract_json_str = rec.payload_json
        contract = ResearchContract.model_validate_json(contract_json_str)

        # Persist the source -> snapshot -> artifact relationship in the relay.  A
        # provider process must not have to infer this relationship from ordering,
        # titles, or UUID-shaped text in a model response.
        snapshots = (
            session.execute(
                select(SourceSnapshotModel).where(
                    SourceSnapshotModel.source_id.in_(contract.permitted_source_ids)
                )
            )
            .scalars()
            .all()
        )
        permitted_hashes = set(contract.permitted_artifact_hashes)
        seen_snapshots: set[str] = set()
        for snapshot in sorted(snapshots, key=lambda item: item.snapshot_id):
            if snapshot.snapshot_id in seen_snapshots:
                continue
            if (
                snapshot.raw_hash in permitted_hashes
                or snapshot.normalized_hash in permitted_hashes
            ):
                source_bindings.append(
                    {
                        "source_id": snapshot.source_id,
                        "snapshot_id": snapshot.snapshot_id,
                        "raw_hash": snapshot.raw_hash,
                        "normalized_hash": snapshot.normalized_hash,
                    }
                )
                seen_snapshots.add(snapshot.snapshot_id)

    engine.dispose()

    # 2. Prepare export directory
    export_dir.mkdir(parents=True, exist_ok=True)
    sources_dir = export_dir / "sources"
    sources_dir.mkdir(exist_ok=True)
    schemas_dir = export_dir / "schemas"
    schemas_dir.mkdir(exist_ok=True)

    files_list: list[ExchangeFile] = []

    # Write contract.json
    contract_bytes = contract.canonical_json().encode("utf-8")
    (export_dir / "contract.json").write_bytes(contract_bytes)
    files_list.append(
        ExchangeFile(
            path="contract.json",
            byte_size=len(contract_bytes),
            sha256=hashlib.sha256(contract_bytes).hexdigest(),
            media_type="application/json",
        )
    )

    # Write context.json
    context_bytes = json.dumps(
        contract.context.model_dump(mode="json"), indent=2, sort_keys=True
    ).encode("utf-8")
    (export_dir / "context.json").write_bytes(context_bytes)
    files_list.append(
        ExchangeFile(
            path="context.json",
            byte_size=len(context_bytes),
            sha256=hashlib.sha256(context_bytes).hexdigest(),
            media_type="application/json",
        )
    )

    binding_bytes = json.dumps(
        {"bindings": source_bindings}, indent=2, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    (export_dir / "source-bindings.json").write_bytes(binding_bytes)
    files_list.append(
        ExchangeFile(
            path="source-bindings.json",
            byte_size=len(binding_bytes),
            sha256=hashlib.sha256(binding_bytes).hexdigest(),
            media_type="application/json",
        )
    )

    # Write instructions.md
    inst_bytes = RELAY_INSTRUCTIONS_TEMPLATE.encode("utf-8")
    (export_dir / "instructions.md").write_bytes(inst_bytes)
    files_list.append(
        ExchangeFile(
            path="instructions.md",
            byte_size=len(inst_bytes),
            sha256=hashlib.sha256(inst_bytes).hexdigest(),
            media_type="text/markdown",
        )
    )

    # Write schema
    schema_bytes = json.dumps(ResultPackage.model_json_schema(), indent=2, sort_keys=True).encode(
        "utf-8"
    )
    (schemas_dir / "result-package.schema.json").write_bytes(schema_bytes)
    files_list.append(
        ExchangeFile(
            path="schemas/result-package.schema.json",
            byte_size=len(schema_bytes),
            sha256=hashlib.sha256(schema_bytes).hexdigest(),
            media_type="application/json",
        )
    )

    # Copy permitted source artifacts
    for h in contract.permitted_artifact_hashes:
        art_path = store.get_path(h)
        if art_path:
            if art_path.is_symlink():
                raise RelayError(
                    f"Symlink source artifact forbidden during relay export: '{art_path}'."
                )
            if art_path.is_file():
                rel_source = f"sources/{h}.bin"
                target_file = _resolve_contained_path(
                    export_dir, rel_source, err_cls=RelayError, must_exist=False
                )
                content = art_path.read_bytes()
                target_file.write_bytes(content)
                files_list.append(
                    ExchangeFile(
                        path=rel_source,
                        byte_size=len(content),
                        sha256=h,
                        media_type="application/octet-stream",
                    )
                )

    # Build and write exchange-manifest.json
    manifest_id = IdFactory.make_id(ws_config.mode, seed=f"ex-{contract_id}-{clock.now_iso()}")
    manifest = ExchangeManifest(
        manifest_id=manifest_id,
        exchange_kind=ExchangeKind.RESEARCH_EXPORT,
        protocol_version="1.0",
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        files=files_list,
        permitted_artifacts=contract.permitted_artifact_hashes,
        created_at=clock.now_iso(),
        expires_at=None,
    )

    manifest_bytes = manifest.canonical_json().encode("utf-8")
    (export_dir / "exchange-manifest.json").write_bytes(manifest_bytes)

    return manifest


def import_research_relay(
    workspace_path: Path,
    import_dir: Path,
    clock: Clock | None = None,
) -> ResultPackage:
    """Import and validate a returned research relay package from an external runner."""
    clock = clock or SystemClock()

    manifest_path = _resolve_contained_path(
        import_dir, "exchange-manifest.json", err_cls=RelayError, must_exist=False
    )
    if not manifest_path.is_file():
        raise RelayError(f"Missing exchange-manifest.json in '{import_dir}'.")

    try:
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = ExchangeManifest.model_validate(manifest_data)
    except Exception as exc:
        raise RelayError(f"Invalid exchange-manifest.json: {exc}") from exc

    # Check for path traversal, symlink escape, or missing files
    for ef in manifest.files:
        p = ef.path
        file_on_disk = _resolve_contained_path(import_dir, p, err_cls=RelayError, must_exist=False)
        if not file_on_disk.is_file():
            raise RelayError(f"Declared exchange file '{p}' does not exist on disk.")

        content = file_on_disk.read_bytes()
        actual_hash = hashlib.sha256(content).hexdigest()
        if actual_hash != ef.sha256:
            raise RelayError(
                f"Hash mismatch for exchange file '{p}': expected {ef.sha256}, got {actual_hash}"
            )

    result_path = _resolve_contained_path(
        import_dir, "result.json", err_cls=RelayError, must_exist=False
    )
    if not result_path.is_file():
        raise RelayError(f"Required result file 'result.json' missing in '{import_dir}'.")

    try:
        result_data = json.loads(result_path.read_text(encoding="utf-8"))
        result_pkg = ResultPackage.model_validate(result_data)
    except Exception as exc:
        raise RelayError(f"result.json failed schema validation: {exc}") from exc

    # Check contract identity matches
    if result_pkg.contract_id != manifest.contract_id:
        raise RelayError(
            f"Contract ID mismatch: manifest has '{manifest.contract_id}', result has '{result_pkg.contract_id}'"
        )

    return result_pkg
