"""Step 5 of the AI review pipeline: cache the review and post it on the PR.

Cache:   a review is stored under .git/ai-review/<sha>-<key>.json. Inside
         .git it is never committed and belongs to this clone only. The key
         covers the model and this pipeline's version, so a new model or a
         changed prompt reviews again, while a re-run of the same commit
         costs nothing.
Post:    one comment per PR, found again by a hidden marker. Running twice
         edits that comment instead of adding a second one.

Usage:   python tools/ai_review/publish.py SHA            dry run: print the comment
         python tools/ai_review/publish.py SHA --post     post it on the PR
         python tools/ai_review/publish.py SHA --fresh    ignore the cache
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from collect_diff import NO_WINDOW, REPO_ROOT, git
from prepare_review import USE_RAG
from review import MODEL, review

PIPELINE_VERSION = "1"  # bump when prompts, schema or rules change
MARKER = "<!-- ai-review -->"
ICON = {"critical": "🔴", "major": "🟠", "minor": "🟡", "nit": "⚪"}


def gh(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(["gh", *args], input=stdin, check=True, capture_output=True,
                          text=True, encoding="utf-8", cwd=REPO_ROOT, **NO_WINDOW).stdout


# ---- cache --------------------------------------------------------------

def cache_path(sha: str) -> Path:
    # Everything that changes the review belongs in the key: model, pipeline, RAG.
    settings = f"{MODEL}|{PIPELINE_VERSION}" + ("|rag" if USE_RAG else "")
    key = hashlib.sha256(settings.encode()).hexdigest()[:8]
    folder = Path(REPO_ROOT) / git("rev-parse", "--git-common-dir").strip() / "ai-review"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{sha}-{key}.json"


def cached_review(sha: str, fresh: bool) -> dict:
    path = cache_path(sha)
    if path.exists() and not fresh:
        print(f"cache hit: {path.name}", file=sys.stderr)
        return json.loads(path.read_text(encoding="utf-8"))
    result = review(sha)
    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


# ---- finding the PR -----------------------------------------------------

def repo_name() -> str:
    return gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()


def pr_for_commit(repo: str, sha: str) -> int | None:
    """The PR whose merge produced this commit.

    GitHub lists every PR that *contains* a commit, open ones too (on #48's
    commit it also returned #47 and #49), so match the merge commit exactly.
    """
    pulls = json.loads(gh("api", f"repos/{repo}/commits/{sha}/pulls"))
    for pr in pulls:
        if pr.get("merge_commit_sha") == sha and pr.get("merged_at"):
            return pr["number"]
    return None


# ---- the comment --------------------------------------------------------

def cell(text: str) -> str:
    """Model text goes into table cells: a "|" or newline would break the table."""
    return text.replace("|", "\\|").replace("\n", " ")


def render(r: dict, repo: str) -> str:
    def link(path: str, line: int) -> str:
        return f"[`{path}:{line}`](https://github.com/{repo}/blob/{r['head']}/{path}#L{line})"

    out = [MARKER, "## 🤖 Local AI review", "",
           f"> These are suggestions from a local model ({r['model']}), not a verdict. "
           "Check each one before acting on it.", "",
           f"**Risk: {r['risk']}**. {r['summary']}", ""]

    issues = r["issues"]
    if issues:
        top = [issues[n] for n in r["top_issues"]] or issues[:5]
        out += ["### Look at these first", "", "| | Where | Issue |", "|---|---|---|"]
        out += [f"| {ICON[i['severity']]} {i['severity']} | {link(i['path'], i['line'])} | "
                f"{cell(i['title'])} |" for i in top]
        out += ["", f"<details><summary>All issues ({len(issues)})</summary>", ""]
        for i in issues:
            also = f" (also lines {', '.join(map(str, i['also_at']))})" if i.get("also_at") else ""
            out.append(f"- {ICON[i['severity']]} **{i['title']}**, {i['category']}, "
                       f"{link(i['path'], i['line'])}{also}  ")
            out.append(f"  {i['explanation']}")
            if i.get("suggestion"):
                out.append(f"  *Suggestion:* {i['suggestion']}")
        out += ["", "</details>", ""]

    if r["analyser_findings"]:
        verdicts = {(a["path"], a["rule"], a["line"]): a for a in r["analyser_findings_assessed"]}
        out += [f"<details><summary>Analyser findings on changed lines "
                f"({len(r['analyser_findings'])})</summary>", "",
                "| Tool | Rule | Where | Message | Model's view |", "|---|---|---|---|---|"]
        for f in r["analyser_findings"]:
            v = verdicts.get((f["path"], f["rule"], f["line"]))
            view = cell(f"{v['verdict']}: {v['reason']}") if v else ""
            out.append(f"| {f['tool']} | {f['rule']} | {link(f['path'], f['line'])} | "
                       f"{cell(f['message'])} | {view} |")
        out += ["", "</details>", ""]

    if r["not_reviewed"]:
        out += ["**Not reviewed** (too big, or the model failed): "
                + ", ".join(f"`{n}`" for n in r["not_reviewed"]), ""]
    if r["skipped"]:
        out += [f"<sub>Skipped {len(r['skipped'])} files that are not code, generated "
                f"or binary.</sub>  "]
    out.append(f"<sub>Commit {r['head'][:7]} · ruff + bandit + {r['model']} · "
               f"pipeline v{PIPELINE_VERSION}</sub>")
    return "\n".join(out)


def post(repo: str, pr: int, body: str) -> str:
    """Create the comment, or edit ours if it is already there."""
    comments = json.loads(gh("api", "--paginate", f"repos/{repo}/issues/{pr}/comments"))
    mine = next((c for c in comments if c["body"].startswith(MARKER)), None)
    payload = json.dumps({"body": body})
    if mine:
        out = gh("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{mine['id']}",
                 "--input", "-", stdin=payload)
    else:
        out = gh("api", "-X", "POST", f"repos/{repo}/issues/{pr}/comments",
                 "--input", "-", stdin=payload)
    return json.loads(out)["html_url"]


def publish(sha: str, do_post: bool, fresh: bool = False) -> str | None:
    sha = git("rev-parse", sha).strip()
    repo = repo_name()
    pr = pr_for_commit(repo, sha)
    if pr is None:
        print(f"{sha[:7]} is not the merge commit of a PR, nothing to do", file=sys.stderr)
        return None
    result = cached_review(sha, fresh)
    if not result["reviewed"] and not result["analyser_findings"]:
        # e.g. a Dependabot bump of requirements.txt: no code, so a comment
        # saying "no problems" would only be noise on the PR.
        print(f"PR #{pr}: no code changed, no comment", file=sys.stderr)
        return None
    body = render(result, repo)
    if not do_post:
        print(f"--- dry run: comment for PR #{pr} ---\n{body}")
        return None
    url = post(repo, pr, body)
    print(f"posted: {url}", file=sys.stderr)
    return url


if __name__ == "__main__":
    # A redirected Windows console defaults to cp1252, which has no emoji.
    sys.stdout.reconfigure(encoding="utf-8")
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    publish(args[0] if args else "HEAD", "--post" in sys.argv, "--fresh" in sys.argv)
