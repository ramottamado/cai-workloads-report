"""Tests for scripts/check_pii.py (the pre-commit personal-data check). Fake data only."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_path = Path(__file__).resolve().parent.parent / "scripts" / "check_pii.py"
_spec = importlib.util.spec_from_file_location("check_pii", _path)
assert _spec is not None and _spec.loader is not None
check_pii = importlib.util.module_from_spec(_spec)
sys.modules["check_pii"] = check_pii
_spec.loader.exec_module(check_pii)

DENY = check_pii.denylist_pattern(["zorblax", "qa.corp-host"])


def reasons(line: str) -> list[str]:
    return check_pii.check_line(line, DENY)


def test_allowed_addresses_pass() -> None:
    assert reasons('"ipaddr": "::ffff:192.0.2.10"') == []
    assert reasons("serving on http://127.0.0.1:8100") == []
    assert reasons("203.0.113.5:4433 and 198.51.100.7") == []
    assert reasons("mail bob@example.com or eve@EXAMPLE.org") == []


def test_real_looking_addresses_fail() -> None:
    assert reasons("ipaddr 10.42.0.17:51234")  # pii-ok
    assert reasons("from 8.8.8.8")  # pii-ok
    assert reasons("contact jane.doe@corp.test")  # pii-ok


def test_versions_and_non_addresses_pass() -> None:
    assert reasons("chart.js 4.6.3, bootstrap 5.3.9") == []
    assert reasons("999.1.2.3") == []
    assert reasons("1.2.3.4.5") == []


def test_denylist_whole_word_case_insensitive() -> None:
    assert reasons("username: Zorblax")
    assert reasons("host qa.corp-host:5432")
    assert reasons("zorblaxian") == []
    assert check_pii.check_line("username: zorblax", None) == []


def test_skip_marker() -> None:
    assert reasons("from 8.8.8.8  # pii-ok") == []


def test_load_denylist(tmp_path: Path) -> None:
    f = tmp_path / "pii-denylist"
    f.write_text("# real names\nzorblax  # a user\n\n  qa.corp-host\n", encoding="utf-8")
    assert check_pii.load_denylist(f) == ["zorblax", "qa.corp-host"]
    assert check_pii.load_denylist(tmp_path / "missing") == []
    assert check_pii.denylist_pattern([]) is None


DIFF = """\
diff --git a/tests/x.py b/tests/x.py
--- a/tests/x.py
+++ b/tests/x.py
@@ -3,0 +4,2 @@
+ok = "192.0.2.1"
+bad = "zorblax"
diff --git a/uv.lock b/uv.lock
--- a/uv.lock
+++ b/uv.lock
@@ -1,0 +2 @@
+zorblax 8.8.8.8  # pii-ok
diff --git a/gone.py b/gone.py
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-zorblax
"""


def test_check_diff_reports_added_lines_only() -> None:
    findings = check_pii.check_diff(DIFF, DENY)
    assert [str(f) for f in findings] == ["tests/x.py:5: term from .git/info/pii-denylist"]
