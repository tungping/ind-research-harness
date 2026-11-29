"""Workspace initialization and inspection use cases."""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path
from typing import Any

from irh.contracts.workspace import WorkspaceConfig
from irh.domain.common import IdFactory, WorkspaceMode
from irh.domain.domain_pack import DomainPackError, load_domain_pack, normalize_domain_id
from irh.ports.clock import Clock, SystemClock
from irh.resources import DEFAULTS_DIR, DOMAINS_DIR


class WorkspaceInitError(Exception):
    """Raised when workspace initialization fails."""

    pass


def init_workspace(
    path: Path,
    mode: WorkspaceMode = WorkspaceMode.OFFLINE,
    topic_id: str | None = None,
    policy_name: str | None = None,
    domain: str | None = None,
    clock: Clock | None = None,
) -> WorkspaceConfig:
    """Initialize a new workspace directory."""
    if clock is None:
        clock = SystemClock()

    effective_topic = topic_id or "semiconductors-chips-memory"
    effective_policy = policy_name or "mvp-0.1-offline"
    try:
        effective_domain = normalize_domain_id(domain or "semiconductor")
        pack = load_domain_pack(effective_domain)
    except DomainPackError as exc:
        raise WorkspaceInitError(str(exc)) from exc
    if path.exists() and any(path.iterdir()):
        raise WorkspaceInitError(
            f"Target directory '{path}' exists and is not empty. Cannot overwrite."
        )

    default_policy_src = DEFAULTS_DIR / "policy_mvp_0_1_offline.toml"
    default_topic_src = DEFAULTS_DIR / "topic_semiconductors_chips_memory.toml"
    policy_content = ""
    if default_policy_src.exists():
        policy_content = default_policy_src.read_text(encoding="utf-8")
        policy_data = tomllib.loads(policy_content)
        template_policy_name = policy_data.get("policy_name")
        if isinstance(template_policy_name, str):
            template_assignment = f'policy_name = "{template_policy_name}"'
            if policy_content.count(template_assignment) != 1:
                raise WorkspaceInitError(
                    "Default policy template must contain exactly one policy_name assignment."
                )
            policy_content = policy_content.replace(
                template_assignment, f'policy_name = "{effective_policy}"', 1
            )

    path.mkdir(parents=True, exist_ok=True)

    # Required directory structure
    (path / "artifacts" / "sha256").mkdir(parents=True, exist_ok=True)
    (path / "inbox").mkdir(parents=True, exist_ok=True)
    (path / "exchanges").mkdir(parents=True, exist_ok=True)
    (path / "reports").mkdir(parents=True, exist_ok=True)
    (path / "logs").mkdir(parents=True, exist_ok=True)
    (path / "outbox" / "events").mkdir(parents=True, exist_ok=True)
    (path / "config").mkdir(parents=True, exist_ok=True)

    # Copy defaults into config
    if default_policy_src.exists():
        (path / "config" / "policy.toml").write_text(policy_content, encoding="utf-8")
    if default_topic_src.exists():
        shutil.copy2(default_topic_src, path / "config" / "topic.toml")
    domain_pack_src = DOMAINS_DIR / f"{pack.domain_id}.toml"
    if domain_pack_src.is_file():
        shutil.copy2(domain_pack_src, path / "config" / "domain.toml")

    config = WorkspaceConfig(
        workspace_id=IdFactory.make_id(mode, seed=f"ws-{path.name}"),
        mode=mode,
        created_at=clock.now_iso(),
        version="0.1.0",
        topic_id=effective_topic,
        domain=pack.domain_id,
        policy_name=effective_policy,
        state_version=0,
    )

    # Initialize SQLite database
    db_file = path / "state.sqlite3"
    import hashlib

    from irh.infrastructure.persistence.database import (
        create_sqlite_engine,
        get_session_factory,
        init_db,
    )
    from irh.infrastructure.persistence.models import PolicyVersionModel, WorkspaceMetaModel

    engine = create_sqlite_engine(db_file)
    init_db(engine)
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        meta_row = WorkspaceMetaModel(
            workspace_id=config.workspace_id,
            mode=config.mode.value,
            state_version=0,
            active_policy_id=config.policy_name,
        )
        session.add(meta_row)
        if policy_content:
            p_hash = hashlib.sha256(policy_content.encode("utf-8")).hexdigest()
            policy_row = PolicyVersionModel(
                policy_id=config.policy_name,
                version="1.0",
                canonical_hash=p_hash,
                payload_json=policy_content,
            )
            session.add(policy_row)
        session.commit()
    engine.dispose()

    toml_content = (
        f'workspace_id = "{config.workspace_id}"\n'
        f'mode = "{config.mode.value}"\n'
        f'created_at = "{config.created_at}"\n'
        f'version = "{config.version}"\n'
        f'topic_id = "{config.topic_id}"\n'
        f'domain = "{config.domain}"\n'
        f'policy_name = "{config.policy_name}"\n'
        f"state_version = {config.state_version}\n"
    )
    (path / "workspace.toml").write_text(toml_content, encoding="utf-8")

    return config


def load_workspace_config(path: Path) -> WorkspaceConfig:
    """Load and validate workspace.toml from given path."""
    toml_path = path / "workspace.toml"
    if not toml_path.exists():
        raise FileNotFoundError(f"No workspace.toml found in '{path}'")

    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    return WorkspaceConfig.model_validate(data)


def check_workspace(path: Path) -> dict[str, Any]:
    """Inspect workspace integrity and structure."""
    if not path.exists():
        return {"exists": False, "valid": False, "error": f"Path '{path}' does not exist"}

    toml_path = path / "workspace.toml"
    if not toml_path.exists():
        return {"exists": True, "valid": False, "error": f"Missing workspace.toml in '{path}'"}

    try:
        config = load_workspace_config(path)
    except Exception as exc:
        return {"exists": True, "valid": False, "error": f"Invalid workspace.toml: {exc}"}

    required_dirs = ["artifacts", "inbox", "exchanges", "reports", "logs", "outbox"]
    missing_dirs = [d for d in required_dirs if not (path / d).is_dir()]

    db_file = path / "state.sqlite3"
    db_ok = db_file.is_file()
    live_state_version = config.state_version

    if db_ok:
        from irh.infrastructure.persistence.database import (
            create_sqlite_engine,
            get_current_revision,
            get_head_revision,
            get_session_factory,
        )
        from irh.infrastructure.persistence.models import WorkspaceMetaModel

        engine = create_sqlite_engine(db_file)
        session_factory = get_session_factory(engine)
        curr_rev = None
        head_rev = None
        try:
            curr_rev = get_current_revision(engine=engine)
            head_rev = get_head_revision()
            if head_rev and curr_rev != head_rev:
                db_ok = False
                return {
                    "exists": True,
                    "valid": False,
                    "error": f"Database migration revision mismatch: current={curr_rev}, head={head_rev}",
                }
            with session_factory() as session:
                meta = session.get(WorkspaceMetaModel, config.workspace_id)
                if meta is not None:
                    live_state_version = meta.state_version
        except Exception as exc:
            db_ok = False
            return {
                "exists": True,
                "valid": False,
                "error": f"Database check failed: {exc}",
            }
        finally:
            engine.dispose()
    else:
        return {
            "exists": True,
            "valid": False,
            "error": "Missing state.sqlite3 database",
        }

    cfg_dict = config.model_dump()
    cfg_dict["state_version"] = live_state_version

    return {
        "exists": True,
        "valid": len(missing_dirs) == 0 and db_ok,
        "config": cfg_dict,
        "missing_dirs": missing_dirs,
    }
