"""UI server: sessions over HTTP, SSE trace stream, archive files, path safety."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from harness.compaction import SUMMARY_INSTRUCTIONS
from harness.config import Settings
from harness.ui.server import App, make_server

from conftest import ROOT, FakeLLM, call


def policy(msgs, tools, n):
    if SUMMARY_INSTRUCTIONS in (msgs[-1].get("content") or ""):
        return "## Done so far\nstuff"
    if msgs[-1]["role"] == "user" and "again" in (msgs[-1]["content"] or ""):
        return "second turn ok"
    if n <= 10:
        return [call("bash", f"c{n}", command=f"python -c \"print('z' * 3000)\" && echo {n}")]
    return "first turn ok"


@pytest.fixture
def server(tmp_path):
    base = Settings(model="fake", sandbox="none", context_window=8000, max_tokens=500, tool_output_max_tokens=1000,
                    skills_dir=str(ROOT / "skills"), verbose=False)
    app = App(tmp_path / "runs", base, llm_factory=lambda s: FakeLLM(policy))
    srv = make_server(app, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    TOKEN["t"] = app.token
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    for s in app.sessions.values():
        s.agent.close()


TOKEN = {}


def req(url, body=None, token=True):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token and TOKEN:
        headers["X-Harness-Token"] = TOKEN["t"]
    r = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(r, timeout=10) as resp:
        return json.loads(resp.read())


def stream_until(url, kind, count=1, timeout=30):
    events, seen = [], 0
    deadline = time.time() + timeout
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        while time.time() < deadline:
            line = resp.readline().decode()
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                events.append(ev)
                if ev["kind"] == kind:
                    seen += 1
                    if seen >= count:
                        return events
    raise AssertionError(f"no {kind} in stream: {[e['kind'] for e in events]}")


def test_session_chat_and_trace_stream(server):
    app, base = server
    assert "Наблюдение за агентом" in urllib.request.urlopen(base + "/").read().decode()
    info = req(base + "/api/config")["benchmark"]
    assert info["task"].startswith("В текущей рабочей папке") and len(info["checks"]) == 13
    sid = req(base + "/api/sessions", {"workspace": "empty", "message": "start working"})["id"]
    events = stream_until(f"{base}/api/stream?run={sid}", "turn_end")
    kinds = [e["kind"] for e in events]
    assert "compaction" in kinds and "tool_call" in kinds and kinds[0] == "run_start"
    runs = req(base + "/api/runs")
    assert any(r["id"] == sid and r["interactive"] for r in runs)
    # second turn in the same session
    req(f"{base}/api/{sid}/message", {"text": "again please"})
    events = stream_until(f"{base}/api/stream?run={sid}", "turn_end", count=2)
    assert events[-1]["final"] == "second turn ok"
    comp = next(e for e in events if e["kind"] == "compaction")
    archive = req(f"{base}/api/file?run={sid}&path={comp['archive']}")
    assert json.loads(archive["text"])


def test_rejects_path_traversal_and_bad_input(server):
    app, base = server
    with pytest.raises(urllib.error.HTTPError) as e:  # CSRF: a POST without the page's token
        req(base + "/api/sessions", {"workspace": "empty"}, token=False)
    assert e.value.code == 403
    page = urllib.request.urlopen(base + "/").read().decode()
    assert app.token in page and "__HARNESS_TOKEN__" not in page
    r = urllib.request.Request(base + "/api/runs", headers={"Host": "evil.example:80"})
    with pytest.raises(urllib.error.HTTPError) as e:  # DNS rebinding: foreign Host header
        urllib.request.urlopen(r)
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:
        req(f"{base}/api/stream?run=../../etc")
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:
        req(base + "/api/sessions", {"workspace": "path", "workdir": "Z:/definitely/missing"})
    assert e.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as e:
        req(base + "/api/sessions", {"workspace": "empty", "extra_body": '{"model": "other"}'})
    assert e.value.code == 400 and "HARNESS_EXTRA_BODY" in e.value.read().decode()
    with pytest.raises(urllib.error.HTTPError) as e:
        req(base + "/api/bench", {"modes": ["nope"]})
    assert e.value.code == 400


def test_client_disconnects_are_not_logged_as_errors(capsys):
    from harness.ui.server import App, make_server
    srv = make_server(App.__new__(App), port=0)
    try:
        for exc in (ConnectionAbortedError(10053, "aborted"), ConnectionResetError(10054, "reset")):
            try:
                raise exc
            except OSError:
                srv.handle_error(None, ("127.0.0.1", 1))
        assert "Traceback" not in capsys.readouterr().err
        try:
            raise ValueError("real bug")
        except ValueError:
            srv.handle_error(None, ("127.0.0.1", 1))
        assert "real bug" in capsys.readouterr().err   # real errors are still reported
    finally:
        srv.server_close()
