"""FixtureExecutor: deterministic replay of recorded execution results."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from irh.contracts.context import ContextSlice
from irh.contracts.exchange import ExchangeKind, ExchangeManifest
from irh.contracts.research import ResearchContract
from irh.contracts.result import ResultPackage


class FixtureExecutorError(Exception):
    """Error during fixture result playback."""


class FixtureExecutor:
    """Replays pre-recorded research results with strict contract binding."""

    def __init__(
        self, fixture_path: Path | None = None, raw_data: dict[str, Any] | None = None
    ) -> None:
        if raw_data is not None:
            self._data = raw_data
        elif fixture_path is not None and fixture_path.is_file():
            self._data = json.loads(fixture_path.read_text(encoding="utf-8"))
        elif fixture_path is not None and (fixture_path / "executor-result.json").is_file():
            self._data = json.loads(
                (fixture_path / "executor-result.json").read_text(encoding="utf-8")
            )
        else:
            raise FixtureExecutorError(
                f"Valid fixture result source required, got path: {fixture_path}"
            )

    def execute(self, contract: ResearchContract) -> ResultPackage:
        """Replay recorded execution for the given contract."""
        pkg_data = dict(self._data)

        # Force contract binding and simulated capability flag
        expected_contract_id = pkg_data.get("contract_id")
        if expected_contract_id and expected_contract_id != contract.contract_id:
            # Re-bind to requested contract if matching template
            pkg_data["contract_id"] = contract.contract_id

        pkg_data["contract_id"] = contract.contract_id
        pkg_data["contract_hash"] = contract.compute_hash()
        pkg_data["run_id"] = contract.run_id
        # Strict guardrail: simulated is ALWAYS true for fixture replay
        pkg_data["simulated"] = True

        try:
            package = ResultPackage.model_validate(pkg_data)
        except Exception as exc:
            raise FixtureExecutorError(
                f"Recorded fixture payload failed schema validation: {exc}"
            ) from exc

        return package

    def execute_relay_bundle(self, bundle_dir: Path) -> tuple[ResultPackage, dict[str, Any]]:
        """Consume an exported research relay bundle, verifying all manifest files, reading sources, and binding recorded response."""
        manifest_file = bundle_dir / "exchange-manifest.json"
        if not manifest_file.is_file():
            raise FixtureExecutorError(f"Missing exchange-manifest.json in bundle: {bundle_dir}")

        manifest_bytes = manifest_file.read_bytes()
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        try:
            manifest_data = json.loads(manifest_bytes.decode("utf-8"))
            manifest = ExchangeManifest.model_validate(manifest_data)
        except Exception as exc:
            raise FixtureExecutorError(f"Invalid exchange-manifest.json in bundle: {exc}") from exc

        if not manifest.files:
            raise FixtureExecutorError("Exchange manifest declares zero files.")

        source_files_declared = [ef for ef in manifest.files if ef.path.startswith("sources/")]
        if not source_files_declared:
            raise FixtureExecutorError(
                "Exchange manifest declares zero source files under sources/."
            )

        declared_paths = [ef.path for ef in manifest.files]
        if len(set(declared_paths)) != len(declared_paths):
            raise FixtureExecutorError("Duplicate file paths in exchange manifest.")
        if not {"contract.json", "context.json"}.issubset(declared_paths):
            raise FixtureExecutorError("Manifest must declare contract.json and context.json.")

        # 1. Verify EVERY file declared in exchange-manifest exists on disk, matches size and sha256
        for ef in manifest.files:
            p = ef.path
            if Path(p).is_absolute() or ".." in Path(p).parts:
                raise FixtureExecutorError(
                    f"Forbidden path traversal detected in exchange manifest: '{p}'"
                )
            disk_file = bundle_dir / p
            if not disk_file.resolve().is_relative_to(bundle_dir.resolve()):
                raise FixtureExecutorError(f"Exchange file escapes bundle: '{p}'")
            if not disk_file.is_file():
                raise FixtureExecutorError(
                    f"Declared exchange file '{p}' does not exist on disk in bundle."
                )
            actual_size = disk_file.stat().st_size
            if actual_size != ef.byte_size:
                raise FixtureExecutorError(
                    f"Byte size mismatch for exchange file '{p}': expected {ef.byte_size}, got {actual_size}"
                )
            actual_hash = hashlib.sha256(disk_file.read_bytes()).hexdigest()
            if actual_hash != ef.sha256:
                raise FixtureExecutorError(
                    f"SHA-256 mismatch for exchange file '{p}': expected {ef.sha256}, got {actual_hash}"
                )

        # 2. Read contract.json and context.json strictly from bundle
        contract_file = bundle_dir / "contract.json"
        if not contract_file.is_file():
            raise FixtureExecutorError("Missing contract.json in bundle.")
        try:
            contract = ResearchContract.model_validate_json(
                contract_file.read_text(encoding="utf-8")
            )
        except Exception as exc:
            raise FixtureExecutorError(f"Failed to parse contract.json in bundle: {exc}") from exc

        context_file = bundle_dir / "context.json"
        if not context_file.is_file():
            raise FixtureExecutorError("Missing context.json in bundle.")
        try:
            context = ContextSlice.model_validate_json(context_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise FixtureExecutorError(f"Failed to parse context.json in bundle: {exc}") from exc

        if (
            manifest.exchange_kind != ExchangeKind.RESEARCH_EXPORT
            or manifest.contract_id != contract.contract_id
            or manifest.run_id != contract.run_id
            or set(manifest.permitted_artifacts) != set(contract.permitted_artifact_hashes)
        ):
            raise FixtureExecutorError("Manifest identity or permissions mismatch with contract.")
        if context != contract.context:
            raise FixtureExecutorError("Bundle context does not match contract context.")

        # 3. Verify permitted relations from bundle
        if not contract.permitted_artifact_hashes:
            raise FixtureExecutorError("Contract in bundle has no permitted_artifact_hashes.")
        if not contract.permitted_source_ids:
            raise FixtureExecutorError("Contract in bundle has no permitted_source_ids.")

        # This recorded-response adapter has no snapshot/source index. Refuse ambiguity
        # instead of guessing which source owns an evidence snapshot.
        if len(set(contract.permitted_source_ids)) != 1:
            raise FixtureExecutorError("Recorded relay requires exactly one permitted source.")

        # 4. Read source content strictly from bundle's sources/ directory
        verified_sources: list[dict[str, Any]] = []
        bundle_sources_text: dict[str, str] = {}
        for h in contract.permitted_artifact_hashes:
            relative_path = f"sources/{h}.bin"
            if relative_path not in declared_paths:
                raise FixtureExecutorError(f"Permitted source '{relative_path}' is not declared.")
            src_disk_file = bundle_dir / relative_path
            if not src_disk_file.is_file():
                raise FixtureExecutorError(
                    f"Permitted source file 'sources/{h}.bin' does not exist on disk in bundle."
                )
            src_bytes = src_disk_file.read_bytes()
            if hashlib.sha256(src_bytes).hexdigest() != h:
                raise FixtureExecutorError(f"Source content does not match permitted hash: {h}")
            bundle_sources_text[h] = src_bytes.decode("utf-8", errors="replace")
            verified_sources.append(
                {
                    "relative_path": f"sources/{h}.bin",
                    "sha256": h,
                    "byte_size": len(src_bytes),
                }
            )

        # 5. Check recorded response quotes against bundle sources, and bind
        pkg_data = copy.deepcopy(self._data)
        pkg_data["contract_id"] = contract.contract_id
        pkg_data["contract_hash"] = contract.compute_hash()
        pkg_data["run_id"] = contract.run_id
        pkg_data["simulated"] = True
        pkg_data["requirement_manifest"] = dict.fromkeys(contract.requirement_ids, "MET")

        for clm in pkg_data.get("proposed_claims", []):
            for cit in clm.get("citations", []):
                quote = cit.get("quote", "")
                if not quote:
                    raise FixtureExecutorError("Citation in recorded response missing quote.")
                matching_hash = next(
                    (h for h, txt in bundle_sources_text.items() if quote in txt),
                    None,
                )
                if not matching_hash:
                    raise FixtureExecutorError(
                        f"Citation quote '{quote}' not found in any permitted source in bundle."
                    )
                matching_snapshots = {
                    ev.payload["snapshot_id"]
                    for ev in context.evidence
                    if ev.payload.get("snapshot_id")
                    and quote in ev.payload.get("extracted_text", "")
                }
                if len(matching_snapshots) != 1:
                    raise FixtureExecutorError("Citation must match exactly one context snapshot.")
                snapshot_id = next(iter(matching_snapshots))
                cit["source_id"] = contract.permitted_source_ids[0]
                cit["snapshot_id"] = snapshot_id
                cit["text_hash"] = hashlib.sha256(quote.encode("utf-8")).hexdigest()

        try:
            package = ResultPackage.model_validate(pkg_data)
        except Exception as exc:
            raise FixtureExecutorError(f"Failed to validate ResultPackage: {exc}") from exc

        evidence: dict[str, Any] = {
            "bundle_manifest_hash": manifest_hash,
            "sources_verified": verified_sources,
            "contract_id": contract.contract_id,
            "run_id": contract.run_id,
            "snapshot_ids": sorted(
                {cit.snapshot_id for claim in package.proposed_claims for cit in claim.citations}
            ),
        }
        return package, evidence
