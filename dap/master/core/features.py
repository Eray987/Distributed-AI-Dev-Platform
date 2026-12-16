"""Optional feature packs of the generated application.

A pack lives in templates/features/<name>/:

    files/...          ready files copied into the project (never written by an agent)
    instructions.md    sections "## database", "## backend", "## frontend", "## testing"

The project chooses its packs when it is created (ProjectCreate.features); the
decomposer appends the instructions of each area to that card, and the integrator
installs the ready files before the first task.

    registry() -> list[dict]              id, title, description, requires (for the UI)
    known(name) -> bool
    pack_files(names) -> list[GeneratedFile]
    instructions(names, area) -> str
    install(project_id) -> list[str]      the files written (missing ones only)
"""

import logging
from pathlib import Path

from dap.shared.schemas import GeneratedFile

logger = logging.getLogger(__name__)

FEATURES_DIR = Path(__file__).resolve().parents[3] / "templates" / "features"

# The packs the UI offers; a pack without its folder is skipped.
PACKS: dict[str, dict] = {
    "auth": {
        "title": "Login and sessions",
        "description": "Ready users/sessions tables, login routes and a login page.",
        "requires": [],
    },
    "roles": {
        "title": "Admin-only deletes",
        "description": "DELETE routes ask for an admin; needs the login pack.",
        "requires": ["auth"],
    },
    "csv_export": {
        "title": "CSV download",
        "description": "One /export.csv route per table and a download link.",
        "requires": [],
    },
    "audit_log": {
        "title": "History of changes",
        "description": "Every create/update/delete is written to a small audit table.",
        "requires": [],
    },
    "dark_mode": {
        "title": "Light / dark switch",
        "description": "A ready theme toggle for the page.",
        "requires": [],
    },
    "toasts": {
        "title": "Toast messages",
        "description": "Small messages at the corner instead of alert().",
        "requires": [],
    },
}


def registry() -> list[dict]:
    """The packs that exist, with their metadata (the UI lists them)."""
    items = []
    for name, meta in PACKS.items():
        folder = FEATURES_DIR / name
        if not (folder / "instructions.md").is_file():
            continue
        items.append({"id": name, **meta})
    return items


def known(name: str) -> bool:
    return any(item["id"] == name for item in registry())


def names(requested: list[str]) -> list[str]:
    """The known packs of a request, in registry order, with their requirements."""
    wanted = set(requested)
    chosen = []
    for item in registry():
        if item["id"] in wanted:
            chosen.append(item["id"])
            for need in item["requires"]:
                if need not in wanted:
                    raise ValueError(f"the feature {item['id']!r} needs {need!r}")
    unknown = wanted - {item["id"] for item in registry()}
    if unknown:
        raise ValueError("unknown features: " + ", ".join(sorted(unknown)))
    return chosen


def pack_files(requested: list[str]) -> list[GeneratedFile]:
    """Every ready file of the chosen packs, path relative to the project root."""
    files: dict[str, GeneratedFile] = {}
    for name in names(requested or []) if requested else []:
        folder = FEATURES_DIR / name / "files"
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                relative = path.relative_to(folder).as_posix()
                files[relative] = GeneratedFile(
                    path=relative, content=path.read_text(encoding="utf-8"))
    return list(files.values())


def _sections(name: str) -> dict[str, str]:
    text = (FEATURES_DIR / name / "instructions.md").read_text(encoding="utf-8")
    sections: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("## "):
            current = line[3:].strip().lower()
            sections[current] = ""
        elif current:
            sections[current] += line + "\n"
    return {key: value.strip() for key, value in sections.items() if value.strip()}


def instructions(requested: list[str], area: str) -> str:
    """The integration text of one card area ('database', 'backend', 'frontend', 'testing')."""
    parts = []
    for name in names(requested or []) if requested else []:
        text = _sections(name).get(area)
        if text:
            parts.append(f"Feature {name}:\n{text}")
    return "\n\n".join(parts)


def install(project_id: str) -> list[str]:
    """Copy the ready files of the project's packs; an existing file is never replaced."""
    from dap.master.core import integrator  # no cycle at import time
    from dap.master.db import repositories

    project = repositories.get_project(project_id)
    if project is None:
        return []
    folder = integrator.prepare(project_id)
    written = []
    for file in pack_files(project.features):
        target = folder / file.path
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8", newline="\n")
        written.append(file.path)
    if written:
        logger.info("Feature files installed in %s: %s", project_id, ", ".join(written))
    return written
