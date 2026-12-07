# Local AI review of merged PRs

When a PR is merged into `develop`, this reviews the merge commit with static
analysers and a local LLM (Ollama), then comments on the PR. Nothing leaves
this PC except the comment.

```
poller.py        every 5 min: any PR merged into develop since last time?
  publish.py     cache by commit, find the PR, post or update one comment
    review.py    one Ollama request per chunk (JSON schema), validate, summarise
      prepare_review.py   cut the change into requests that fit num_ctx
        run_analysers.py  ruff + bandit in an offline Docker container
          collect_diff.py merge commit vs its first parent, changed lines
```

## Needs

- Python 3.12+ (standard library only)
- Docker Desktop running
- Ollama with `qwen2.5-coder:14b` (`ollama pull qwen2.5-coder:14b`)
- `gh` logged in with access to the repo

Settings: `OLLAMA_URL` (default `http://localhost:11434`) and
`AI_REVIEW_MODEL` (default `qwen2.5-coder:14b`).

## Try it

```powershell
python tools/ai_review/publish.py 78a18e7            # dry run: print the comment
python tools/ai_review/publish.py 78a18e7 --post     # post it on the PR
python tools/ai_review/poller.py --once --dry-run --since 2026-10-23T00:00:00Z
```

## Run it automatically (Windows Task Scheduler)

Every 5 minutes while you are logged in, without a console window:

```powershell
schtasks /Create /TN "AI PR review" /SC MINUTE /MO 5 /F /TR "\"$((Get-Command python).Source -replace 'python.exe','pythonw.exe')\" \"$PWD\tools\ai_review\poller.py\" --once"
```

Run it from the repo root. The first run starts from "now": it does not
comment on old PRs. Remove it with `schtasks /Delete /TN "AI PR review" /F`.

State, cache and log live in `.git/ai-review/` (`poller.log` shows each round).
