"""Tests for the stdio language server: protocol framing and diagnostic parity with `lint_file`."""

from __future__ import annotations

import json
import subprocess
import sys
import time

import duckdb
import pytest

from gulliver.lint_files import LintConfig, lint_file
from gulliver.lsp import Document, Session, _lint_buffer, diagnostics_for, handle, read_message

URI = "file:///tmp/q.sql"
SQL = "select id from users where id in (select distinct user_id from events);"


def _rpc(method: str, params: dict | None = None, ident: int | None = None) -> dict:
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if ident is not None:
        msg["id"] = ident
    return msg


def _frame(msg: dict) -> bytes:
    body = json.dumps(msg).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def _buffer(sql):
    return Session({URI: Document(sql)})


def _actions(session, selection, diagnostics=(), only=None, config=None, version=None):
    context = {"diagnostics": list(diagnostics)}
    if only is not None:
        context["only"] = only
    params = {"textDocument": {"uri": URI}, "range": selection, "context": context}
    if version is not None:
        params["textDocument"]["version"] = version
    reply, = handle(_rpc("textDocument/codeAction", params, ident=8), session, config or LintConfig(), "duckdb")
    assert reply["id"] == 8
    return reply["result"]


def test_diagnostics_match_lint_file(tmp_path):
    sql = "select * from users where lower(email) = 'a@b.com'\n"
    file = tmp_path / "q.sql"
    file.write_text(sql, encoding="utf-8")
    found = lint_file(file, dialect="duckdb", config=LintConfig(), with_fixes=False)
    expected = [(f.rule, f.line - 1, f.col - 1, f.severity) for f in found.findings]
    got = diagnostics_for(sql, "file:///tmp/q.sql")
    assert [(d["code"], d["range"]["start"]["line"], d["range"]["start"]["character"],
             {1: "error", 2: "warn", 3: "info"}[d["severity"]]) for d in got] == expected
    assert all("codeDescription" in d for d in got)


def test_dbt_buffer_uses_model_name_and_project_path(tmp_path):
    project = tmp_path / "shop #1"
    model = project / "models" / "Orders.sql"
    model.parent.mkdir(parents=True)
    (project / "dbt_project.yml").write_text("name: shop\nversion: '1.0'\nvars:\n  id_column: order_id\n",
                                              encoding="utf-8")
    sql = "select id from users where id in (select distinct {{ var('id_column', 'id') }} from {{ this }});"
    model.write_text(sql, encoding="utf-8")
    expected = lint_file(model)
    finding = next(f for f in expected.findings if f.rule == "GV034")
    assert "order_id" in finding.message and "orders" in finding.message

    # The editor can be ahead of disk, including when the entire buffer was deleted.
    model.write_text("select * from stale_table", encoding="utf-8")
    uri = model.as_uri()
    if sys.platform == "win32":
        uri = uri.replace(model.drive, model.drive[0] + "%3A")
    selection = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": len(sql)}}
    assert _lint_buffer(sql, uri, LintConfig(), "duckdb", fix_range=selection) == expected
    assert any(finding.message in d["message"] for d in diagnostics_for(sql, uri))
    assert diagnostics_for("", uri) == []
    assert model.read_text(encoding="utf-8") == "select * from stale_table"


def test_lifecycle_publishes_and_clears_diagnostics():
    session = Session()
    cfg = LintConfig()
    init = handle(_rpc("initialize", ident=1), session, cfg, "duckdb")
    assert init[0]["result"]["capabilities"]["textDocumentSync"]["change"] == 1
    assert init[0]["result"]["capabilities"]["codeActionProvider"]["codeActionKinds"] == ["quickfix"]

    uri = "file:///tmp/q.sql"
    opened = handle(_rpc("textDocument/didOpen", {"textDocument": {"uri": uri, "text": "select * from t"}}),
                    session, cfg, "duckdb")
    assert opened[0]["method"] == "textDocument/publishDiagnostics"
    assert opened[0]["params"]["diagnostics"]
    assert session.documents[uri].text == "select * from t"

    changed = handle(_rpc("textDocument/didChange", {"textDocument": {"uri": uri},
                                                     "contentChanges": [{"text": "select 1"}]}),
                     session, cfg, "duckdb")
    assert changed[0]["params"]["diagnostics"] == []

    saved = handle(_rpc("textDocument/didSave", {"textDocument": {"uri": uri}}), session, cfg, "duckdb")
    assert saved[0]["params"]["diagnostics"] == []

    closed = handle(_rpc("textDocument/didClose", {"textDocument": {"uri": uri}}), session, cfg, "duckdb")
    assert closed[0]["params"]["diagnostics"] == []
    assert uri not in session.documents


def test_quick_fix_matches_published_finding_and_preserves_rows():
    session = Session()
    opened = _rpc("textDocument/didOpen", {"textDocument": {"uri": URI, "text": SQL, "version": 1}})
    published, = handle(opened, session, LintConfig(), "duckdb")
    diagnostics = published["params"]["diagnostics"]
    finding = next(d for d in diagnostics if d["code"] == "GV034")
    action, = _actions(session, finding["range"], [finding], only=["quickfix"])
    assert action["kind"] == "quickfix"
    assert action["diagnostics"] == [finding]
    assert set(action["edit"]["changes"]) == {URI}
    edit, = action["edit"]["changes"][URI]
    start, end = edit["range"]["start"], edit["range"]["end"]
    assert start == finding["range"]["start"]
    assert SQL[start["character"]:end["character"]] == "id in (select distinct user_id from events)"
    fixed = SQL[:start["character"]] + edit["newText"] + SQL[end["character"]:]
    assert session.documents[URI].text == SQL
    assert diagnostics_for(fixed, URI) == [d for d in diagnostics if d != finding]
    with duckdb.connect() as db:
        db.execute("create table users as select * from (values (1), (1), (2), (null)) u(id)")
        db.execute("create table events as select * from (values (1), (1), (null)) e(user_id)")
        assert db.execute(SQL).fetchall() == db.execute(fixed).fetchall() == [(1,), (1,)]

    changed = _rpc("textDocument/didChange", {"textDocument": {"uri": URI, "version": 2},
                                              "contentChanges": [{"text": fixed}]})
    handle(changed, session, LintConfig(), "duckdb")
    assert _actions(session, finding["range"], [finding]) == []
    assert _actions(Session(), finding["range"], [finding]) == []


def test_versioned_actions_follow_full_sync_and_reject_stale_requests():
    session = Session(supports_document_changes=True)
    cfg = LintConfig()
    opened = _rpc("textDocument/didOpen", {"textDocument": {"uri": URI, "text": SQL, "version": 0}})
    published, = handle(opened, session, cfg, "duckdb")
    selection = next(d["range"] for d in published["params"]["diagnostics"] if d["code"] == "GV034")
    first, = _actions(session, selection)
    original, = first["edit"]["documentChanges"]
    assert original["textDocument"] == {"uri": URI, "version": 0}

    sql = SQL[:-1] + " or id in (select distinct user_id from visits);"
    changed = _rpc("textDocument/didChange", {"textDocument": {"uri": URI, "version": 3},
                                              "contentChanges": [{"text": sql}]})
    handle(changed, session, cfg, "duckdb")
    handle(_rpc("textDocument/didSave", {"textDocument": {"uri": URI}}), session, cfg, "duckdb")
    assert _actions(session, selection, version=0) == []
    latest, = _actions(session, selection, version=3)
    assert set(latest["edit"]) == {"documentChanges"}
    group, = latest["edit"]["documentChanges"]
    assert group["textDocument"] == {"uri": URI, "version": 3}
    assert len(group["edits"]) == 2
    assert original["textDocument"]["version"] == 0

    stale = _rpc("textDocument/didChange", {"textDocument": {"uri": URI, "version": 2},
                                            "contentChanges": [{"text": "select 1"}]})
    assert handle(stale, session, cfg, "duckdb") == []
    assert _actions(session, selection) == [latest]
    handle(_rpc("textDocument/didClose", {"textDocument": {"uri": URI}}), session, cfg, "duckdb")
    assert _actions(session, selection) == []


def test_code_action_scopes_to_cursor_and_keeps_verified_statement_edits_together():
    sql = SQL + "\n" + SQL[:-1] + " or id in (select distinct user_id from visits);"
    first, second, third = [d for d in diagnostics_for(sql, URI) if d["code"] == "GV034"]
    cursor = second["range"]["start"]
    selection = {"start": cursor, "end": cursor}
    action, = _actions(_buffer(sql), selection)
    assert action["diagnostics"] == [second, third]
    edits = action["edit"]["changes"][URI]
    assert [e["range"]["start"] for e in edits] == [d["range"]["start"] for d in (second, third)]
    assert _actions(_buffer(sql), selection, only=["source.fixAll"]) == []
    assert _actions(_buffer(sql), {"start": first["range"]["end"], "end": cursor}) == []


def test_selection_checks_whole_statement_with_file_context(tmp_path):
    sql = ("-- gulliver: ignore-file GV002\n"
           "select '-- gulliver: ignore-file GV034';\n"
           + SQL + "\n" + SQL.replace("distinct ", "\n  distinct "))
    file = tmp_path / "q.sql"
    file.write_text(sql, encoding="utf-8", newline="")
    full = lint_file(file)
    selected = lint_file(file, line_range=(5, 5))
    assert selected.statements == 1
    assert [(f.statement, f.rule) for f in selected.findings] == [(3, "GV034")]
    assert selected.fixes == [full.fixes[1]]
    cursor = {"line": 4, "character": 2}
    action, = _actions(_buffer(sql), {"start": cursor, "end": cursor})
    assert action["diagnostics"] == diagnostics_for(sql, URI)[-1:]
    assert action["edit"]["changes"][URI][0]["range"]["start"]["line"] == 3


def test_code_action_uses_utf16_and_original_line_endings():
    prefix = "\ufeffselect '\U0001f600', id from users where "
    sql = prefix + "id in (select distinct user_id\r\nfrom events);"
    finding = next(d for d in diagnostics_for(sql, URI) if d["code"] == "GV034")
    action, = _actions(_buffer(sql), finding["range"])
    edit, = action["edit"]["changes"][URI]
    assert finding["range"]["start"] == {"line": 0, "character": len(prefix) + 1}
    assert edit["range"] == {"start": finding["range"]["start"], "end": {"line": 1, "character": len("from events)")}}


@pytest.mark.parametrize("sql", [
    "select * from users where year(ts) = 2023 and id not in (select user_id from events)",
    SQL.replace("events)", "events limit 1)"),
    SQL.replace("distinct", "distinct /* keep me */"),
    SQL.replace("events", "{{ ref('events') }}"),
    "-- gulliver: ignore GV034\n" + SQL,
    SQL[:-1] + "\nor id in (select distinct user_id from visits) -- gulliver: ignore GV034",
])
def test_no_code_actions_for_unproven_unplaced_or_ignored_rewrites(sql):
    selection = {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 100}}
    assert _actions(_buffer(sql), selection) == []


def test_code_action_respects_disabled_rules():
    finding = next(d for d in diagnostics_for(SQL, URI) if d["code"] == "GV034")
    config = LintConfig(disable=frozenset({"GV034"}))
    assert _actions(_buffer(SQL), finding["range"], [finding], config=config) == []


def test_unknown_method_returns_error():
    replies = handle(_rpc("textDocument/formatting", ident=7), Session(), LintConfig(), "duckdb")
    assert replies[0]["error"]["code"] == -32601


@pytest.mark.parametrize(("document_changes", "version"), [(True, 7), (False, 7), (True, None)])
def test_stdio_server_roundtrip(document_changes, version):
    cursor = {"line": 0, "character": SQL.index("distinct")}
    capabilities = {"workspace": {"workspaceEdit": {"documentChanges": document_changes}}}
    item = {"uri": URI, "text": SQL}
    if version is not None:
        item["version"] = version
    payload = (
        _frame(_rpc("initialize", {"capabilities": capabilities}, ident=1))
        + _frame(_rpc("textDocument/didOpen", {"textDocument": item}))
        + _frame(_rpc("textDocument/codeAction", {"textDocument": {"uri": URI},
                                                  "range": {"start": cursor, "end": cursor},
                                                  "context": {"diagnostics": []}}, ident=2))
        + _frame(_rpc("exit"))
    )
    proc = subprocess.run([sys.executable, "-m", "gulliver.cli", "lsp"], input=payload,
                          capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    import io

    stream = io.BytesIO(proc.stdout)
    first = read_message(stream)
    second = read_message(stream)
    assert first["id"] == 1 and "capabilities" in first["result"]
    assert second["method"] == "textDocument/publishDiagnostics"
    finding = next(d for d in second["params"]["diagnostics"] if d["code"] == "GV034")
    third = read_message(stream)
    assert third["id"] == 2
    action, = third["result"]
    assert action["diagnostics"] == [finding]
    if document_changes and version is not None:
        change, = action["edit"]["documentChanges"]
        assert change["textDocument"] == {"uri": URI, "version": version}
        assert change["edits"]
    else:
        assert set(action["edit"]) == {"changes"}
        assert action["edit"]["changes"][URI]


def test_thousand_line_buffer_is_fast():
    sql = "\n".join(f"select * from users where id = {i};" for i in range(1000))
    start = time.perf_counter()
    diagnostics = diagnostics_for(sql, "file:///tmp/big.sql")
    elapsed = time.perf_counter() - start
    assert diagnostics
    assert elapsed < 3.0, f"1000-line lint took {elapsed:.2f}s"
