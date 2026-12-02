"""Built-in resources, templates and defaults."""

from pathlib import Path

RESOURCES_DIR = Path(__file__).parent
DEFAULTS_DIR = RESOURCES_DIR / "defaults"
DOMAINS_DIR = RESOURCES_DIR / "domains"
TEMPLATES_DIR = RESOURCES_DIR / "templates"
PLAYBOOKS_DIR = RESOURCES_DIR / "playbooks"
WEBUI_DIR = RESOURCES_DIR / "webui"
