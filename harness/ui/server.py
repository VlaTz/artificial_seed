"""Observability UI server (stdlib only).

    python -m harness.ui [--port 8765]

* Every run (UI chat session, benchmark run, CLI run) writes <run_dir>/trace.jsonl; the UI streams it via SSE,
  so live runs, runs in another process (benchmark) and finished runs are all viewed the same way.
* Chat sessions live in this process (Agent per session, one thread per turn).
* Benchmarks run as a subprocess `python -m bench.run --out runs/bench/<id> ...`.
Binds to 127.0.0.1 only: the agent can execute commands on this machine.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import socket
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import fields, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..agent import REPO_ROOT, Agent
from ..config import Settings
from ..metrics import Metrics
from ..tools.builtin import _kill_tree

STATIC = Path(__file__).resolve().parent / "static"
TRACE_PATTERNS = ["sessions/*/trace.jsonl", "bench/*/*/run*/trace.jsonl", "*/trace.jsonl"]
BENCH_MODES = ["legacy", "static", "static+compact", "dynamic", "dynamic+compact", "dynamic+mask", "dynamic+summary"]
SESSION_FIELDS = {"tool_mode": str, "compaction": bool, "context_window": int, "max_steps": int, "max_tokens": int,
                  "model": str, "compact_trigger": float, "compact_keep": float, "extra_body": str, "sandbox": str,
                  "compaction_strategy": str}


def _benchmark_info() -> dict | None:
    try:
        from bench.info import benchmark_info  # the repo root is on sys.path when the UI runs
        return benchmark_info()
    except ImportError:
        return None


def _new_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def read_head_tail(path: Path, tail_bytes: int = 65536) -> tuple[dict | None, list[dict]]:
    """First event (run_start) and the events in the last `tail_bytes` of a trace file."""
    first, tail = None, []
    try:
        with path.open("rb") as f:
            line = f.readline()
            first = json.loads(line) if line.strip() else None
            size = path.stat().st_size
            f.seek(max(0, size - tail_bytes))
            chunk = f.read().decode("utf-8", errors="replace").splitlines()
        for l in chunk[1:] if size > tail_bytes else chunk:
            try:
                tail.append(json.loads(l))
            except ValueError:
                pass
    except (OSError, ValueError):
        pass
    return first, tail


class Session:
    def __init__(self, sid: str, run_dir: Path, settings: Settings, llm=None):
        self.id, self.run_dir = sid, run_dir
        self.agent = Agent(settings, llm=llm, metrics=Metrics(run_dir))
        self.thread: threading.Thread | None = None

    @property
    def busy(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def send(self, text: str) -> None:
        if self.busy:
            raise RuntimeError("агент ещё отвечает на предыдущее сообщение")
        self.thread = threading.Thread(target=self._turn, args=(text,), daemon=True, name=f"session-{self.id}")
        self.thread.start()

    def _turn(self, text: str) -> None:
        try:
            self.agent.send(text)
        except Exception as e:  # noqa: BLE001 - surfaced in the trace
            self.agent.metrics.event("error", error=f"{type(e).__name__}: {e}", traceback=traceback.format_exc())


class BenchJob:
    def __init__(self, bid: str, out: Path, args: list[str]):
        self.id, self.out = bid, out
        out.mkdir(parents=True, exist_ok=True)
        self.log = out / "bench.log"
        (out / "job.json").write_text(json.dumps({"args": args, "started": time.time()}), encoding="utf-8")
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        self._log_f = self.log.open("w", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-m", "bench.run", "--out", str(out), "--quiet", *args],
                                     cwd=REPO_ROOT, stdout=self._log_f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}, **kw)
        self.stopped = False

    @property
    def status(self) -> str:
        code = self.proc.poll()
        if code is None:
            return "running"
        return "stopped" if self.stopped else ("done" if code == 0 else f"failed ({code})")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.stopped = True
            _kill_tree(self.proc)


class App:
    def __init__(self, runs_dir: Path | None = None, base: Settings | None = None, llm_factory=None):
        self.runs = Path(runs_dir or REPO_ROOT / "runs").resolve()
        self.runs.mkdir(parents=True, exist_ok=True)
        self.base = base or Settings.from_env(REPO_ROOT / ".env")
        self.llm_factory = llm_factory          # tests inject a fake LLM
        self.token = uuid.uuid4().hex           # required on every POST, embedded into the served page
        self.sessions: dict[str, Session] = {}
        self.jobs: dict[str, BenchJob] = {}
        self.lock = threading.Lock()

    # ---------------------------------------------------------------- runs
    def run_dir(self, run_id: str) -> Path:
        p = (self.runs / run_id).resolve()
        if self.runs not in p.parents:
            raise PermissionError("запуск вне папки runs")
        return p

    def list_runs(self) -> list[dict]:
        seen, out = set(), []
        for pattern in TRACE_PATTERNS:
            for trace in self.runs.glob(pattern):
                rid = trace.parent.relative_to(self.runs).as_posix()
                if rid in seen:
                    continue
                seen.add(rid)
                first, tail = read_head_tail(trace)
                status = "running"
                for e in reversed(tail):
                    if e.get("kind") in ("turn_end", "checks", "error"):
                        status = e.get("status") or ("checked" if e["kind"] == "checks" else "error")
                        if e["kind"] == "checks":
                            status = f"score {e.get('score')}"
                        break
                    if e.get("kind") == "user_message":
                        break
                sess = self.sessions.get(rid.split("/")[-1]) if rid.startswith("sessions/") else None
                cfg = (first or {}).get("settings", {})
                kind = "session" if rid.startswith("sessions/") else "bench" if rid.startswith("bench/") else "cli"
                if sess and sess.busy:
                    status = "running"
                elif kind == "session" and status == "running":
                    status = "idle" if sess else "ended"
                out.append({
                    "id": rid, "kind": kind, "status": status, "mtime": trace.stat().st_mtime,
                    "title": ((first or {}).get("task") or "(no task yet)")[:120],
                    "mode": cfg.get("mode") or f"{cfg.get('tool_mode', '?')}{'+compact' if cfg.get('compaction') else ''}",
                    "interactive": bool(sess), "busy": bool(sess and sess.busy),
                    "batch": rid.split("/")[1] if kind == "bench" else None,
                })
        return sorted(out, key=lambda r: -r["mtime"])

    # ---------------------------------------------------------------- sessions
    def create_session(self, body: dict) -> dict:
        overrides = {}
        for k, typ in SESSION_FIELDS.items():
            if body.get(k) not in (None, ""):
                overrides[k] = typ(body[k]) if typ is not bool else bool(body[k])
        if overrides.get("tool_mode", "dynamic") not in ("dynamic", "static"):
            raise ValueError("tool_mode должен быть dynamic или static")
        sid = _new_id()
        run_dir = self.runs / "sessions" / sid
        workspace = body.get("workspace") or "empty"
        mcp_config = ""
        if workspace == "path":
            workdir = Path(body.get("workdir") or "").expanduser()
            if not workdir.is_dir():
                raise ValueError(f"папка не существует: {workdir}")
        elif workspace == "fixture":
            from bench.setup_task import prepare  # demo: the benchmark project with its tracker
            workdir = prepare(run_dir / "work")
            cfg = run_dir / "mcp.json"
            cfg.write_text(json.dumps({"servers": {"tracker": {"command": "python", "args": [
                str(REPO_ROOT / "mcp_servers" / "tracker.py"), str(workdir / ".tracker" / "issues.json")]}}}))
            mcp_config = str(cfg)
        else:
            workdir = run_dir / "work"
            workdir.mkdir(parents=True, exist_ok=True)
        s = replace(self.base, workdir=str(workdir.resolve()), mcp_config=mcp_config or self.base.mcp_config,
                    verbose=False, **overrides)
        llm = self.llm_factory(s) if self.llm_factory else None
        sess = Session(sid, run_dir, s, llm)
        with self.lock:
            self.sessions[sid] = sess
        if body.get("message"):
            sess.send(body["message"])
        return {"id": f"sessions/{sid}", "workdir": str(workdir)}

    def session(self, sid: str) -> Session:
        sess = self.sessions.get(sid)
        if not sess:
            raise KeyError("сессия не активна на этом сервере (завершилась или сервер перезапускали)")
        return sess

    # ---------------------------------------------------------------- benchmarks
    def start_bench(self, body: dict) -> dict:
        modes = body.get("modes") or BENCH_MODES  # the UI always compares all modes
        unknown = [m for m in modes if m not in BENCH_MODES]
        if unknown:
            raise ValueError(f"неизвестные режимы {unknown}; доступны {BENCH_MODES}")
        args = ["--modes", ",".join(modes), "--repeats", str(int(body.get("repeats", 1))),
                "--context-window", str(int(body.get("context_window", 16384))),
                "--max-steps", str(int(body.get("max_steps", 100)))]
        if body.get("fake"):
            args.append("--fake")
        bid = _new_id()
        job = BenchJob(bid, self.runs / "bench" / bid, args)
        with self.lock:
            self.jobs[bid] = job
        return {"id": bid}

    def list_bench(self) -> list[dict]:
        out = []
        bench_root = self.runs / "bench"
        for d in sorted(bench_root.glob("*"), reverse=True) if bench_root.exists() else []:
            if not d.is_dir():
                continue
            job = self.jobs.get(d.name)
            meta = json.loads((d / "job.json").read_text()) if (d / "job.json").exists() else {}
            out.append({"id": d.name, "status": job.status if job else ("done" if (d / "results.md").exists() else "ended"),
                        "args": meta.get("args", []), "started": meta.get("started")})
        return out

    def bench_detail(self, bid: str) -> dict:
        d = self.run_dir(f"bench/{bid}")
        job = self.jobs.get(bid)
        log = (d / "bench.log").read_text(encoding="utf-8", errors="replace")[-6000:] if (d / "bench.log").exists() else ""
        runs = []
        for run in sorted(d.glob("*/run*")):
            res = run / "result.json"
            item = {"id": run.relative_to(self.runs).as_posix(), "mode": run.parent.name, "run": run.name}
            if res.exists():
                r = json.loads(res.read_text(encoding="utf-8"))
                item.update({k: r.get(k) for k in ("status", "score", "success", "steps", "prompt_tokens",
                                                     "completion_tokens", "cached_tokens_reported", "compactions", "cost_usd",
                                                     "prefix_breaks", "memory_accesses", "wall_time_s")})
            else:
                item["status"] = "running" if (run / "trace.jsonl").exists() else "pending"
            runs.append(item)
        results = (d / "results.md").read_text(encoding="utf-8") if (d / "results.md").exists() else ""
        status = job.status if job else ("done" if results else "ended")
        return {"id": bid, "status": status, "log": log, "runs": runs, "results_md": results}


class Handler(BaseHTTPRequestHandler):
    app: App  # set by make_server
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # quiet
        pass

    # ---------------------------------------------------------------- plumbing
    def _json(self, data, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, msg: str) -> None:
        self._json({"error": msg}, status)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _forbidden_request(self, method: str) -> str | None:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return "неверный заголовок Host"  # DNS rebinding: a foreign site resolving to 127.0.0.1
        if method == "POST" and self.headers.get("X-Harness-Token") != self.app.token:
            return "нет токена интерфейса"  # CSRF: other origins cannot read the token or send this header
        return None

    def _route(self, method: str) -> None:
        bad = self._forbidden_request(method)
        if bad:
            n = min(int(self.headers.get("Content-Length") or 0), 1 << 20)
            if n:
                self.rfile.read(n)  # drain the body, or the client sees a reset instead of the 403
            return self._error(403, bad)
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path.rstrip("/") or "/"
        app = self.app
        try:
            if method == "GET" and path == "/":
                body = (STATIC / "index.html").read_bytes().replace(b"__HARNESS_TOKEN__", app.token.encode())
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif method == "GET" and path == "/api/config":
                cfg = {f.name: getattr(app.base, f.name) for f in fields(app.base) if "key" not in f.name}
                self._json({"settings": cfg, "bench_modes": BENCH_MODES, "benchmark": _benchmark_info(),
                            "llm_configured": bool(app.base.model)})
            elif method == "GET" and path == "/api/runs":
                self._json(app.list_runs())
            elif method == "GET" and path == "/api/stream":
                self._stream(app.run_dir(q["run"]) / "trace.jsonl",
                             int(self.headers.get("Last-Event-ID") or q.get("from") or -1) + 1)
            elif method == "GET" and path == "/api/file":
                f = (app.run_dir(q["run"]) / q["path"]).resolve()
                if app.runs not in f.parents or f.suffix not in (".json", ".jsonl", ".md", ".txt", ".log"):
                    return self._error(403, "доступ запрещён")
                if not f.exists():
                    return self._error(404, "не найдено")
                self._json({"path": q["path"], "text": f.read_text(encoding="utf-8", errors="replace")[:2_000_000]})
            elif method == "POST" and path == "/api/sessions":
                self._json(app.create_session(self._body()))
            elif method == "POST" and (m := re.fullmatch(r"/api/sessions/([\w-]+)/(message|stop)", path)):
                sess = app.session(m.group(1))
                if m.group(2) == "stop":
                    sess.agent.stop()
                    self._json({"ok": True})
                else:
                    text = (self._body().get("text") or "").strip()
                    if not text:
                        return self._error(400, "пустое сообщение")
                    sess.send(text)
                    self._json({"ok": True})
            elif method == "GET" and path == "/api/bench":
                self._json(app.list_bench())
            elif method == "POST" and path == "/api/bench":
                self._json(app.start_bench(self._body()))
            elif method == "GET" and (m := re.fullmatch(r"/api/bench/([\w-]+)", path)):
                self._json(app.bench_detail(m.group(1)))
            elif method == "POST" and (m := re.fullmatch(r"/api/bench/([\w-]+)/stop", path)):
                job = app.jobs.get(m.group(1))
                if not job:
                    return self._error(404, "нет такой запущенной серии")
                job.stop()
                self._json({"ok": True})
            else:
                self._error(404, "не найдено")
        except KeyError as e:
            self._error(404, str(e.args[0]) if e.args else "не найдено")  # str(KeyError) adds quotes
        except FileNotFoundError:
            self._error(404, "файл не найден")
        except PermissionError as e:
            self._error(403, str(e))
        except (ValueError, RuntimeError) as e:
            self._error(409 if isinstance(e, RuntimeError) else 400, str(e))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _stream(self, trace: Path, start: int) -> None:
        """Server-Sent Events: one event per trace line, id = line number, follows the file like `tail -f`."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        pos, idx, buf, last_ping = 0, 0, b"", time.monotonic()
        try:
            while True:
                sent = False
                if trace.exists():
                    with trace.open("rb") as f:
                        f.seek(pos)
                        chunk = f.read()
                    if chunk:
                        pos += len(chunk)
                        buf += chunk
                        *lines, buf = buf.split(b"\n")
                        out = []
                        for line in lines:
                            if idx >= start and line.strip():
                                out.append(b"id: %d\ndata: %s\n\n" % (idx, line))
                            idx += 1
                        if out:
                            self.wfile.write(b"".join(out))
                            self.wfile.flush()
                            sent = True
                if not sent and time.monotonic() - last_ping > 10:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
                time.sleep(0.25)
        except OSError:  # client went away
            return

    def do_GET(self):  # noqa: N802
        self._route("GET")

    def do_POST(self):  # noqa: N802
        self._route("POST")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # the browser drops keep-alive / SSE sockets all the time (tab closed, reload, run switched): not an error
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)
    if os.name == "nt":
        # SO_REUSEADDR on Windows lets a second server bind a port that is already serving: refuse instead
        allow_reuse_address = False

        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


def make_server(app: App, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    return _Server((host, port), handler)
