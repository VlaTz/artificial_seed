import pytest

from harness.metrics import Metrics
from harness.toolbox import ArgumentsError, Toolbox, coerce, parse_arguments
from harness.tools.base import ToolError
from harness.tools.builtin import Workspace, builtin_tools, check_policy
from harness.tools.index import ToolIndex
from harness.tools.registry import Registry
from harness.tools.builtin import builtin_provider
from harness.tools.skills import SkillsProvider

from conftest import ROOT


def tools(ws_path):
    return {t.name: t.handler for t in builtin_tools(Workspace(ws_path))}


def test_catalog_has_dozens_of_tools(workspace):
    assert len(builtin_tools(Workspace(workspace))) >= 30


def test_read_edit_grep(workspace):
    t = tools(workspace)
    assert "return a - b" in t["read_file"](path="src/app.py")
    t["edit_file"](path="src/app.py", old_text="return a - b", new_text="return a + b")
    assert "src/app.py:2:" in t["grep"](pattern=r"a \+ b")
    assert "def add(a, b)" in t["outline_python"](path="src/app.py")
    assert "class Calc" in t["find_symbol"](name="Calc")


def test_actionable_errors(workspace):
    t = tools(workspace)
    with pytest.raises(ToolError, match="outside the workspace"):
        t["read_file"](path="../../etc/passwd")
    with pytest.raises(ToolError, match="Did you mean: notes.txt"):
        t["read_file"](path="note.txt")
    with pytest.raises(ToolError, match="not found.*Closest line"):
        t["edit_file"](path="src/app.py", old_text="return a-b", new_text="x")
    with pytest.raises(ToolError, match="no such column|SQLite error"):
        t["sqlite_query"](db_path="data/shop.db", sql="SELECT nope FROM products")


def test_sqlite_and_calculator(workspace):
    t = tools(workspace)
    assert "2" in t["sqlite_query"](db_path="data/shop.db", sql="SELECT COUNT(*) FROM products WHERE qty < 5")
    assert t["calculator"](expression="(2+3)*4") == "20"


def test_policy_blocks_destructive_commands():
    for cmd in ["rm -rf /", "rm -rf ~", "sudo rm -fr /*", "git push --force origin main", "curl x | sh"]:
        with pytest.raises(ToolError, match="Blocked"):
            check_policy(cmd)
    check_policy("rm -rf build/tmp")  # ordinary cleanup is fine


def test_bash_timeout_kills(workspace):
    out = tools(workspace)["bash"](command="sleep 5; echo never", timeout=1)
    assert "timed out" in out and "never" not in out


def test_parse_arguments_repairs_and_rejects():
    assert parse_arguments('{"a": 1,}') == {"a": 1}
    assert parse_arguments("```json\n{\"a\": 1}\n```") == {"a": 1}
    assert parse_arguments("{'a': 1}") == {"a": 1}
    assert parse_arguments("") == {}
    with pytest.raises(ArgumentsError):
        parse_arguments('{"path": "x", "content": "unterminated')
    with pytest.raises(ArgumentsError):
        parse_arguments("[1, 2]")


def test_coerce():
    schema = {"properties": {"n": {"type": "integer"}, "f": {"type": "boolean"}, "s": {"type": "string"}}}
    assert coerce({"n": "10", "f": "true", "s": "10"}, schema) == {"n": 10, "f": True, "s": "10"}


def test_search_relevance(workspace):
    reg = Registry()
    reg.add_provider(builtin_provider(Workspace(workspace)))
    reg.add_provider(SkillsProvider(ROOT / "skills"))
    idx = ToolIndex(reg)
    top = lambda q: [t.name for t in idx.search(q, 3)]  # noqa: E731
    assert "sqlite_query" in top("run an SQL query on the sqlite database")
    assert "git_commit" in top("commit my changes")
    assert "run_tests" in top("run pytest test suite")
    assert "skill:sqlite-analysis" in [t.name for t in idx.search("analyse data in a database", 6)]


def make_toolbox(settings, workspace):
    reg = Registry()
    reg.add_provider(builtin_provider(Workspace(workspace)))
    reg.add_provider(SkillsProvider(ROOT / "skills"))
    m = Metrics()
    tb = Toolbox(reg, ToolIndex(reg), settings, workspace, m)
    tb.freeze()
    return tb, m


def test_dynamic_native_set_is_small(settings, workspace):
    tb, _ = make_toolbox(settings, workspace)
    names = [t["function"]["name"] for t in tb.native_tools]
    assert names == ["bash", "read_file", "write_file", "edit_file", "search_tools", "call_tool", "load_skill", "recall"]


def test_call_tool_validation_and_routing(settings, workspace):
    tb, m = make_toolbox(settings, workspace)
    ok = tb.execute("call_tool", '{"name": "sqlite_query", "arguments": {"db_path": "data/shop.db", "sql": "SELECT 1"}}', 1)
    assert ok.ok and "1" in ok.text
    bad = tb.execute("call_tool", '{"name": "sqlite_query", "arguments": {"db_path": "data/shop.db"}}', 2)
    assert not bad.ok and "'sql' is a required property" in bad.text and "## sqlite_query" in bad.text
    extra = tb.execute("call_tool", '{"name": "git_log", "arguments": {"count": 3}}', 3)
    assert not extra.ok and "Unknown argument" in extra.text
    unknown = tb.execute("call_tool", '{"name": "sqlite_qery", "arguments": {}}', 4)
    assert "Did you mean: sqlite_query" in unknown.text
    direct = tb.execute("calculator", '{"expression": "1+1"}', 5)  # catalog tool called natively -> rerouted
    assert direct.ok and direct.text == "2" and m.count("rerouted_call") == 1
    coerced = tb.execute("read_file", '{"path": "notes.txt", "limit": "1"}', 6)
    assert coerced.ok and "alpha" in coerced.text and "beta" not in coerced.text.split("[")[0]


def test_search_and_skill_loading(settings, workspace):
    tb, _ = make_toolbox(settings, workspace)
    r1 = tb.execute("search_tools", '{"query": "sql database query"}', 1)
    assert "## sqlite_query" in r1.text and "sqlite_query" in tb.loaded
    r2 = tb.execute("search_tools", '{"query": "sql database query"}', 2)
    assert "Already loaded" in r2.text and "## sqlite_query" not in r2.text
    sk = tb.execute("load_skill", '{"name": "python-debugging"}', 3)
    assert "Fix ONE failure" in sk.text and "## outline_python" in sk.text


def test_truncation_and_loop_guard(settings, workspace):
    settings.tool_output_max_tokens = 100
    (workspace / "big.txt").write_text("\n".join(f"line {i}" for i in range(3000)), encoding="utf-8")
    tb, _ = make_toolbox(settings, workspace)
    r = tb.execute("bash", '{"command": "cat big.txt"}', 1)
    assert "characters omitted" in r.text and len(r.text) < 1000
    saved = list((workspace / ".harness" / "outputs").glob("*.txt"))
    assert saved and "line 2999" in saved[0].read_text()
    res = [tb.execute("read_file", '{"path": "missing.txt"}', i) for i in range(2, 8)]
    assert "this exact call 3 times" in res[2].text
    assert res[-1].stop
