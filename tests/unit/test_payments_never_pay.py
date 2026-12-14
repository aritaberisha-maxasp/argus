"""Nothing in the payment run code may pay or call Wise yet (#46, NF-04).

The pool and the run calendar only read, and the run (#47) only prepares. This test reads the
source of every module in ``argus.payments`` and fails when one imports the Wise client or an
HTTP library, so a later change that adds a call to Wise has to change this test on purpose.
"""

import ast
from pathlib import Path

import pytest

import argus.payments

PACKAGE = Path(argus.payments.__file__).parent
FORBIDDEN = ("argus.wise", "httpx", "requests", "urllib")


def imported_names(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.req("NF-04")
def test_no_payment_module_reaches_wise() -> None:
    modules = sorted(PACKAGE.glob("*.py"))
    assert {p.name for p in modules} >= {
        "pool.py",
        "run_calendar.py",
        "run.py",
        "choices.py",
        "notices.py",
        "transfers.py",
        "summary.py",
    }
    for path in modules:
        reaching = {
            name
            for name in imported_names(path)
            if any(name == f or name.startswith(f + ".") for f in FORBIDDEN)
        }
        assert not reaching, f"{path.name} imports {sorted(reaching)}"
