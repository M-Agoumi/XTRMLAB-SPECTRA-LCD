"""Step 6 of the AI review pipeline: notice merges into develop by itself.

Instead of GitHub pushing an event to us (a webhook or a runner), we ask
GitHub every few minutes: "which PRs into develop were merged since last
time?". Nothing from the internet ever reaches this PC; we only make
outgoing calls with your own gh login.

Each round:
  1. check Ollama and Docker are up; if not, skip the round (try again later)
  2. list recently closed PRs into develop and keep the ones merged after
     the last one we handled
  3. git fetch, so the merge commit exists locally
  4. run publish() on each, oldest first, and save progress after each one

State lives in .git/ai-review/poller.json. A PR that fails is retried on the
next rounds, at most MAX_ATTEMPTS times, so one broken PR can't block the rest.

Usage:
  python tools/ai_review/poller.py --once              one round (for Task Scheduler)
  python tools/ai_review/poller.py                     loop forever, every 5 minutes
  python tools/ai_review/poller.py --once --dry-run    review, print, don't post
  python tools/ai_review/poller.py --since 2026-10-01  also catch older merges
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import subprocess

from collect_diff import NO_WINDOW, git
from publish import cache_path, gh, publish, repo_name
from review import OLLAMA_URL

INTERVAL_SECONDS = 300
MAX_ATTEMPTS = 3
BASE_BRANCH = "develop"


def state_dir() -> Path:
    return cache_path("x").parent  # .git/ai-review, created if missing


def log(message: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {message}"
    print(line, file=sys.stderr)
    with open(state_dir() / "poller.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_state(since: str | None) -> dict:
    path = state_dir() / "poller.json"
    if path.exists():
        state = json.loads(path.read_text(encoding="utf-8"))
        if since:
            state["since"] = since
        return state
    # First run: start from now, unless told otherwise. Otherwise the first
    # round would review (and comment on) every PR ever merged.
    # Written like GitHub's "2026-10-23T20:01:36Z", so plain string comparison
    # sorts them correctly.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"since": since or now, "done": [], "attempts": {}}


def save_state(state: dict) -> None:
    state["done"] = state["done"][-200:]  # enough to never see a PR twice
    (state_dir() / "poller.json").write_text(json.dumps(state, indent=2), encoding="utf-8")


def services_up() -> str | None:
    """Return what is down, or None if everything is ready."""
    try:
        urllib.request.urlopen(f"{OLLAMA_URL}/api/version", timeout=5)
    except OSError:
        return "Ollama is not answering"
    docker = subprocess.run(["docker", "info"], capture_output=True, **NO_WINDOW)
    if docker.returncode != 0:
        return "Docker is not running"
    return None


def merged_since(repo: str, since: str) -> list[dict]:
    """PRs into develop merged after `since`, oldest first.

    Sorting by "updated" puts recent merges first, and a merge always
    updates the PR, so 50 is plenty between two rounds a few minutes apart.
    """
    pulls = json.loads(gh("api", f"repos/{repo}/pulls?state=closed&base={BASE_BRANCH}"
                                 "&sort=updated&direction=desc&per_page=50"))
    merged = [p for p in pulls if p.get("merged_at") and p["merged_at"] > since]
    return sorted(merged, key=lambda p: p["merged_at"])


def one_round(state: dict, dry_run: bool) -> None:
    problem = services_up()
    if problem:
        log(f"skipping this round: {problem}")
        return

    repo = repo_name()
    todo = [p for p in merged_since(repo, state["since"]) if p["merge_commit_sha"] not in state["done"]]
    if not todo:
        return
    git("fetch", "--quiet", "origin", BASE_BRANCH)

    for pr in todo:
        sha, number = pr["merge_commit_sha"], pr["number"]
        tries = state["attempts"].get(sha, 0) + 1
        log(f"PR #{number} ({sha[:7]}): reviewing, attempt {tries}")
        try:
            url = publish(sha, do_post=not dry_run)
            log(f"PR #{number}: {'posted ' + url if url else 'done (dry run)'}")
            ok = True
        except Exception as error:  # keep the poller alive whatever happens
            log(f"PR #{number}: failed: {error}")
            ok = False
            state["attempts"][sha] = tries

        if ok or tries >= MAX_ATTEMPTS:
            if not ok:
                log(f"PR #{number}: giving up after {tries} attempts")
            state["done"].append(sha)
            state["attempts"].pop(sha, None)
            # Only move "since" forward past PRs we are finished with, so a
            # failed one is still in the next round's list.
            if all(p["merge_commit_sha"] in state["done"] for p in todo
                   if p["merged_at"] <= pr["merged_at"]):
                state["since"] = pr["merged_at"]
        if not dry_run:
            save_state(state)


def main() -> None:
    # Under pythonw.exe (no console window) there is no stdout or stderr at
    # all, and the first print would crash. The log file is the output then.
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    since = args[args.index("--since") + 1] if "--since" in args else None
    dry_run, once = "--dry-run" in args, "--once" in args

    # A lock file, so Task Scheduler can't start a second copy while a slow
    # review is still running. A lock older than an hour is from a crash.
    lock = state_dir() / "poller.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 3600:
        log("another poller is running, exiting")
        return
    lock.write_text(str(os.getpid()))
    try:
        state = load_state(since)
        if not dry_run:
            save_state(state)
        while True:
            one_round(state, dry_run)
            if once:
                break
            lock.touch()
            time.sleep(INTERVAL_SECONDS)
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
