"""Builtin tool set (~35 tools). All paths are confined to the workspace root.

Errors the model can fix are raised as ToolError with a short, actionable message.
"""
from __future__ import annotations

import ast
import csv
import datetime as dt
import difflib
import json
import operator
import os
import platform
import re
import shlex
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
from pathlib import Path

import requests

from .base import StaticProvider, ToolError, ToolSpec, params

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".harness", ".pytest_cache", ".idea"}

# Commands blocked deterministically by the harness (the model gets the reason and must not retry).
DENYLIST = [
    (re.compile(r"\brm\s+(-\w+\s+)*-\w*[rR]\w*\s+(-\w+\s+)*(/\*?|~/?|\$HOME/?|\*|\.\./?)(?=\s|$|[;&|])"),
     "recursive deletion of /, ~, * or .."),
    (re.compile(r"\bmkfs\b"), "formatting file systems"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "fork bomb"),
    (re.compile(r"\b(shutdown|reboot|poweroff|halt)\b"), "power management"),
    (re.compile(r"\bdd\b[^|;&]*\bof=/dev/"), "raw device writes"),
    (re.compile(r"\bgit\s+push\b[^|;&]*(--force|\s-f\b)"), "force push"),
    (re.compile(r"\b(curl|wget)\b[^|;&]*\|\s*(sudo\s+)?(ba|z)?sh\b"), "piping remote scripts into a shell"),
]


def check_policy(command: str) -> None:
    for rx, why in DENYLIST:
        if rx.search(command):
            raise ToolError(f"Blocked by harness policy ({why}). Do not retry this command; "
                            f"find a safer way to reach the goal.")


def find_bash(explicit: str = "") -> str | None:
    if explicit:
        return explicit
    if os.name == "nt":
        for c in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if os.path.exists(c):
                return c
        w = shutil.which("bash")
        return w if w and "system32" not in w.lower() else None  # System32\bash.exe is the WSL launcher
    return shutil.which("bash") or "/bin/sh"


def _kill_tree(p: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=15)
        else:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001
        p.kill()


def run_process(args, cwd: Path, timeout: float, shell: bool = False, env: dict | None = None):
    """Run a process with closed stdin, UTF-8 decoding and process-tree kill on timeout."""
    kw: dict = dict(cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    shell=shell, env={**os.environ, "PYTHONIOENCODING": "utf-8", **(env or {})})
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    try:
        p = subprocess.Popen(args, **kw)
    except FileNotFoundError as e:
        raise ToolError(f"Executable not found: {e}") from e
    timed_out = False
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(p)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = b"", b""
    return p.returncode, decode_output(out), decode_output(err), timed_out


def decode_output(b: bytes | None) -> str:
    """UTF-8 first; native Windows tools (cmd, find, ping...) print in the OEM code page (cp866 on Russian Windows)."""
    b = b or b""
    try:
        text = b.decode("utf-8")
    except UnicodeDecodeError:
        text = b.decode("oem" if os.name == "nt" else "utf-8", errors="replace")
    return text.replace("\r\n", "\n")


def repair_mojibake(text: str) -> str | None:
    """Undo OEM output that was decoded as the ANSI code page (main.py: shell=True + text=True on Windows).
    Returns the repaired text, or None when the text does not look like that mojibake."""
    if os.name != "nt" or not text or text.isascii():
        return None
    import locale
    try:
        fixed = text.encode(locale.getpreferredencoding(False)).decode("oem")
    except (UnicodeError, LookupError):
        return None
    common = "оеаинтсрвлкмдпу"  # most frequent Russian letters: real text has many, mojibake almost none
    score = lambda s: sum(s.count(c) for c in common)  # noqa: E731
    return fixed if fixed != text and score(fixed) > 2 * score(text) + 3 else None


def format_process(code: int, out: str, err: str, timed_out: bool, timeout: float) -> str:
    parts = [f"exit_code: {code}" + (f" (killed: timed out after {timeout:.0f}s)" if timed_out else "")]
    if out.strip():
        parts.append(out.rstrip())
    if err.strip():
        parts.append("[stderr]\n" + err.rstrip())
    if timed_out:
        parts.append("Hint: the command was too slow or waited for input. Run it with a narrower scope, "
                     "add non-interactive flags, or raise `timeout`.")
    return "\n".join(parts)


def _check_public_url(url: str) -> None:
    """http_get runs on the host: refuse loopback/private/link-local targets (local services, the UI API, cloud
    metadata). shortcut: checked before connecting, so DNS rebinding between check and request is not covered."""
    import ipaddress
    import socket
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ToolError(f"Cannot resolve host {host!r}: {e}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise ToolError(f"Refusing to fetch {host} ({ip}): local and private network addresses are not allowed.")


class Workspace:
    def __init__(self, root: str | Path, shell: str = "", command_timeout: int = 120, sandbox=None):
        self.root = Path(root).resolve()
        self.bash = find_bash(shell)
        self.command_timeout = command_timeout
        self.sandbox = sandbox  # harness.sandbox.DockerSandbox: commands run in a container, the workspace is /workspace

    def run(self, argv: list[str], timeout: float, host_shell_command: str | None = None):
        """Run a process for a tool: in the sandbox when there is one, otherwise on the host."""
        if self.sandbox is not None:
            return self.sandbox.exec(argv, timeout)
        if host_shell_command is not None and not self.bash:
            return run_process(host_shell_command, self.root, timeout, shell=True)
        return run_process(argv, self.root, timeout)

    def path(self, p: str, must_exist: bool = False) -> Path:
        if not isinstance(p, str) or not p.strip():
            raise ToolError("Path must be a non-empty string.")
        if self.sandbox is not None and (p == "/workspace" or p.startswith("/workspace/")):
            p = p[len("/workspace"):].lstrip("/") or "."  # the model sees container paths in command output
        q = Path(p)
        q = (q if q.is_absolute() else self.root / q).resolve()
        if q != self.root and self.root not in q.parents:
            raise ToolError(f"Path '{p}' is outside the workspace ({self.root}). Use paths relative to it.")
        if must_exist and not q.exists():
            parent = q.parent
            hint = ""
            if parent.is_dir():
                close = difflib.get_close_matches(q.name, [c.name for c in parent.iterdir()], n=3)
                hint = f" Did you mean: {', '.join(close)}?" if close else ""
            raise ToolError(f"Not found: {self.rel(q)}.{hint}")
        return q

    def rel(self, q: Path) -> str:
        try:
            return q.relative_to(self.root).as_posix() or "."
        except ValueError:
            return str(q)

    def read_text(self, q: Path) -> str:
        if q.is_dir():
            raise ToolError(f"{self.rel(q)} is a directory; use list_dir.")
        data = q.read_bytes()
        if b"\x00" in data[:8192]:
            raise ToolError(f"{self.rel(q)} looks binary; use bash (e.g. `file`, `xxd | head`).")
        return data.decode("utf-8", errors="replace")

    def walk(self, base: Path):
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for f in sorted(filenames):
                yield Path(dirpath) / f


def builtin_tools(ws: Workspace) -> list[ToolSpec]:  # noqa: C901 - a flat list of small closures
    T: list[ToolSpec] = []

    def tool(name, description, schema, tags=()):
        def deco(fn):
            T.append(ToolSpec(name, description, schema, fn, source="builtin", tags=tuple(tags)))
            return fn
        return deco

    # ------------------------------------------------------------------ filesystem
    @tool("read_file", "Read a text file with line numbers. Use offset/limit to page through large files.",
          params(["path"], path=("string", "File path relative to the workspace"),
                 offset=("integer", "First line to read (1-based)", 1),
                 limit=("integer", "Maximum number of lines", 400)), ["filesystem", "read", "view", "cat"])
    def read_file(path, offset=1, limit=400):
        q = ws.path(path, must_exist=True)
        lines = ws.read_text(q).splitlines()
        offset, limit = max(1, int(offset)), max(1, min(int(limit), 2000))
        if lines and offset > len(lines):
            raise ToolError(f"offset {offset} is past the end of the file ({len(lines)} lines).")
        chunk = lines[offset - 1: offset - 1 + limit]
        body = "\n".join(f"{i:>5}\t{l}" for i, l in enumerate(chunk, start=offset))
        end = offset + len(chunk) - 1
        footer = f"\n[lines {offset}-{end} of {len(lines)}" + (
            f"; continue with offset={end + 1}]" if end < len(lines) else "]")
        return (body or "(empty file)") + footer

    @tool("write_file", "Create or overwrite a text file with the given content (parent dirs are created).",
          params(["path", "content"], path=("string", "File path"), content=("string", "Full file content")),
          ["filesystem", "create", "save"])
    def write_file(path, content):
        q = ws.path(path)
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(content, encoding="utf-8", newline="\n")
        return f"Wrote {len(content.encode())} bytes to {ws.rel(q)}"

    @tool("edit_file", "Replace an exact text fragment in a file. old_text must match exactly once "
                       "(include surrounding lines to make it unique) unless replace_all=true.",
          params(["path", "old_text", "new_text"], path=("string", "File path"),
                 old_text=("string", "Exact text to replace (whitespace matters)"),
                 new_text=("string", "Replacement text"),
                 replace_all=("boolean", "Replace every occurrence", False)), ["filesystem", "modify", "patch"])
    def edit_file(path, old_text, new_text, replace_all=False):
        q = ws.path(path, must_exist=True)
        text = q.read_text(encoding="utf-8", errors="replace")
        if not old_text:
            raise ToolError("old_text is empty; use write_file to create files.")
        n = text.count(old_text)
        if n == 0:
            best = difflib.get_close_matches(old_text.strip().splitlines()[0] if old_text.strip() else old_text,
                                             text.splitlines(), n=1, cutoff=0.6)
            hint = f" Closest line in the file: {best[0]!r}." if best else ""
            raise ToolError(f"old_text not found in {ws.rel(q)}.{hint} Re-read the file and copy the text exactly.")
        if n > 1 and not replace_all:
            raise ToolError(f"old_text occurs {n} times in {ws.rel(q)}; add more context or set replace_all=true.")
        q.write_text(text.replace(old_text, new_text) if replace_all else text.replace(old_text, new_text, 1),
                     encoding="utf-8", newline="\n")
        return f"Edited {ws.rel(q)}: replaced {n if replace_all else 1} occurrence(s)."

    @tool("append_file", "Append text to the end of a file (created if missing).",
          params(["path", "content"], path=("string", "File path"), content=("string", "Text to append")),
          ["filesystem", "log"])
    def append_file(path, content):
        q = ws.path(path)
        q.parent.mkdir(parents=True, exist_ok=True)
        with q.open("a", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return f"Appended {len(content)} chars to {ws.rel(q)}"

    @tool("list_dir", "List a directory tree (skips .git, venvs, caches).",
          params(path=("string", "Directory", "."), depth=("integer", "Recursion depth", 2)),
          ["filesystem", "tree", "ls", "browse"])
    def list_dir(path=".", depth=2):
        base = ws.path(path, must_exist=True)
        out, depth = [], max(1, min(int(depth), 6))

        def rec(d: Path, level: int):
            for c in sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name)):
                if c.name in SKIP_DIRS:
                    continue
                if len(out) >= 300:
                    return
                out.append("  " * level + c.name + ("/" if c.is_dir() else f"  ({c.stat().st_size} B)"))
                if c.is_dir() and level + 1 < depth:
                    rec(c, level + 1)
        rec(base, 0)
        return "\n".join(out) + ("\n[truncated at 300 entries]" if len(out) >= 300 else "") or "(empty)"

    @tool("glob_files", "Find files by glob pattern, e.g. '**/*.py'.",
          params(["pattern"], pattern=("string", "Glob pattern relative to the workspace")),
          ["filesystem", "find", "search"])
    def glob_files(pattern):
        hits = [ws.rel(p) for p in sorted(ws.root.glob(pattern))
                if not any(part in SKIP_DIRS for part in p.relative_to(ws.root).parts)]
        return "\n".join(hits[:300]) + (f"\n[{len(hits) - 300} more]" if len(hits) > 300 else "") or "(no matches)"

    @tool("grep", "Search file contents with a regular expression. Returns path:line: text.",
          params(["pattern"], pattern=("string", "Python regular expression"),
                 path=("string", "File or directory", "."), glob=("string", "Only files matching this glob, e.g. '*.py'", ""),
                 ignore_case=("boolean", "Case-insensitive", False), max_results=("integer", "Limit", 100)),
          ["search", "find", "regex", "code"])
    def grep(pattern, path=".", glob="", ignore_case=False, max_results=100):
        try:
            rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as e:
            raise ToolError(f"Invalid regex: {e}. Escape special characters like ( ) [ ] . *")
        base = ws.path(path, must_exist=True)
        files = [base] if base.is_file() else ws.walk(base)
        out = []
        for f in files:
            if glob and not f.match(glob):
                continue
            try:
                data = f.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:4096]:
                continue
            for i, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{ws.rel(f)}:{i}: {line.strip()[:200]}")
                    if len(out) >= int(max_results):
                        return "\n".join(out) + "\n[max_results reached]"
        return "\n".join(out) or "(no matches)"

    @tool("file_info", "Size, line count and modification time of a file.",
          params(["path"], path=("string", "File path")), ["filesystem", "stat", "metadata"])
    def file_info(path):
        q = ws.path(path, must_exist=True)
        st = q.stat()
        lines = ws.read_text(q).count("\n") + 1 if q.is_file() else None
        return json.dumps({"path": ws.rel(q), "is_dir": q.is_dir(), "size_bytes": st.st_size, "lines": lines,
                           "modified": dt.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")})

    @tool("move_path", "Move or rename a file or directory.",
          params(["src", "dst"], src=("string", "Source path"), dst=("string", "Destination path")),
          ["filesystem", "rename", "mv"])
    def move_path(src, dst):
        s, d = ws.path(src, must_exist=True), ws.path(dst)
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(s), str(d))
        return f"Moved {ws.rel(s)} -> {ws.rel(d)}"

    @tool("delete_path", "Delete a file or a directory (recursively).",
          params(["path"], path=("string", "Path to delete")), ["filesystem", "remove", "rm"])
    def delete_path(path):
        q = ws.path(path, must_exist=True)
        if q == ws.root:
            raise ToolError("Refusing to delete the workspace root.")
        shutil.rmtree(q) if q.is_dir() else q.unlink()
        return f"Deleted {ws.rel(q)}"

    @tool("make_dir", "Create a directory (with parents).", params(["path"], path=("string", "Directory path")),
          ["filesystem", "mkdir"])
    def make_dir(path):
        q = ws.path(path)
        q.mkdir(parents=True, exist_ok=True)
        return f"Created {ws.rel(q)}/"

    @tool("regex_replace", "Regex search-and-replace inside one file. Returns the number of replacements.",
          params(["path", "pattern", "replacement"], path=("string", "File path"),
                 pattern=("string", "Python regex"), replacement=("string", "Replacement (supports \\1 groups)"),
                 count=("integer", "Max replacements, 0 = all", 0)), ["filesystem", "modify", "refactor"])
    def regex_replace(path, pattern, replacement, count=0):
        q = ws.path(path, must_exist=True)
        try:
            new, n = re.subn(pattern, replacement, q.read_text(encoding="utf-8"), count=int(count))
        except re.error as e:
            raise ToolError(f"Invalid regex: {e}")
        if n == 0:
            raise ToolError("Pattern matched nothing; file unchanged.")
        q.write_text(new, encoding="utf-8", newline="\n")
        return f"{n} replacement(s) in {ws.rel(q)}"

    @tool("diff_files", "Unified diff between two text files.",
          params(["a", "b"], a=("string", "First file"), b=("string", "Second file")), ["compare", "diff"])
    def diff_files(a, b):
        pa, pb = ws.path(a, must_exist=True), ws.path(b, must_exist=True)
        d = difflib.unified_diff(ws.read_text(pa).splitlines(), ws.read_text(pb).splitlines(),
                                 ws.rel(pa), ws.rel(pb), lineterm="")
        return "\n".join(d) or "(files are identical)"

    # ------------------------------------------------------------------ code navigation
    @tool("outline_python", "List classes, functions and methods of a Python file with line numbers and signatures.",
          params(["path"], path=("string", "Python file")), ["python", "code", "symbols", "structure"])
    def outline_python(path):
        q = ws.path(path, must_exist=True)
        try:
            tree = ast.parse(ws.read_text(q))
        except SyntaxError as e:
            raise ToolError(f"SyntaxError in {ws.rel(q)}:{e.lineno}: {e.msg}")
        out = []

        def visit(node, indent=0):
            for n in ast.iter_child_nodes(node):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append(f"{'  ' * indent}{n.lineno}: def {n.name}({ast.unparse(n.args)})")
                    visit(n, indent + 1)
                elif isinstance(n, ast.ClassDef):
                    out.append(f"{'  ' * indent}{n.lineno}: class {n.name}")
                    visit(n, indent + 1)
        visit(tree)
        return "\n".join(out) or "(no classes or functions)"

    @tool("find_symbol", "Find where a Python class or function is defined.",
          params(["name"], name=("string", "Symbol name"), path=("string", "Directory to search", ".")),
          ["python", "code", "definition", "navigate"])
    def find_symbol(name, path="."):
        rx = re.compile(rf"^\s*(async\s+def|def|class)\s+{re.escape(name)}\b")
        out = []
        for f in ws.walk(ws.path(path, must_exist=True)):
            if f.suffix != ".py":
                continue
            for i, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if rx.match(line):
                    out.append(f"{ws.rel(f)}:{i}: {line.strip()}")
        return "\n".join(out) or f"(no definition of {name!r} found)"

    # ------------------------------------------------------------------ execution
    @tool("bash", "Execute a shell command (bash) in the workspace and return exit code, stdout and stderr. "
                  "Stdin is closed: never run interactive commands.",
          params(["command"], command=("string", "The command to execute"),
                 timeout=("integer", "Seconds before the process tree is killed", ws.command_timeout)),
          ["shell", "command", "terminal", "run"])
    def bash(command, timeout=None):
        check_policy(command)
        timeout = float(timeout or ws.command_timeout)
        argv = ["bash", "-c", command] if ws.sandbox is not None else [ws.bash or "", "-c", command]
        return format_process(*ws.run(argv, timeout, host_shell_command=command), timeout)

    @tool("run_python", "Run a Python snippet in a fresh interpreter (cwd = workspace) and return its output.",
          params(["code"], code=("string", "Python source"), timeout=("integer", "Seconds", 60)),
          ["python", "execute", "script", "compute"])
    def run_python(code, timeout=60):
        tmp = ws.root / ".harness" / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        f = tmp / "snippet.py"
        f.write_text(code, encoding="utf-8")
        argv = ["python", ws.sandbox.container_path(f)] if ws.sandbox is not None else [sys.executable, str(f)]
        return format_process(*ws.run(argv, float(timeout)), float(timeout))

    @tool("run_tests", "Run the test suite with pytest. Optionally pass a path/test id and extra pytest args.",
          params(target=("string", "Test path or node id, e.g. tests/test_x.py::test_y", ""),
                 args=("string", "Extra pytest arguments", "-q")), ["python", "pytest", "test", "verify"])
    def run_tests(target="", args="-q"):
        python = "python" if ws.sandbox is not None else sys.executable
        argv = [python, "-m", "pytest", *shlex.split(args or ""), *([target] if target else [])]
        return format_process(*ws.run(argv, 300.0), 300.0)

    @tool("check_syntax", "Compile a Python file to check for syntax errors.",
          params(["path"], path=("string", "Python file")), ["python", "lint", "compile"])
    def check_syntax(path):
        q = ws.path(path, must_exist=True)
        try:
            compile(ws.read_text(q), str(q), "exec")
        except SyntaxError as e:
            return f"SyntaxError at {ws.rel(q)}:{e.lineno}:{e.offset}: {e.msg}"
        return "OK: no syntax errors"

    # ------------------------------------------------------------------ git
    def git(*args, timeout=60.0):
        # git runs repo-controlled code (hooks, core.fsmonitor...): in sandbox mode it must run in the container too
        exe = "git" if ws.sandbox is not None else shutil.which("git")
        if not exe:
            raise ToolError("git is not installed in this environment.")
        code, out, err, to = ws.run([exe, *args], timeout)
        if code != 0:
            raise ToolError(f"git {' '.join(args)} failed (exit {code}): {(err or out).strip()[:1500]}")
        return out.rstrip() or "(no output)"

    @tool("git_status", "Show git working tree status (short format).", params(), ["git", "vcs", "changes"])
    def git_status():
        return git("status", "--short", "--branch")

    @tool("git_diff", "Show git diff of uncommitted changes (optionally one path, or staged changes).",
          params(path=("string", "Limit to this path", ""), staged=("boolean", "Show staged changes", False)),
          ["git", "vcs", "changes", "patch"])
    def git_diff(path="", staged=False):
        return git("diff", *(["--cached"] if staged else []), *(["--", path] if path else []))

    @tool("git_log", "Show recent commits.", params(n=("integer", "Number of commits", 10)), ["git", "vcs", "history"])
    def git_log(n=10):
        return git("log", f"-{int(n)}", "--oneline", "--decorate")

    @tool("git_commit", "Commit changes. By default stages all changes first (git add -A).",
          params(["message"], message=("string", "Commit message"), add_all=("boolean", "Stage everything first", True)),
          ["git", "vcs", "save", "commit"])
    def git_commit(message, add_all=True):
        if add_all:
            git("add", "-A")
        return git("-c", "user.name=agent", "-c", "user.email=agent@localhost", "commit", "-m", message)

    @tool("git_show", "Show a commit or a file at a revision (e.g. 'HEAD', 'HEAD~1:path/file.py').",
          params(rev=("string", "Revision", "HEAD")), ["git", "vcs", "history"])
    def git_show(rev="HEAD"):
        return git("show", "--stat", "--patch", rev) if ":" not in rev else git("show", rev)

    @tool("git_restore", "Discard uncommitted changes of a file (restore it from HEAD).",
          params(["path"], path=("string", "File to restore")), ["git", "vcs", "undo", "revert"])
    def git_restore(path):
        git("checkout", "HEAD", "--", path)
        return f"Restored {path} from HEAD"

    # ------------------------------------------------------------------ data
    def _db(db_path, readonly=True):
        q = ws.path(db_path, must_exist=True)
        uri = f"file:{q.as_posix()}?mode=ro" if readonly else f"file:{q.as_posix()}"
        return sqlite3.connect(uri, uri=True)

    @tool("sqlite_schema", "Show tables and their CREATE statements of a SQLite database.",
          params(["db_path"], db_path=("string", "Path to the .db file")), ["database", "sql", "sqlite", "schema"])
    def sqlite_schema(db_path):
        with _db(db_path) as con:
            rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type IN ('table','view') ORDER BY name").fetchall()
        return "\n\n".join(f"{n}:\n{s}" for n, s in rows) or "(no tables)"

    @tool("sqlite_query", "Run a read-only SQL query (SELECT) on a SQLite database; returns rows as a table.",
          params(["db_path", "sql"], db_path=("string", "Path to the .db file"), sql=("string", "SELECT statement"),
                 max_rows=("integer", "Row limit", 50)), ["database", "sql", "sqlite", "query", "select"])
    def sqlite_query(db_path, sql, max_rows=50):
        try:
            with _db(db_path) as con:
                cur = con.execute(sql)
                cols = [d[0] for d in cur.description or []]
                rows = cur.fetchmany(int(max_rows) + 1)
        except sqlite3.Error as e:
            raise ToolError(f"SQLite error: {e}")
        more = len(rows) > int(max_rows)
        lines = [" | ".join(cols)] + [" | ".join(map(str, r)) for r in rows[: int(max_rows)]]
        return "\n".join(lines) + (f"\n[more rows; raise max_rows or add LIMIT/aggregation]" if more else "")

    @tool("sqlite_execute", "Execute a modifying SQL statement (INSERT/UPDATE/DELETE/CREATE) and commit.",
          params(["db_path", "sql"], db_path=("string", "Path to the .db file"), sql=("string", "SQL statement(s)")),
          ["database", "sql", "sqlite", "write", "update"])
    def sqlite_execute(db_path, sql):
        try:
            con = _db(db_path, readonly=False)
            with con:
                con.executescript(sql)
            changes = con.total_changes
            con.close()
        except sqlite3.Error as e:
            raise ToolError(f"SQLite error: {e}")
        return f"OK, {changes} row(s) changed"

    @tool("csv_preview", "Show the header and first rows of a CSV file.",
          params(["path"], path=("string", "CSV file"), rows=("integer", "Number of rows", 10)), ["data", "csv", "table"])
    def csv_preview(path, rows=10):
        q = ws.path(path, must_exist=True)
        with q.open(encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            out = [" | ".join(r) for _, r in zip(range(int(rows) + 1), reader)]
        return "\n".join(out) or "(empty)"

    @tool("csv_column_stats", "Statistics of one CSV column: count, distinct, min/max/mean for numbers, top values.",
          params(["path", "column"], path=("string", "CSV file"), column=("string", "Column name")),
          ["data", "csv", "statistics", "aggregate"])
    def csv_column_stats(path, column):
        q = ws.path(path, must_exist=True)
        with q.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if column not in (reader.fieldnames or []):
                raise ToolError(f"No column {column!r}. Columns: {reader.fieldnames}")
            vals = [r[column] for r in reader]
        res: dict = {"count": len(vals), "distinct": len(set(vals))}
        try:
            nums = [float(v) for v in vals if v != ""]
            res.update(min=min(nums), max=max(nums), mean=round(statistics.fmean(nums), 4), sum=sum(nums))
        except ValueError:
            from collections import Counter
            res["top"] = Counter(vals).most_common(5)
        return json.dumps(res, ensure_ascii=False)

    @tool("json_query", "Read a value from a JSON file by a dotted path, e.g. 'items.0.name' (empty = whole file).",
          params(["path"], path=("string", "JSON file"), query=("string", "Dotted path", "")), ["data", "json", "config"])
    def json_query(path, query=""):
        q = ws.path(path, must_exist=True)
        try:
            val = json.loads(ws.read_text(q))
        except json.JSONDecodeError as e:
            raise ToolError(f"Invalid JSON in {ws.rel(q)}: {e}")
        for part in [p for p in query.split(".") if p]:
            try:
                val = val[int(part)] if isinstance(val, list) else val[part]
            except (KeyError, IndexError, ValueError, TypeError):
                keys = list(val.keys())[:30] if isinstance(val, dict) else f"list of {len(val)}" if isinstance(val, list) else type(val).__name__
                raise ToolError(f"Path element {part!r} not found. Available: {keys}")
        return json.dumps(val, ensure_ascii=False, indent=1)

    # ------------------------------------------------------------------ misc
    @tool("http_get", "Fetch a URL over HTTP(S) and return the response body as text.",
          params(["url"], url=("string", "URL"), max_chars=("integer", "Truncate body", 8000)), ["web", "http", "download", "api"])
    def http_get(url, max_chars=8000):
        if ws.sandbox is not None and ws.sandbox.network == "none":
            raise ToolError("Network access is disabled in this sandbox (http_get is unavailable).")
        if not re.match(r"^https?://", url):
            raise ToolError("Only http(s) URLs are supported.")
        try:
            for _ in range(5):  # follow redirects by hand: every hop must be a public address
                _check_public_url(url)
                r = requests.get(url, timeout=30, allow_redirects=False)
                if r.is_redirect and r.headers.get("Location"):
                    url = requests.compat.urljoin(url, r.headers["Location"])
                    continue
                break
        except requests.RequestException as e:
            raise ToolError(f"Request failed: {e}")
        return f"HTTP {r.status_code}\n{r.text[: int(max_chars)]}"

    _OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
            ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
            ast.USub: operator.neg, ast.UAdd: operator.pos}

    @tool("calculator", "Evaluate an arithmetic expression exactly (+ - * / // % ** and parentheses).",
          params(["expression"], expression=("string", "e.g. (12.5 * 3) / 7")), ["math", "arithmetic", "compute"])
    def calculator(expression):
        def ev(n):
            if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
                return n.value
            if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
                return _OPS[type(n.op)](ev(n.left), ev(n.right))
            if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
                return _OPS[type(n.op)](ev(n.operand))
            raise ToolError("Only numbers and arithmetic operators are allowed.")
        try:
            return str(ev(ast.parse(expression, mode="eval").body))
        except (SyntaxError, ZeroDivisionError) as e:
            raise ToolError(f"Cannot evaluate: {e}")

    @tool("current_datetime", "Current local date and time (ISO 8601).", params(), ["time", "date", "clock"])
    def current_datetime():
        return dt.datetime.now().isoformat(timespec="seconds")

    @tool("environment_info", "OS, Python version, workspace path and shell used by the bash tool.", params(),
          ["system", "environment", "platform"])
    def environment_info():
        if ws.sandbox is not None:
            code, out, _, _ = ws.run(["bash", "-c", "uname -sr; python --version; git --version"], 30)
            return json.dumps({"sandbox": ws.sandbox.describe(), "workspace": "/workspace", "container": out.strip()})
        return json.dumps({"os": platform.platform(), "python": sys.version.split()[0], "python_executable": sys.executable,
                           "workspace": str(ws.root), "bash": ws.bash or "(none: cmd.exe fallback)"})

    return T


def builtin_provider(ws: Workspace) -> StaticProvider:
    return StaticProvider("builtin", builtin_tools(ws))
