"""The optional feature packs: registry, ready files and per-area instructions."""

import pytest

from dap.master.core import features


def test_the_registry_lists_the_packs():
    items = features.registry()
    ids = {item["id"] for item in items}
    assert {"auth", "roles", "csv_export", "audit_log", "dark_mode", "toasts"} <= ids
    auth = next(item for item in items if item["id"] == "auth")
    assert auth["title"] and auth["description"]
    assert auth["requires"] == []


def test_unknown_and_dependent_features_are_validated():
    with pytest.raises(ValueError, match="unknown features"):
        features.names(["nope"])
    with pytest.raises(ValueError, match="needs 'auth'"):
        features.names(["roles"])
    assert features.names(["roles", "auth"]) == ["auth", "roles"]


def test_pack_files_are_ready_modules():
    files = {file.path: file.content for file in features.pack_files(["auth", "csv_export"])}
    assert "backend/auth.py" in files
    assert "frontend/login.html" in files
    assert "backend/export.py" in files
    compile(files["backend/auth.py"], "backend/auth.py", "exec")  # a real module


def test_instructions_are_per_area():
    assert "include_router(auth.router)" in features.instructions(["auth"], "backend")
    assert "init_auth" in features.instructions(["auth"], "backend")
    assert features.instructions(["auth"], "database") == ""
    assert features.instructions([], "backend") == ""
    assert features.instructions(["dark_mode"], "backend") == ""  # no backend part
