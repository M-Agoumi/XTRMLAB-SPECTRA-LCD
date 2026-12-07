"""Step 4 of the AI review pipeline: ask the local model, then summarise.

Map:    one Ollama request per chunk from step 3. The model must answer with
        JSON that matches FILE_SCHEMA; Ollama enforces the schema while the
        model writes, so we never have to parse free-form prose.
Reduce: one last request that reads only the per-chunk JSON (small), never
        the code, and writes the overall verdict. That is why a PR of 20
        files still fits in one 8k window at the end.

Usage:  python tools/ai_review/review.py SHA            (prints the review JSON)
        python tools/ai_review/review.py SHA --verbose  (also logs each request)
"""

import copy
import json
import os
import sys
import time
import urllib.request

from prepare_review import NUM_CTX, RESERVED_FOR_ANSWER, plan

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
MODEL = os.environ.get("AI_REVIEW_MODEL", "qwen2.5-coder:14b")
VERBOSE = "--verbose" in sys.argv

SEVERITIES = ["critical", "major", "minor", "nit"]

# What one file's review must look like. "line" is the new-side line number.
FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "issues": {
            "type": "array",
            # A hard cap enforced while the model writes. Without it, on PR #8
            # the model repeated one issue on line after line until it ran out
            # of tokens and the JSON was cut off mid-way.
            "maxItems": 6,
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer"},
                    "severity": {"type": "string", "enum": SEVERITIES},
                    "category": {"type": "string",
                                 "enum": ["bug", "security", "performance", "error-handling",
                                          "maintainability", "test"]},
                    "title": {"type": "string"},
                    "explanation": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["line", "severity", "category", "title", "explanation"],
            },
        },
        "analyser_findings_assessed": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "rule": {"type": "string"},
                    "line": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["real", "false-positive"]},
                    "reason": {"type": "string"},
                },
                "required": ["rule", "line", "verdict", "reason"],
            },
        },
    },
    "required": ["issues", "analyser_findings_assessed"],
}

ISSUES_ONLY_SCHEMA = {
    "type": "object",
    "properties": {"issues": FILE_SCHEMA["properties"]["issues"]},
    "required": ["issues"],
}

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "top_issues": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["summary", "risk", "top_issues"],
}

FILE_INSTRUCTIONS = """You review code that has just been merged into the develop branch of a
Python desktop app (pywebview UI, hardware sensors, an LCD panel driver).
You see a diff, findings from static analysers (ruff, bandit) on the changed
lines, and sometimes signatures of functions the change calls.

Report only real problems in the ADDED or CHANGED lines (+): bugs, security
holes, unhandled errors, race conditions, resource leaks, missing tests for
risky logic. Do not comment on style or formatting, do not praise, and do not
repeat what the code does. If nothing is wrong, return an empty "issues" list;
that is a good outcome, not a failure.

Severity: critical = data loss, crash or security hole in normal use;
major = wrong behaviour in a realistic case; minor = edge case or fragile
code; nit = small improvement. Use the line numbers from the new file.

If analyser findings are listed, say for each one whether it is real or a
false positive in this context, with a one-sentence reason. Report each
problem once, even if it appears in several places."""

SUMMARY_INSTRUCTIONS = """You are given the issues a reviewer found, file by file, in one merged pull
request, each with an index number. Write a short summary (3 sentences at
most) of the main risks for the person who merged it, rate the overall risk,
and list the index numbers of the at most 5 issues they should look at
first, most important first. Do not invent issues that are not listed."""


def ask(instructions: str, content: str, schema: dict) -> tuple[dict, dict]:
    """One chat request. Returns (parsed JSON answer, Ollama's stats)."""
    body = {
        "model": MODEL,
        "messages": [{"role": "system", "content": instructions},
                     {"role": "user", "content": content}],
        "format": schema,      # structured output: Ollama constrains the reply
        "stream": False,
        "keep_alive": "10m",   # keep the model loaded between chunks
        "options": {
            "num_ctx": NUM_CTX,              # the default is smaller: always set it
            "num_predict": RESERVED_FOR_ANSWER,
            "temperature": 0,                # same input, (nearly) same review
        },
    }
    request = urllib.request.Request(f"{OLLAMA_URL}/api/chat", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=600) as response:
        reply = json.load(response)
    if reply.get("done_reason") == "length":
        # The answer hit num_predict and stopped mid-JSON. Asking again with
        # the same settings at temperature 0 gives the same cut answer, so
        # change something: a little randomness breaks a repetition loop,
        # and the extra line asks for less.
        body["options"]["temperature"] = 0.4
        body["messages"][1]["content"] += "\n\nReport at most 3 issues, one sentence each."
        request = urllib.request.Request(f"{OLLAMA_URL}/api/chat", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=600) as response:
            reply = json.load(response)
    try:
        return json.loads(reply["message"]["content"]), reply
    except json.JSONDecodeError:
        # Still unusable: skip this chunk rather than lose the whole review.
        print("WARNING: unusable answer, chunk skipped", file=sys.stderr)
        return {"issues": [], "analyser_findings_assessed": [], "_failed": True}, reply


def check_window(label: str, estimate: int, stats: dict) -> None:
    """Compare our estimate with the real count, and catch silent truncation."""
    used = stats.get("prompt_eval_count", 0)
    if used >= NUM_CTX - RESERVED_FOR_ANSWER:
        print(f"WARNING {label}: prompt used {used} tokens, it was probably cut off",
              file=sys.stderr)
    if VERBOSE:
        secs = stats.get("total_duration", 0) / 1e9
        print(f"  {label}: estimated {estimate} tok, real {used} tok, "
              f"answer {stats.get('eval_count', 0)} tok, {secs:.1f}s", file=sys.stderr)


def schema_for(chunk: dict) -> dict:
    """FILE_SCHEMA, with "rule" limited to the rules really found here.

    The model wrote "bandit B110" instead of "B110". Rather than fuzzy-match
    its answer afterwards, we make the wrong answer impossible: Ollama only
    lets it write one of these exact strings.
    """
    schema = copy.deepcopy(FILE_SCHEMA)
    item = schema["properties"]["analyser_findings_assessed"]["items"]
    item["properties"]["rule"]["enum"] = sorted({f["rule"] for f in chunk["findings"]})
    return schema


# ---- never trust the model's answer blindly: check it against the facts ----

LINE_SLACK = 5  # models are often a few lines off; further than this is invented


def checked_issues(chunk: dict, raw: list[dict]) -> list[dict]:
    """Keep issues near a changed line, and merge the same issue repeated.

    On #48 the model reported one 'race condition' four times, once at line
    90 of an 89-line file.
    """
    kept: dict[str, dict] = {}
    for issue in raw:
        if not any(abs(issue["line"] - n) <= LINE_SLACK for n in chunk["lines"]):
            continue  # not on (or near) anything this PR changed
        key = issue["title"].strip().lower()
        if key in kept:
            kept[key].setdefault("also_at", []).append(issue["line"])
        else:
            kept[key] = {"path": chunk["path"], **issue}
    return list(kept.values())


def checked_assessments(chunk: dict, raw: list[dict]) -> list[dict]:
    """Keep only verdicts about findings the analysers really produced."""
    real = {(f["rule"], f["line"]) for f in chunk["findings"]}
    return [{"path": chunk["path"], **a} for a in raw if (a["rule"], a["line"]) in real]


def review(sha: str) -> dict:
    planned = plan(sha)
    issues = []
    assessed = []
    failed = []  # chunks the model could not answer, reported as not reviewed

    # ---- map: one request per chunk ----
    for chunk in planned["chunks"]:
        # No findings in this chunk? Then don't even offer the field: on #48
        # the model filled it with made-up rules (R5001, RUF001).
        schema = schema_for(chunk) if chunk["findings"] else ISSUES_ONLY_SCHEMA
        answer, stats = ask(FILE_INSTRUCTIONS, chunk["text"], schema)
        check_window(f"{chunk['path']} ({chunk['part']})", chunk["tokens"], stats)
        if answer.get("_failed"):
            failed.append(f"{chunk['path']} ({chunk['part']})")
        issues += checked_issues(chunk, answer["issues"])
        assessed += checked_assessments(chunk, answer.get("analyser_findings_assessed", []))

    # Worst first; the summary and the comment both read them in this order.
    issues.sort(key=lambda i: (SEVERITIES.index(i["severity"]), i["path"], i["line"]))

    # ---- reduce: one request over the small JSON results, not the code ----
    if issues:
        listing = "\n".join(
            f"[{n}] {i['severity']} {i['category']} {i['path']}:{i['line']} {i['title']}: "
            f"{i['explanation']}" for n, i in enumerate(issues))
        summary, stats = ask(SUMMARY_INSTRUCTIONS, listing, SUMMARY_SCHEMA)
        check_window("summary", len(listing) // 4, stats)
        # Keep only real indexes, so a hallucinated "[42]" can't break step 5.
        summary["top_issues"] = [n for n in summary["top_issues"] if 0 <= n < len(issues)][:5]
        # The risk level is a rule, not an opinion, so code decides it. The
        # model rated #48 "low" once and "high" the next time, for the same
        # single minor issue.
        worst = issues[0]["severity"]  # issues are sorted worst first
        summary["risk"] = {"critical": "high", "major": "medium"}.get(worst, "low")
    else:
        summary = {"summary": "No problems found in the changed lines.",
                   "risk": "low", "top_issues": []}

    return {
        "base": planned["base"], "head": planned["head"], "model": MODEL,
        **summary,
        "issues": issues,
        "analyser_findings": planned["findings"],
        "analyser_findings_assessed": assessed,
        "reviewed": [f"{c['path']} ({c['part']})" for c in planned["chunks"]],
        "not_reviewed": planned["not_reviewed"] + failed,
        "skipped": planned["skipped"],
    }


if __name__ == "__main__":
    started = time.time()
    sha = next((a for a in sys.argv[1:] if not a.startswith("--")), "HEAD")
    result = review(sha)
    print(json.dumps(result, indent=2))
    print(f"done in {time.time() - started:.0f}s", file=sys.stderr)
