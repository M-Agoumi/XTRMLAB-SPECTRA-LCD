"""Step 7 of the AI review pipeline: retrieval by meaning (RAG).

Step 3 already finds related code *exactly*: the functions a changed line
calls. That misses code that is related without being called: a sibling
theme that solved the same problem, a helper doing the same job, a note in
FINDINGS.md about how the hardware behaves. RAG finds those by meaning:

  index   cut the repo (at develop) into pieces: one per function or class,
          one per Markdown section. Turn each into an embedding, a list of
          768 numbers where similar meaning means nearby numbers.
  query   embed the changed lines of a review chunk the same way, and take
          the pieces whose embeddings point in the closest direction
          (cosine similarity).

Embeddings come from Ollama (nomic-embed-text). The index is a JSON file in
.git/ai-review/rag/, and embeddings are cached by the text's hash, so after
a merge only the pieces that changed are embedded again.

Usage:
  python tools/ai_review/rag.py index [REF]          build or update (default origin/develop)
  python tools/ai_review/rag.py search "text" [REF]  try a query by hand
"""

import ast
import hashlib
import json
import math
import re
import sys
import urllib.request
from fnmatch import fnmatch

from collect_diff import git
from publish import cache_path
from review import OLLAMA_URL

EMBED_MODEL = "nomic-embed-text"
# What goes in the index. Tests and the changelog are left out: tests
# repeat the code they test, and the changelog is history, not behaviour.
INCLUDE = ["src/*.py", "scripts/*.py", "app.py", "*.md", "docs/*.md"]
EXCLUDE = ["CHANGELOG.md", "ROADMAP.md", "tests/*", "experiments/*", "*/node_modules/*"]
MAX_PIECE_CHARS = 2400   # one piece = at most ~600 tokens; longer ones are trimmed
MIN_SIMILARITY = 0.55    # below this, "nearest" is not "related"; found by trying


def rag_dir():
    folder = cache_path("x").parent / "rag"
    folder.mkdir(exist_ok=True)
    return folder


# ---- cutting the repo into pieces --------------------------------------

def python_pieces(path: str, source: str) -> list[dict]:
    """One piece per top-level function or class (a class keeps its methods)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    pieces = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            text = "\n".join(lines[node.lineno - 1:node.end_lineno])
            pieces.append({"path": path, "line": node.lineno, "name": node.name, "text": text})
    return pieces


def markdown_pieces(path: str, source: str) -> list[dict]:
    """One piece per section, from one heading to the next."""
    pieces, start, title, buffer = [], 1, path, []
    for n, row in enumerate(source.splitlines() + ["# end"], 1):
        if re.match(r"^#{1,3} ", row):
            if "".join(buffer).strip():
                pieces.append({"path": path, "line": start, "name": title,
                               "text": "\n".join(buffer)})
            start, title, buffer = n, row.lstrip("# ").strip(), []
        buffer.append(row)
    return pieces


def repo_pieces(ref: str) -> list[dict]:
    pieces = []
    for path in git("ls-tree", "-r", "--name-only", ref).splitlines():
        if not any(fnmatch(path, p) for p in INCLUDE) or any(fnmatch(path, p) for p in EXCLUDE):
            continue
        source = git("show", f"{ref}:{path}")
        pieces += python_pieces(path, source) if path.endswith(".py") else markdown_pieces(path, source)
    for p in pieces:
        p["text"] = p["text"][:MAX_PIECE_CHARS]
    return pieces


# ---- embeddings ---------------------------------------------------------

def embed(texts: list[str], kind: str) -> list[list[float]]:
    """nomic-embed-text wants a task prefix: documents and queries are
    embedded slightly differently, which improves the matches."""
    prefix = "search_document: " if kind == "document" else "search_query: "
    # keep_alive 0: unload the embedding model straight after. Left loaded
    # next to qwen2.5-coder it filled the 12 GB card, and the Windows NVIDIA
    # driver then silently spilled into system RAM: PR #8 took 26 minutes
    # instead of 76 s. Reloading 274 MB costs well under a second.
    body = json.dumps({"model": EMBED_MODEL, "input": [prefix + t for t in texts],
                       "keep_alive": 0}).encode()
    request = urllib.request.Request(f"{OLLAMA_URL}/api/embed", body,
                                     {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=600) as response:
        return json.load(response)["embeddings"]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def build_index(ref: str = "origin/develop") -> list[dict]:
    """Embed every piece at `ref`, reusing embeddings of unchanged text."""
    sha = git("rev-parse", ref).strip()
    index_file = rag_dir() / f"{sha}.json"
    if index_file.exists():
        return json.loads(index_file.read_text(encoding="utf-8"))

    store_file = rag_dir() / "embeddings.json"   # text hash -> vector, shared by all commits
    store = json.loads(store_file.read_text(encoding="utf-8")) if store_file.exists() else {}
    pieces = repo_pieces(sha)
    for p in pieces:
        p["hash"] = hashlib.sha256(p["text"].encode()).hexdigest()[:16]
    missing = [p for p in pieces if p["hash"] not in store]
    for i in range(0, len(missing), 32):   # 32 at a time keeps each request small
        batch = missing[i:i + 32]
        for p, vector in zip(batch, embed([p["text"] for p in batch], "document")):
            store[p["hash"]] = vector
    store_file.write_text(json.dumps(store), encoding="utf-8")
    print(f"index {sha[:7]}: {len(pieces)} pieces, {len(missing)} newly embedded",
          file=sys.stderr)

    index = [{**p, "vector": store[p["hash"]]} for p in pieces]
    index_file.write_text(json.dumps(index), encoding="utf-8")
    return index


def search(index: list[dict], query: str, k: int = 4,
           exclude_path: str | None = None) -> list[dict]:
    """The k pieces closest in meaning to `query`, above MIN_SIMILARITY."""
    q = embed([query], "query")[0]
    scored = [(cosine(q, p["vector"]), p) for p in index if p["path"] != exclude_path]
    scored.sort(key=lambda s: s[0], reverse=True)
    return [{**p, "score": round(s, 3)} for s, p in scored[:k] if s >= MIN_SIMILARITY]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    command, *rest = sys.argv[1:] or ["index"]
    if command == "index":
        build_index(rest[0] if rest else "origin/develop")
    elif command == "search":
        idx = build_index(rest[1] if len(rest) > 1 else "origin/develop")
        for hit in search(idx, rest[0], k=6):
            print(f"{hit['score']:.3f}  {hit['path']}:{hit['line']}  {hit['name']}")
