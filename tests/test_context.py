"""The compact project map used in the prompts and shown in the UI."""

from dap.master.core import context, integrator


def test_the_map_lists_functions_routes_and_classes(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path)
    folder = tmp_path / "p1"
    (folder / "backend").mkdir(parents=True)
    (folder / "backend" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n\n"
        "@app.get('/api/tools')\n"
        "def list_tools(search: str | None = None) -> list:\n"
        "    return []\n\n"
        "class Helper:\n"
        "    def run(self, value: int) -> str:\n"
        "        return ''\n", encoding="utf-8")
    text = context.repo_map("p1")
    assert "backend/main.py:" in text
    assert "def list_tools(search: str | None=None) -> list" in text
    assert "/api/tools" in text
    assert "class Helper" in text


def test_the_map_is_cut_to_fit_the_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path)
    folder = tmp_path / "p2"
    folder.mkdir()
    (folder / "big.py").write_text("\n".join(f"def f{i}(a, b, c):\n    return a" for i in range(2000)),
                                  encoding="utf-8")
    text = context.repo_map("p2")
    assert len(text) <= context.MAX_CHARS + 60
    assert text.endswith("(the map is cut to fit the prompt)")


def test_a_missing_workspace_has_an_empty_map(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path)
    assert context.repo_map("nothing") == ""
