"""The context digest: a short summary of the names earlier tasks fixed.

Owner: Hamza - Sprint 5 (architecture review, item "digest"; idea from Aider's
repo map, sized for small local models).

    build(files, full_paths) -> str

The master computes it from the completed files of a task's dependency chain and
puts it in DapTaskPayload.context_digest. The worker's prompt shows the digest
instead of dumping every transitive dependency file; the files of the DIRECT
dependencies (the ones whose exact code the model must match) still travel in
full - their paths are named in the digest's last line, which the worker reads.

Why both: contract section 12.2 says a task "reads column and field names from
the files instead of guessing" - the direct file keeps that exactness, while the
transitive ones (usually the whole chain) shrink to a few lines.
"""

import re

from dap.shared.schemas import DIGEST_FULL_PREFIX, GeneratedFile

# The marker line the worker's prompt builder parses (schemas.DIGEST_FULL_PREFIX).
FULL_LINE = DIGEST_FULL_PREFIX + "{paths}"

_CREATE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\(([^;]+?)\)", re.IGNORECASE | re.DOTALL)
_DEF = re.compile(r"^def\s+(\w+)\s*\(([^)]*)\)", re.MULTILINE)
_ROUTE = re.compile(r"@app\.(get|post|put|patch|delete)\(\s*[\"']([^\"']+)[\"']")
_MODEL_FIELDS = re.compile(
    r"class\s+(\w+)\s*\(.*BaseModel.*\)\s*:(.*?)^(?:class\s|@app\.|def\s|\Z)",
    re.DOTALL | re.MULTILINE)
_FIELD = re.compile(r"^\s{4}(\w+)\s*:", re.MULTILINE)
_ELEMENT_ID = re.compile(r"""\bid\s*=\s*["']([\w-]+)["']""")


def _database(source: str) -> list[str]:
    lines = []
    skip = {"primary", "foreign", "unique", "check", "constraint", "key"}
    for name, body in _CREATE_TABLE.findall(source):
        columns = [part.strip().split()[0] for part in body.split(",")
                   if part.strip() and part.strip().split()[0].lower() not in skip]
        lines.append(f"- table {name}({', '.join(columns)})")
    functions = [f"{n}({p})" for n, p in _DEF.findall(source)
                 if not n.startswith("_") and n != "init_db"]
    if functions:
        lines.append("- functions: " + ", ".join(functions))
    return lines


def _backend(source: str) -> list[str]:
    lines = [f"- {method.upper()} {path}" for method, path in _ROUTE.findall(source)]
    for name, body in _MODEL_FIELDS.findall(source):
        fields = _FIELD.findall(body)
        if fields:
            lines.append(f"- body {name}: {', '.join(fields)}")
    return lines


def _frontend(source: str) -> list[str]:
    ids = sorted(set(_ELEMENT_ID.findall(source)))
    calls = sorted({path for _, path in _ROUTE.findall(source)})
    return ([f"- element ids: {', '.join(ids)}"] if ids else []) \
        + ([f"- calls: {', '.join(calls)}"] if calls else [])


_READERS = (("backend/database.py", _database), ("backend/main.py", _backend),
            ("frontend/index.html", _frontend))


def build(files: list[GeneratedFile], full_paths: list[str]) -> str:
    """The digest of `files` (the transitive dependencies) + the marker line for
    `full_paths` (the direct dependencies that still travel in full)."""
    by_path = {file.path: file.content for file in files}
    lines: list[str] = []
    for path, reader in _READERS:
        content = by_path.get(path)
        if content:
            lines.extend(reader(content))
    if not lines:
        return ""
    header = ("Context summary of the earlier tasks (their full files are not "
              "attached; use exactly these names):")
    marker = FULL_LINE.format(paths=", ".join(sorted(full_paths))) if full_paths else ""
    return "\n".join([header, *lines, marker] if marker else [header, *lines])