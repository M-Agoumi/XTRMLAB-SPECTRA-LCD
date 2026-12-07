"""Step 2 of the AI review pipeline: run the analysers on what a PR changed.

1. Export the merged commit's files (git archive) to a temporary folder,
   so the analysers see exactly that commit, not your working copy.
2. Run ruff (bugs, lint) and bandit (security) in the container, offline.
3. Turn both tools' JSON into one simple shape and keep only findings that
   sit on lines the PR added. Old warnings are not this PR's fault, and
   they would waste the model's context.

Usage:
  python tools/ai_review/collect_diff.py SHA > diff.json
  python tools/ai_review/run_analysers.py diff.json
"""

import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from collect_diff import NO_WINDOW, REPO_ROOT

IMAGE = "ai-review-analysers:1"
DOCKERFILE_DIR = Path(__file__).parent


def build_image() -> None:
    # Docker caches the layers, so after the first build this takes a second.
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, str(DOCKERFILE_DIR)],
                   check=True, capture_output=True, **NO_WINDOW)


def export_commit(sha: str, dest: Path) -> None:
    archive = subprocess.run(["git", "archive", "--format=tar", sha], cwd=REPO_ROOT,
                             check=True, capture_output=True, **NO_WINDOW).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


def run_in_container(src: Path, *command: str) -> str:
    result = subprocess.run(
        ["docker", "run", "--rm", "--network", "none",
         "-v", f"{src}:/src:ro", IMAGE, *command],
        capture_output=True, text=True, encoding="utf-8", **NO_WINDOW,
    )
    # Both tools exit with 1 when they find something; that is not a failure.
    if result.returncode not in (0, 1):
        raise RuntimeError(f"{command[0]} failed: {result.stderr.strip()}")
    return result.stdout


def ruff_findings(src: Path, files: list[str]) -> list[dict]:
    # --isolated: use our rule set, not whatever the repo configures.
    # --no-cache: /src is read-only, so ruff must not try to write its cache.
    # E/F: real errors, W: warnings, B: likely bugs, UP: old idioms.
    # (Security is bandit's job, so ruff's S rules stay off.)
    # E501 (line too long) is ignored: style noise the model need not read.
    out = run_in_container(src, "ruff", "check", "--isolated", "--no-cache", "--exit-zero",
                           "--select", "E,F,W,B,UP", "--ignore", "E501", "--output-format", "json",
                           *files)
    return [{
        "tool": "ruff",
        "rule": item["code"],
        "severity": "error" if item["code"].startswith(("F", "E9")) else "warning",
        "path": item["filename"].removeprefix("/src/"),
        "line": item["location"]["row"],
        "message": item["message"],
    } for item in json.loads(out or "[]")]


def bandit_findings(src: Path, files: list[str]) -> list[dict]:
    # -s B101: skip "assert used", which flags every pytest test.
    out = run_in_container(src, "bandit", "-q", "-s", "B101", "-f", "json", *files)
    severity = {"HIGH": "error", "MEDIUM": "warning", "LOW": "note"}
    return [{
        "tool": "bandit",
        "rule": item["test_id"],
        "severity": severity[item["issue_severity"]],
        "path": item["filename"].removeprefix("/src/").removeprefix("./"),
        "line": item["line_number"],
        "message": item["issue_text"],
    } for item in json.loads(out or "{}").get("results", [])]


def analyse(diff: dict) -> list[dict]:
    # Deleted files have nothing on the new side to analyse.
    changed = {f["path"]: set(f["changed_lines"]) for f in diff["files"] if f["changed_lines"]}
    python_files = [p for p in changed if p.endswith(".py")]
    if not python_files:
        return []

    build_image()
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp)
        export_commit(diff["head"], src)
        findings = ruff_findings(src, python_files) + bandit_findings(src, python_files)

    on_changed_lines = [f for f in findings if f["line"] in changed.get(f["path"], ())]
    order = {"error": 0, "warning": 1, "note": 2}
    return sorted(on_changed_lines, key=lambda f: (order[f["severity"]], f["path"], f["line"]))


def read_json(path: str) -> dict:
    # Windows PowerShell 5.1's ">" writes UTF-16 with a byte-order mark,
    # PowerShell 7 writes UTF-8. Accept both, whichever shell made the file.
    raw = Path(path).read_bytes()
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    return json.loads(raw.decode(encoding))


if __name__ == "__main__":
    report = read_json(sys.argv[1])
    print(json.dumps(analyse(report), indent=2))
