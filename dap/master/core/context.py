"""A compact map of a project's code, for the task prompts and the UI.

The map is one block per Python file: the classes, the functions with their
parameters, and the route decorators. It gives a worker the names it may call
without sending whole files again (a small model loses long prompts).

    repo_map(project_id) -> str
"""

import ast
from pathlib import Path

from dap.master.core import integrator

MAX_CHARS = 6000  # about 1.5k tokens: a map, not the code


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"def {node.name}({ast.unparse(node.args)}){returns}"


def _symbols(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"(does not parse: line {exc.lineno}: {exc.msg})"]
    lines: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                lines.append(f"@{ast.unparse(decorator)}")
            lines.append(_signature(node))
        elif isinstance(node, ast.ClassDef):
            lines.append(f"class {node.name}")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    lines.append("    " + _signature(sub))
    return lines


def repo_map(project_id: str) -> str:
    """The symbols and routes of every Python file of the project, capped."""
    folder = integrator.project_dir(project_id)
    if not folder.is_dir():
        return ""
    parts = []
    for path in sorted(folder.rglob("*.py")):
        relative = path.relative_to(folder).as_posix()
        if ".git" in relative or "__pycache__" in relative:
            continue
        symbols = _symbols(path.read_text(encoding="utf-8", errors="replace"))
        if symbols:
            parts.append(f"{relative}:\n" + "\n".join("  " + line for line in symbols))
    text = "\n".join(parts)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n... (the map is cut to fit the prompt)"
    return text
