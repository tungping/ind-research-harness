"""Acceptance test verifying wheel build, packaging, and isolated execution outside repo."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from irh.domain.common import ExitCode

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_wheel_build_and_standalone_execution(tmp_path: Path) -> None:
    """Building the wheel packages all migrations/templates, and executes outside the repository."""
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    uv_path = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    assert Path(uv_path).is_file(), f"uv executable not found at {uv_path}"

    env = os.environ.copy()
    env["PATH"] = f"{Path.home()}/.local/bin:{env.get('PATH', '')}"
    env["UV_OFFLINE"] = "1"

    # 1. Build wheel using uv build
    build_res = subprocess.run(
        [
            uv_path,
            "build",
            "--wheel",
            "--out-dir",
            str(dist_dir),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60.0,
    )
    assert build_res.returncode == 0, f"uv build failed: {build_res.stderr}\n{build_res.stdout}"

    wheels = list(dist_dir.glob("irh-*.whl"))
    assert len(wheels) == 1, f"Expected 1 wheel in {dist_dir}, found {wheels}"
    wheel_path = wheels[0]
    with zipfile.ZipFile(wheel_path, "r") as zf:
        wheel_names = set(zf.namelist())
    for asset in (
        "irh/resources/webui/index.html",
        "irh/resources/webui/styles.css",
        "irh/resources/webui/api.js",
        "irh/resources/webui/app.js",
    ):
        assert asset in wheel_names, f"Missing packaged WebUI asset in wheel: {asset}"

    # 2. Create isolated venv outside repo
    venv_dir = tmp_path / "isolated_venv"
    create_venv_res = subprocess.run(
        [uv_path, "venv", str(venv_dir)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    assert create_venv_res.returncode == 0, f"venv creation failed: {create_venv_res.stderr}"

    venv_python = venv_dir / "bin" / "python"
    venv_irh = venv_dir / "bin" / "irh"

    # 3. Install wheel into isolated venv using cached wheels offline
    install_res = subprocess.run(
        [
            uv_path,
            "pip",
            "install",
            "--python",
            str(venv_python),
            str(wheel_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    assert install_res.returncode == 0, (
        f"uv pip install failed: {install_res.stderr}\n{install_res.stdout}"
    )

    # 4. In a directory completely outside the repository, run irh init and irh doctor
    external_ws = tmp_path / "outside_workspace"
    external_run_dir = tmp_path / "cwd_outside"
    external_run_dir.mkdir(parents=True, exist_ok=True)

    # Ensure no alembic.ini or repo files exist in external_run_dir
    assert not (external_run_dir / "alembic.ini").exists()

    init_res = subprocess.run(
        [str(venv_irh), "init", str(external_ws), "--topic", "semiconductors-chips-memory"],
        cwd=str(external_run_dir),
        capture_output=True,
        text=True,
        timeout=20.0,
    )
    assert init_res.returncode == ExitCode.SUCCESS, f"irh init failed: {init_res.stderr}"

    doctor_res = subprocess.run(
        [str(venv_irh), "--workspace", str(external_ws), "--json", "doctor"],
        cwd=str(external_run_dir),
        capture_output=True,
        text=True,
        timeout=20.0,
    )
    assert doctor_res.returncode == ExitCode.SUCCESS, f"irh doctor failed: {doctor_res.stderr}"

    doctor_data = json.loads(doctor_res.stdout)
    assert doctor_data["status"] == "ok"
    assert doctor_data["checks"]["workspace"]["valid"] is True
    assert doctor_data["checks"]["sqlite"]["foreign_keys"] is True
    assert doctor_data["checks"]["workspace"]["migration"]["synced"] is True
    assert (
        doctor_data["checks"]["workspace"]["migration"]["current"] == "0007_source_request_budget"
    )
    assert doctor_data["checks"]["workspace"]["migration"]["head"] == "0007_source_request_budget"
