"""Step 7, the experiment: review the same commits with and without RAG.

Prints, for each commit, what each run reported and what RAG added to the
prompt, so you can judge whether retrieval made the review better, worse,
or just longer. Both runs read and fill the normal cache, so a second
comparison of the same commits is instant.

Usage:  python tools/ai_review/compare_rag.py SHA [SHA ...]
"""

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).parent


def run(sha: str, rag: bool) -> dict:
    # A fresh process per setting: USE_RAG is read once, when modules load.
    env = {**os.environ, "AI_REVIEW_RAG": "1" if rag else "0", "PYTHONIOENCODING": "utf-8"}
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import publish; "
            "print(json.dumps(publish.cached_review(publish.git('rev-parse', sys.argv[2]).strip(), False)))")
    out = subprocess.run([sys.executable, "-c", code, str(HERE), sha], env=env,
                         capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(out.stdout)


def show(label: str, r: dict) -> None:
    print(f"  {label}: risk {r['risk']}, {len(r['issues'])} issues")
    for i in r["issues"]:
        print(f"    - {i['severity']:<8} {i['path']}:{i['line']}  {i['title']}")


def retrieved(sha: str) -> list[str]:
    env = {**os.environ, "AI_REVIEW_RAG": "1", "PYTHONIOENCODING": "utf-8"}
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import prepare_review as p; "
            "[print(c['path'], '|', line) for c in p.plan(sys.argv[2])['chunks'] "
            "for line in c['text'].splitlines() if '(similarity ' in line]")
    out = subprocess.run([sys.executable, "-c", code, str(HERE), sha], env=env,
                         capture_output=True, text=True, encoding="utf-8", check=True)
    return out.stdout.splitlines()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    for sha in sys.argv[1:]:
        print(f"\n=== {sha} ===")
        print("  RAG added:")
        for line in retrieved(sha) or ["(nothing above the similarity threshold)"]:
            print(f"    {line}")
        show("without RAG", run(sha, rag=False))
        show("with RAG   ", run(sha, rag=True))
