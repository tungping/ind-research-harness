"""Pure launchd/systemd user-service template rendering for W5."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from irh.resources import TEMPLATES_DIR


class ServicePlatform(StrEnum):
    LAUNCHD = "launchd"
    SYSTEMD = "systemd"


def render_service_template(platform: ServicePlatform | str) -> str:
    """Return a portable template with explicit replacement placeholders."""
    selected = ServicePlatform(platform)
    filename = f"irh-automation.{selected.value}.tmpl"
    path = TEMPLATES_DIR / "automation" / filename
    if not path.is_file():
        raise FileNotFoundError(f"Bundled service template is missing: {path.name}")
    return path.read_text(encoding="utf-8")


def write_service_template(platform: ServicePlatform | str, out: Path) -> Path:
    """Write only the requested template; do not install or start a service."""
    content = render_service_template(platform)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    return out
