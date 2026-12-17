#!/usr/bin/env python3
"""Autonomous pull-request reviewer.

Runs inside GitHub Actions. Its only credential for the model API is handed
to it by the workflow after Okta Privileged Access (OPA) released it to this
specific workload identity. The agent explores the repository with tools,
decides on a verdict, and posts a review on the pull request.

Environment:
  AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY  credential revealed from OPA by the workflow (never logged)
  BEDROCK_ROLE_ARN / BEDROCK_EXTERNAL_ID      Bedrock-only role the agent assumes with that credential
  BEDROCK_REGION                              region the model is called in (default us-east-1)
  GITHUB_TOKEN        the job token (pull-requests: write)
  GITHUB_REPOSITORY   owner/repo
  PR_NUMBER           pull request number
  REVIEW_MODEL        optional model override
  IDENTITY_CHAIN      optional JSON describing how the secret was obtained,
                      echoed into the review footer and job summary
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import anthropic
import boto3
import requests

REPO = os.environ["GITHUB_REPOSITORY"]
PR = int(os.environ["PR_NUMBER"])
MODEL = os.environ.get("REVIEW_MODEL", "anthropic.claude-sonnet-5")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "us-east-1")
GH = "https://api.github.com"
GH_HEADERS = {
    "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
ROOT = Path(os.environ.get("GITHUB_WORKSPACE", ".")).resolve()  # the PR head; the reviewer itself runs from .reviewer/
IDENTITY = json.loads(os.environ.get("IDENTITY_CHAIN", "{}"))
MAX_TURNS = 24


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# GitHub helpers
# --------------------------------------------------------------------------
def gh(path: str, method: str = "GET", **kw):
    r = requests.request(method, f"{GH}{path}", headers=GH_HEADERS, timeout=60, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"GitHub {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r.json() if r.text else {}


def pr_context() -> dict:
    pr = gh(f"/repos/{REPO}/pulls/{PR}")
    files = gh(f"/repos/{REPO}/pulls/{PR}/files", params={"per_page": 100})
    return {
        "title": pr["title"],
        "body": pr.get("body") or "",
        "author": pr["user"]["login"],
        "base": pr["base"]["ref"],
        "head": pr["head"]["ref"],
        "head_sha": pr["head"]["sha"],
        "files": [
            {
                "filename": f["filename"],
                "status": f["status"],
                "additions": f["additions"],
                "deletions": f["deletions"],
                "patch": f.get("patch", "")[:12000],
            }
            for f in files
        ],
    }


# --------------------------------------------------------------------------
# Tools the agent can call
# --------------------------------------------------------------------------
def _safe(path: str) -> Path:
    p = (ROOT / path).resolve()
    if ROOT not in p.parents and p != ROOT:
        raise ValueError("path escapes the repository")
    return p


def tool_read_file(path: str, start_line: int = 1, end_line: int = 400) -> str:
    p = _safe(path)
    if not p.is_file():
        return f"error: {path} is not a file"
    lines = p.read_text(errors="replace").splitlines()
    chunk = lines[max(start_line - 1, 0):end_line]
    return "\n".join(f"{i}: {l}" for i, l in enumerate(chunk, start=max(start_line, 1)))


def tool_list_files(directory: str = ".") -> str:
    p = _safe(directory)
    out = []
    for f in sorted(p.rglob("*")):
        if f.is_file() and ".git" not in f.parts and "__pycache__" not in f.parts and ".reviewer" not in f.parts:
            out.append(str(f.relative_to(ROOT)))
    return "\n".join(out[:300])


def tool_search(pattern: str, path: str = ".") -> str:
    res = subprocess.run(
        ["grep", "-rn", "-I", "--exclude-dir=.git", "--exclude-dir=__pycache__", "--exclude-dir=.reviewer", "-E", pattern, str(_safe(path))],
        capture_output=True, text=True, timeout=30,
    )
    txt = res.stdout.replace(str(ROOT) + "/", "")
    return txt[:8000] or "(no matches)"


def tool_run_tests() -> str:
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"],
                         cwd=ROOT, capture_output=True, text=True, timeout=300)
    return (res.stdout + res.stderr)[-6000:]


TOOLS = [
    {
        "name": "read_file",
        "description": "Read a file from the pull request's checked-out head revision, with line numbers.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "strict": True,
    },
    {
        "name": "list_files",
        "description": "List files under a directory of the repository.",
        "input_schema": {
            "type": "object",
            "properties": {"directory": {"type": "string"}},
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "search",
        "description": "Search the repository with an extended regular expression (grep -E).",
        "input_schema": {
            "type": "object",
            "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}},
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_tests",
        "description": "Run the project's test suite (pytest) against the PR head and return the output.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "submit_review",
        "description": (
            "Submit the final review. Call exactly once when you are done investigating. "
            "Inline comments must reference a file in the PR and a line number on the NEW side of the diff."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES", "COMMENT"]},
                "summary": {"type": "string", "description": "Markdown summary for the review body."},
                "comments": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "line": {"type": "integer"},
                            "body": {"type": "string"},
                        },
                        "required": ["path", "line", "body"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["event", "summary", "comments"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]

HANDLERS = {
    "read_file": lambda a: tool_read_file(a["path"], a.get("start_line", 1), a.get("end_line", 400)),
    "list_files": lambda a: tool_list_files(a.get("directory", ".")),
    "search": lambda a: tool_search(a["pattern"], a.get("path", ".")),
    "run_tests": lambda a: tool_run_tests(),
}

SYSTEM = """You are the TaskVantage autonomous code reviewer, running unattended inside CI for a payments service.
Review the pull request like a careful senior engineer who owns production. Priorities, in order:
1. Correctness bugs and money-handling errors (rounding, sign, bounds, idempotency, validation).
2. Security and data-integrity problems.
3. Missing or weakened tests.
4. Clarity, only when it matters.

Work method: read the diff, open the surrounding code, run the tests, and look for what the diff
changes about invariants. Do not speculate; verify with the tools. Keep inline comments specific
and actionable, one finding per comment, anchored on the exact new-side line. Request changes only
for real defects. Approve when the change is sound. Finish by calling submit_review exactly once."""


def diff_new_lines(patch: str) -> set[int]:
    """Line numbers on the new side that appear in the patch (added or context)."""
    lines: set[int] = set()
    new = 0
    for raw in patch.splitlines():
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if m:
            new = int(m.group(1))
            continue
        if raw.startswith("-"):
            continue
        if raw.startswith("+") or raw.startswith(" "):
            lines.add(new)
            new += 1
    return lines


def post_review(ctx: dict, review: dict) -> dict:
    valid = {f["filename"]: diff_new_lines(f["patch"]) for f in ctx["files"]}
    comments, dropped = [], []
    for c in review["comments"]:
        if c["path"] in valid and c["line"] in valid[c["path"]]:
            comments.append({"path": c["path"], "line": c["line"], "side": "RIGHT", "body": c["body"]})
        else:
            dropped.append(c)
    body = review["summary"].rstrip()
    if dropped:
        body += "\n\n<details><summary>Additional notes outside the diff</summary>\n\n" + "\n".join(
            f"- `{d['path']}:{d['line']}`: {d['body']}" for d in dropped) + "\n</details>"
    if IDENTITY:
        body += (
            "\n\n---\n"
            f"<sub>Reviewed by the TaskVantage autonomous agent (`{MODEL}`). "
            f"CI identity `{IDENTITY.get('subject', '?')}` (OPA connection `{IDENTITY.get('connection', '?')}`, role `{IDENTITY.get('role', '?')}`) "
            f"bootstrapped Okta AI agent `{IDENTITY.get('agent_id', '?')}` (OPA connection `{IDENTITY.get('agent_connection', '?')}`, "
            f"role `{IDENTITY.get('agent_role', '?')}`); Bedrock credential revealed "
            f"from OPA secret `{IDENTITY.get('secret_path', '?')}` (no static key in this repository).</sub>"
        )
    payload = {"commit_id": ctx["head_sha"], "event": review["event"], "body": body, "comments": comments}
    return gh(f"/repos/{REPO}/pulls/{PR}/reviews", "POST", json=payload)


def main() -> int:
    ctx = pr_context()
    log(f"Reviewing {REPO}#{PR} '{ctx['title']}' ({len(ctx['files'])} files) with {MODEL}")

    # The AWS credential came from OPA via the workflow; it may only assume this one role.
    role_arn = os.environ.get("BEDROCK_ROLE_ARN")
    if role_arn:
        sts = boto3.client("sts", region_name=BEDROCK_REGION)
        creds = sts.assume_role(
            RoleArn=role_arn, RoleSessionName=f"pr-review-agent-pr{PR}",
            ExternalId=os.environ.get("BEDROCK_EXTERNAL_ID", "opa-pr-review-agent"), DurationSeconds=3600,
        )["Credentials"]
        log(f"Assumed {role_arn} for this run (session expires {creds['Expiration'].isoformat()})")
        client = anthropic.AnthropicBedrockMantle(
            aws_region=BEDROCK_REGION, aws_access_key=creds["AccessKeyId"],
            aws_secret_key=creds["SecretAccessKey"], aws_session_token=creds["SessionToken"])
    else:
        client = anthropic.AnthropicBedrockMantle(aws_region=BEDROCK_REGION)
    messages = [{
        "role": "user",
        "content": (
            f"Pull request #{PR}: {ctx['title']}\nAuthor: {ctx['author']}  base: {ctx['base']}  head: {ctx['head']}\n\n"
            f"Description:\n{ctx['body'] or '(none)'}\n\nChanged files and patches:\n"
            + "\n\n".join(f"### {f['filename']} ({f['status']}, +{f['additions']}/-{f['deletions']})\n```diff\n{f['patch']}\n```" for f in ctx["files"])
        ),
    }]

    review = None
    for turn in range(MAX_TURNS):
        resp = client.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            tools=TOOLS,
            thinking={"type": "adaptive"},
            output_config={"effort": "high"},
            messages=messages,
        )
        if resp.stop_reason == "refusal":
            log(f"::error::model refused: {getattr(resp, 'stop_details', None)}")
            return 3
        messages.append({"role": "assistant", "content": resp.content})
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        for b in resp.content:
            if b.type == "text" and b.text.strip():
                log(f"[agent] {b.text.strip()[:400]}")
        if not tool_uses:
            if resp.stop_reason == "end_turn":
                log("agent ended without submitting a review; asking it to submit")
                messages.append({"role": "user", "content": "Please call submit_review now with your verdict."})
                continue
            break
        results = []
        for tu in tool_uses:
            args = tu.input if isinstance(tu.input, dict) else json.loads(tu.input)
            if tu.name == "submit_review":
                review = args
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": "review recorded"})
                continue
            log(f"[tool] {tu.name} {json.dumps(args)[:200]}")
            try:
                out = HANDLERS[tu.name](args)
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out})
            except Exception as e:  # report tool failures back to the model
                results.append({"type": "tool_result", "tool_use_id": tu.id, "content": f"error: {e}", "is_error": True})
        messages.append({"role": "user", "content": results})
        if review:
            break

    if not review:
        log("::error::agent did not produce a review")
        return 4

    posted = post_review(ctx, review)
    log(f"Posted review {posted.get('id')} state={posted.get('state')} with {len(review['comments'])} inline comments")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"## Autonomous review: **{review['event']}**\n\n{review['summary']}\n\n")
            fh.write(f"Inline comments: {len(review['comments'])}  |  Review: {posted.get('html_url', '')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
