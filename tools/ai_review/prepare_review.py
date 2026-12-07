"""Step 3 of the AI review pipeline: cut the PR into pieces that fit the model.

A local model reads a fixed number of tokens at once (num_ctx). Anything past
that is cut off silently by Ollama: no error, the model just never sees it.
So before calling the model we plan every request to fit.

Each "chunk" is one model request, normally one file, holding:
  1. the diff, showing the whole function around each change;
  2. the analyser findings on that file's changed lines;
  3. "related code": signature and docstring of the repo functions that the
     changed lines call, so the model is not guessing what they do.
If a chunk is too big we drop (3) first, then shrink (1) to fewer context
lines, then split the file hunk by hunk. Files with errors go first.

Usage:  python tools/ai_review/prepare_review.py SHA
"""

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from collect_diff import collect, git
from run_analysers import analyse

# Measured on this PC (RTX 5070, 12 GB, qwen2.5-coder:14b Q4):
#   num_ctx  8192 -> 100% on the GPU, ~60 tokens/s written
#   num_ctx 16384 -> 16% spills to the CPU, ~31 tokens/s
# One file per request keeps prompts small, so 8k is enough and twice as fast.
NUM_CTX = 8192
RESERVED_FOR_ANSWER = 1024   # the model's JSON reply comes out of the same window
RESERVED_FOR_INSTRUCTIONS = 700
SAFETY = 0.9                 # our token count is an estimate, keep 10% spare
CHUNK_BUDGET = int((NUM_CTX - RESERVED_FOR_ANSWER - RESERVED_FOR_INSTRUCTIONS) * SAFETY)
MAX_CHUNKS = 20              # a huge PR gets its 20 most important pieces

# Only code goes to the model. On PR #48 it "reviewed" CHANGELOG.md and filed
# a bug against a changelog line; prose is not worth the GPU time.
CODE_EXTENSIONS = (".py", ".pyw", ".spec", ".js", ".jsx", ".ts", ".tsx", ".ps1", ".bat", ".vbs")

# Ollama has no "count tokens" call, so we estimate. On this repo's diffs the
# model reported 4.4-4.6 characters per token; 3.8 errs on the safe side.
# Step 4 logs the real count Ollama returns (prompt_eval_count) to check this.
CHARS_PER_TOKEN = 3.8

# Step 7: also add code found by meaning (RAG). Off unless AI_REVIEW_RAG=1,
# so the same PR can be reviewed with and without it and compared.
USE_RAG = os.environ.get("AI_REVIEW_RAG") == "1"
RAG_BUDGET = 1500            # tokens at most for retrieved pieces, per chunk


def tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 1


def function_context_patch(base: str, head: str, path: str) -> str:
    """The diff with each change's whole enclosing function as context.

    git finds "the enclosing function" with a per-language pattern, which it
    only uses for files marked "diff=python". We mark them through a
    temporary attributes file, so the repo itself needs no change.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".attr", delete=False) as attrs:
        attrs.write("*.py diff=python\n*.pyw diff=python\n")
    try:
        return git("-c", f"core.attributesFile={attrs.name}", "diff",
                   "--function-context", "--no-renames", base, head, "--", path)
    finally:
        Path(attrs.name).unlink()


def split_hunks(patch: str) -> list[str]:
    """One patch per hunk, each keeping the file header so it still reads."""
    header, _, body = patch.partition("\n@@")
    hunks = ["@@" + h for h in body.split("\n@@")] if body else []
    return [f"{header}\n{h}" for h in hunks]


# ---- related code -------------------------------------------------------

def definitions_at(head: str) -> dict[str, list[tuple[str, str]]]:
    """Every function and method in the repo at this commit, as
    name -> [(path, "path:line  def name(args):  first docstring line")]."""
    index: dict[str, list[tuple[str, str]]] = {}
    paths = git("ls-tree", "-r", "--name-only", head).splitlines()
    for path in (p for p in paths if p.endswith((".py", ".pyw"))):
        try:
            tree = ast.parse(git("show", f"{head}:{path}"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = (ast.get_docstring(node) or "").strip().split("\n")[0]
                sig = f"def {node.name}({ast.unparse(node.args)})"
                if node.returns:
                    sig += f" -> {ast.unparse(node.returns)}"
                entry = f"{path}:{node.lineno}  {sig}:  {doc}".rstrip(": ")
                index.setdefault(node.name, []).append((path, entry))
    return index


def called_names(source: str, lines: set[int]) -> list[str]:
    """Names of functions called on the given lines (foo() and obj.foo())."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.lineno in lines:
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name and name not in names:
                names.append(name)
    return names


def pick_definition(name: str, path: str, index: dict) -> str | None:
    """We match by name only, which is a guess: two classes can both have a
    start(). So: a definition in the same file wins; otherwise use it only
    if exactly one non-test file defines it; if it is ambiguous, leave it
    out. Showing the model the wrong function is worse than showing none."""
    candidates = index.get(name, [])
    same_file = [e for p, e in candidates if p == path]
    if same_file:
        return same_file[0]
    elsewhere = [e for p, e in candidates if not p.startswith("tests/")]
    return elsewhere[0] if len(elsewhere) == 1 else None


def related_code(head: str, path: str, lines: set[int], index: dict,
                 patch: str) -> list[str]:
    if not path.endswith((".py", ".pyw")) or not lines:
        return []
    source = git("show", f"{head}:{path}")
    # Skip what the diff already shows in full: "def name(" inside the patch.
    shown = set(re.findall(r"def (\w+)\(", patch))
    picked = (pick_definition(n, path, index) for n in called_names(source, lines) if n not in shown)
    return [p for p in picked if p]


def similar_code(f: dict, rag_index: list[dict] | None) -> list[str]:
    """Pieces of the repo closest in meaning to what this file added."""
    if not rag_index:
        return []
    from rag import search  # imported here: rag itself imports this module's callers
    added = "\n".join(r[1:] for r in f["patch"].splitlines()
                      if r.startswith("+") and not r.startswith("+++"))
    out, used = [], 0
    for hit in search(rag_index, added[:1500], k=3, exclude_path=f["path"]):
        piece = (f"{hit['path']}:{hit['line']}  {hit['name']}  (similarity {hit['score']})\n"
                 f"```\n{hit['text']}\n```")
        if used + tokens(piece) > RAG_BUDGET:
            break
        out.append(piece)
        used += tokens(piece)
    return out


# ---- planning -----------------------------------------------------------

def render(path: str, patch: str, findings: list[dict], related: list[str],
           similar: list[str] = ()) -> str:
    """The chunk as the model will read it."""
    parts = [f"### File: {path}", "```diff", patch.rstrip(), "```"]
    if findings:
        parts.append("Analyser findings on changed lines:")
        parts += [f"- [{f['severity']}] {f['tool']} {f['rule']} line {f['line']}: {f['message']}"
                  for f in findings]
    if related:
        parts.append("Related code (definitions the changed lines call):")
        parts += [f"- {r}" for r in related]
    if similar:
        parts.append("Similar code elsewhere in the repo (found by meaning, may or may not "
                     "matter; use it to spot inconsistencies or reuse, do not review it):")
        parts += similar
    return "\n".join(parts)


def plan_file(diff: dict, f: dict, findings: list[dict], index: dict,
              rag_index: list[dict] | None = None) -> list[dict]:
    path, lines = f["path"], set(f["changed_lines"])
    # Whole-function context only makes sense for code; for Markdown or JSON
    # git would treat the entire file as "the function".
    is_python = path.endswith((".py", ".pyw"))
    full = function_context_patch(diff["base"], diff["head"], path) if is_python else f["patch"]
    related = related_code(diff["head"], path, lines, index, full)
    similar = similar_code(f, rag_index)

    # Try the richest version first, then give things up one at a time:
    # retrieved-by-meaning goes first, being the least certain to matter.
    for patch, rel, sim in ((full, related, similar), (full, related, []),
                            (full, [], []), (f["patch"], [], [])):
        text = render(path, patch, findings, rel, sim)
        if tokens(text) <= CHUNK_BUDGET:
            return [{"path": path, "part": "whole file", "tokens": tokens(text), "text": text,
                     "lines": sorted(lines), "findings": findings}]

    # Still too big: one request per hunk; a hunk that is itself too big
    # (a new 800-line file is a single hunk) is split into pieces.
    chunks = []
    for i, hunk in enumerate(split_hunks(f["patch"]), 1):
        pieces = split_big_hunk(hunk, findings, path)
        for j, (piece, own) in enumerate(pieces, 1):
            text = render(path, piece, own, [])
            part = f"hunk {i}" if len(pieces) == 1 else f"hunk {i}, piece {j}/{len(pieces)}"
            chunks.append({"path": path, "part": part, "tokens": tokens(text), "text": text,
                           "lines": sorted(lines), "findings": own})
    return chunks


def split_big_hunk(hunk: str, findings: list[dict], path: str) -> list[tuple[str, list[dict]]]:
    """Split one hunk into pieces that each fit, with each piece's findings.

    We cut only between lines, and prefer to cut just before a new def or
    class, so a function is not split down the middle when that can be
    avoided. Each piece gets its own "@@ +line @@" header so the model still
    knows the real line numbers.
    """
    header, _, body = hunk.partition("\n@@")
    hunk_line, *rows = ("@@" + body).split("\n")
    new_line = int(re.search(r"\+(\d+)", hunk_line).group(1))
    # Room left for the rows once the header and findings are counted.
    room = int((CHUNK_BUDGET - tokens(header) - 200) * CHARS_PER_TOKEN)

    def is_boundary(row: str) -> bool:
        return re.match(r"^[+ ]\s{0,4}(async def |def |class |@)", row) is not None

    pieces, current, size, first, line = [], [], 0, new_line, new_line
    best_cut = None  # index in `current` of the last def/class seen
    for row in rows:
        if size + len(row) + 1 > room and current:
            cut = best_cut if best_cut else len(current)  # fall back to a plain line cut
            pieces.append((first, current[:cut]))
            current = current[cut:]
            first = line - sum(1 for r in current if not r.startswith("-"))
            size, best_cut = sum(len(r) + 1 for r in current), None
        if is_boundary(row) and current:
            best_cut = len(current)
        current.append(row)
        size += len(row) + 1
        if not row.startswith("-"):
            line += 1  # added and context rows exist on the new side
    pieces.append((first, current))

    out = []
    for start, piece_rows in pieces:
        span = range(start, start + sum(1 for r in piece_rows if not r.startswith("-")))
        own = [x for x in findings if x["line"] in span]
        text = f"{header}\n@@ +{start} @@ (part of a larger change)\n" + "\n".join(piece_rows)
        out.append((text, own))
    return out


def plan(sha: str) -> dict:
    diff = collect(sha)
    findings = analyse(diff)
    index = definitions_at(diff["head"])
    rag_index = None
    if USE_RAG:
        from rag import build_index
        rag_index = build_index(diff["head"])  # the repo as it is after this merge

    rank = {"error": 0, "warning": 1, "note": 2}
    def priority(f: dict) -> tuple:
        mine = [x for x in findings if x["path"] == f["path"]]
        worst = min((rank[x["severity"]] for x in mine), default=3)
        return (worst, -len(f["changed_lines"]))  # worst finding first, then biggest

    chunks = []
    for f in sorted(diff["files"], key=priority):
        if not f["path"].endswith(CODE_EXTENSIONS):
            diff["skipped"].append({"path": f["path"], "reason": "not code"})
        elif f["changed_lines"]:  # a deleted file has nothing new to review
            chunks += plan_file(diff, f, [x for x in findings if x["path"] == f["path"]], index,
                                rag_index)

    return {
        "base": diff["base"], "head": diff["head"],
        "num_ctx": NUM_CTX, "chunk_budget": CHUNK_BUDGET,
        "chunks": chunks[:MAX_CHUNKS],
        "not_reviewed": [f"{c['path']} ({c['part']})" for c in chunks[MAX_CHUNKS:]],
        "skipped": diff["skipped"],
        "findings": findings,
    }


if __name__ == "__main__":
    result = plan(sys.argv[1] if len(sys.argv) > 1 else "HEAD")
    print(f"{result['base'][:7]} -> {result['head'][:7]}   "
          f"num_ctx={result['num_ctx']}  budget per chunk={result['chunk_budget']} tokens")
    for c in result["chunks"]:
        print(f"  {c['tokens']:>5} tok  {c['path']}  ({c['part']})")
    for n in result["not_reviewed"]:
        print(f"  not reviewed (over {MAX_CHUNKS} chunks): {n}")
    if "--show" in sys.argv:
        print("\n\n".join(c["text"] for c in result["chunks"]))
