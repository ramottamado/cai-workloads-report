"""Pre-commit check: refuse staged lines that look like personal data.

Checks only the lines a commit adds (the staged diff), so existing content doesn't block unrelated commits.

- IPv4 addresses, except loopback, 0.0.0.0 and the documentation ranges (192.0.2.0/24, 198.51.100.0/24,
  203.0.113.0/24). Use those in fixtures.
- Email addresses, except at example.com/.org/.net.
- Every term in the local denylist, `.git/info/pii-denylist` (one per line, `#` comments, matched as a whole
  word, case ignored). It holds real usernames, names, hosts and the like. It lives under `.git/`, so it is never
  committed: a tracked list of real names would leak what it guards.

A line that contains the marker `pii-ok` is skipped. Run by `.githooks/pre-commit`; standard library only.
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

SKIP_MARKER = "pii-ok"
SKIP_PATHS = ("uv.lock", "src/workloads_report/static/vendor/", "deploy/apps.manual.json")
ALLOWED_NETS = tuple(
    ipaddress.ip_network(n) for n in ("127.0.0.0/8", "0.0.0.0/32", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)
ALLOWED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net")

IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")


@dataclass(frozen=True)
class Finding:
    path: str
    line_no: int
    reason: str

    def __str__(self) -> str:
        # The matched text is left out on purpose: the output may end up in logs or a chat.
        return f"{self.path}:{self.line_no}: {self.reason}"


def load_denylist(path: Path) -> list[str]:
    if not path.is_file():
        return []
    terms = (line.split("#", 1)[0].strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [t for t in terms if t]


def denylist_pattern(terms: Iterable[str]) -> re.Pattern[str] | None:
    terms = sorted(set(terms), key=len, reverse=True)
    if not terms:
        return None
    return re.compile(r"(?<![\w])(?:" + "|".join(map(re.escape, terms)) + r")(?![\w])", re.IGNORECASE)


def is_allowed_ip(text: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return True  # 999.1.2.3 and the like: not an address
    return any(ip in net for net in ALLOWED_NETS)


def check_line(line: str, deny: re.Pattern[str] | None) -> list[str]:
    if SKIP_MARKER in line:
        return []
    reasons: list[str] = []
    if any(not is_allowed_ip(m.group(0)) for m in IPV4_RE.finditer(line)):
        reasons.append("IPv4 address outside the loopback/documentation ranges")
    if any(m.group(1).lower() not in ALLOWED_EMAIL_DOMAINS for m in EMAIL_RE.finditer(line)):
        reasons.append("email address outside example.com/.org/.net")
    if deny is not None and deny.search(line):
        reasons.append("term from .git/info/pii-denylist")
    return reasons


def added_lines(diff: str) -> Iterator[tuple[str, int, str]]:
    """(path, line number, text) for every added line of a `git diff -U0` output."""
    path: str | None = None
    line_no = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:]
            path = None if target == "/dev/null" else target.removeprefix("b/")
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            line_no = int(m.group(1)) if m else 0
        elif raw.startswith("+") and path is not None:
            yield path, line_no, raw[1:]
            line_no += 1


def check_diff(diff: str, deny: re.Pattern[str] | None) -> list[Finding]:
    findings: list[Finding] = []
    for path, line_no, text in added_lines(diff):
        if path.startswith(SKIP_PATHS):
            continue
        findings.extend(Finding(path, line_no, r) for r in check_line(text, deny))
    return findings


def main() -> int:
    git_dir = Path(
        subprocess.run(
            ["git", "rev-parse", "--git-common-dir"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    denylist_file = git_dir / "info" / "pii-denylist"
    deny = denylist_pattern(load_denylist(denylist_file))
    if deny is None:
        print(f"check_pii: no denylist at {denylist_file}; checking patterns only", file=sys.stderr)
    diff = subprocess.run(
        ["git", "diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=ACMR"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    findings = check_diff(diff, deny)
    for f in findings:
        print(f"check_pii: {f}", file=sys.stderr)
    if findings:
        print(
            "check_pii: possible personal data in staged lines. Replace it with fakes (alice, 192.0.2.x, "
            f"bob@example.com), or mark a line that is fine with '{SKIP_MARKER}'.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
