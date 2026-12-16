"""The master runs the fixed test suite of a generated application itself.

The testing task is no longer sent to a worker: tests/test_app.py ships with the
template (written once, never by a model) and fits every application because it
reads the application's own OpenAPI schema. Running it takes seconds, so the
master does it locally in the project folder.
"""

import subprocess
import sys

from dap.master.core.integrator import project_dir

TEST_TIMEOUT_SEC = 180


def run_tests(project_id: str) -> str:
    """Run pytest in the application folder; a one-line summary comes back.

    "3 passed" or "2 failed, 5 passed"; on an error (pytest could not run at
    all) the answer starts with "error:" so the caller can log it. A failing
    test never fails the task: the file is fixed, the application is what the
    acceptance check judges.
    """
    folder = project_dir(project_id)
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests/test_app.py", "--no-header",
             "-p", "no:cacheprovider"],
            cwd=folder, capture_output=True, text=True, timeout=TEST_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return "error: the test run did not finish in 180 s"
    except OSError as exc:
        return f"error: {exc}"
    tail = (done.stdout or done.stderr or "").strip().splitlines()
    summary = tail[-1] if tail else ""
    for line in tail:  # the pytest summary line, e.g. "3 passed, 1 warning in 0.4s"
        if " passed" in line or " failed" in line or " error" in line:
            summary = line
            break
    return summary.split(" in ")[0].strip() or "no test summary"