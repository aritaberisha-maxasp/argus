"""Only the hand over may reach Wise, and nothing in the payment code can pay (#46, #50, NF-04).

The pool and the run calendar only read, the run (#47), the transfers (#48) and the summary
(#49) only prepare. The hand over (#50) is the one module that calls Wise, through the Wise
client and its allowlist, which refuses every call that funds or releases. The daily step
only passes that client on. This test reads the source of every module in ``argus.payments``
and fails when any other one imports the Wise client or an HTTP library, and when one of them
imports an HTTP library itself, so a later change that adds a call to Wise has to change this
test on purpose.
"""

import ast
from pathlib import Path

import pytest

import argus.payments

PACKAGE = Path(argus.payments.__file__).parent
FORBIDDEN = ("argus.wise", "httpx", "requests", "urllib")
HTTP = ("httpx", "requests", "urllib")
# The hand over calls Wise; the daily step passes the client to it (#50).
MAY_USE_WISE = {"handover.py", "daily.py"}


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
        "handover.py",
    }
    for path in modules:
        forbidden = HTTP if path.name in MAY_USE_WISE else FORBIDDEN
        reaching = {
            name
            for name in imported_names(path)
            if any(name == f or name.startswith(f + ".") for f in forbidden)
        }
        assert not reaching, f"{path.name} imports {sorted(reaching)}"
