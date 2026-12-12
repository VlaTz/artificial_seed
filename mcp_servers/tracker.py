"""Demo MCP server: a tiny issue tracker backed by a JSON file.

Run: python mcp_servers/tracker.py <path/to/issues.json>   (stdio transport)
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DB = Path(sys.argv[1] if len(sys.argv) > 1 else "issues.json").resolve()
server = MCPServer("tracker")


def _load() -> list[dict]:
    return json.loads(DB.read_text(encoding="utf-8")) if DB.exists() else []


def _save(issues: list[dict]) -> None:
    DB.parent.mkdir(parents=True, exist_ok=True)
    DB.write_text(json.dumps(issues, indent=2, ensure_ascii=False), encoding="utf-8")


def _find(issues: list[dict], issue_id: str) -> dict:
    for i in issues:
        if i["id"].lower() == issue_id.strip().lower():
            return i
    raise ToolError(f"No issue {issue_id!r}. Existing ids: {', '.join(i['id'] for i in issues)}")


@server.tool()
def list_issues(status: str = "open") -> str:
    """List issues in the tracker (id, status, title). status: open | resolved | all."""
    rows = [i for i in _load() if status == "all" or i["status"] == status]
    return "\n".join(f"{i['id']} [{i['status']}] {i['title']}" for i in rows) or f"(no {status} issues)"


@server.tool()
def get_issue(issue_id: str) -> str:
    """Full text of one issue including its comments."""
    i = _find(_load(), issue_id)
    comments = "\n".join(f"- {c['at']}: {c['text']}" for c in i.get("comments", [])) or "(none)"
    return f"{i['id']} [{i['status']}] {i['title']}\n\n{i['body']}\n\nComments:\n{comments}"


@server.tool()
def add_comment(issue_id: str, text: str) -> str:
    """Add a comment to an issue."""
    issues = _load()
    i = _find(issues, issue_id)
    i.setdefault("comments", []).append({"at": datetime.now().isoformat(timespec="seconds"), "text": text})
    _save(issues)
    return f"Comment added to {i['id']}"


@server.tool()
def resolve_issue(issue_id: str, comment: str) -> str:
    """Mark an issue as resolved. `comment` must explain the root cause and the fix."""
    if len(comment.strip()) < 10:
        raise ToolError("comment is required: explain the root cause and what was changed")
    issues = _load()
    i = _find(issues, issue_id)
    i["status"] = "resolved"
    i.setdefault("comments", []).append({"at": datetime.now().isoformat(timespec="seconds"), "text": comment})
    _save(issues)
    return f"{i['id']} resolved"


@server.tool()
def reopen_issue(issue_id: str, reason: str) -> str:
    """Reopen a resolved issue."""
    issues = _load()
    i = _find(issues, issue_id)
    i["status"] = "open"
    i.setdefault("comments", []).append({"at": datetime.now().isoformat(timespec="seconds"), "text": f"Reopened: {reason}"})
    _save(issues)
    return f"{i['id']} reopened"


@server.tool()
def create_issue(title: str, body: str) -> str:
    """Create a new open issue; returns its id."""
    issues = _load()
    new_id = f"ISSUE-{max([int(i['id'].split('-')[1]) for i in issues] or [0]) + 1}"
    issues.append({"id": new_id, "title": title, "body": body, "status": "open", "comments": []})
    _save(issues)
    return new_id


if __name__ == "__main__":
    server.run()
