"""A small Language Server Protocol adapter for Gulliver's scale lint (stdio).

    gulliver lsp

Speaks JSON-RPC 2.0 over stdin/stdout with Content-Length framing. Open buffers use the
same lint rules and ignores as `gulliver lint FILE`. On request, `textDocument/codeAction`
offers the exact same-rows edits verified by the file linter.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from .lint_report import HELP_URI, RULE_DOCS

if TYPE_CHECKING:
    from .lint_files import Edit, FileFinding, FileResult

SEVERITY = {"error": 1, "warn": 2, "info": 3}
SERVER_INFO = {"name": "gulliver-lsp", "version": "0.1.0"}


@dataclass(frozen=True)
class Document:
    text: str
    version: int | None = None


@dataclass
class Session:
    documents: dict[str, Document] = field(default_factory=dict)
    supports_document_changes: bool = False


def read_message(stream: Any) -> dict[str, Any] | None:
    length = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        if isinstance(line, bytes):
            line = line.decode("ascii", errors="replace")
        line = line.strip()
        if not line:
            break
        if line.lower().startswith("content-length:"):
            try:
                length = int(line.split(":", 1)[1].strip())
            except ValueError:
                return None
    if not length:
        return None
    body = stream.read(length)
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    try:
        return json.loads(body)
    except ValueError:
        return None


def write_message(stream: Any, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    stream.flush()


def _model_path(uri: str) -> Path:
    """Use the local model's path even if the file has never been saved."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return Path("untitled.sql")
    if parts.scheme != "file" or parts.netloc.lower() not in ("", "localhost"):
        return Path("untitled.sql")
    path = unquote(parts.path)
    # Editors may send either file:///C:/... or file:///c%3A/... on Windows.
    if sys.platform == "win32" and path.startswith("/") and path[2:3] == ":":
        path = path[1:]
    return Path(path) if path and "\x00" not in path else Path("untitled.sql")


def _lint_buffer(text: str, uri: str, config: Any, dialect: str, *, fix_range: dict | None = None) -> FileResult:
    from .lint_files import lint_file, load_lint_config

    line_range = None
    if fix_range is not None:
        line_range = (fix_range["start"]["line"] + 1, fix_range["end"]["line"] + 1)
    return lint_file(_model_path(uri), dialect=dialect, config=config or load_lint_config(), source=text,
                     with_fixes=fix_range is not None, line_range=line_range)


def _range(span: FileFinding | Edit, lines: list[str]) -> dict[str, Any]:
    """File columns count code points after the BOM. LSP counts UTF-16 units in the buffer."""
    def position(line: int, col: int) -> dict[str, int]:
        if line == 1 and lines[0].startswith("\ufeff"):
            col += 1
        prefix = lines[line - 1][:col - 1]
        return {"line": line - 1, "character": len(prefix.encode("utf-16-le")) // 2}

    return {"start": position(span.line, span.col), "end": position(span.end_line, span.end_col)}


def _diagnostic(finding: FileFinding, lines: list[str]) -> dict[str, Any]:
    item: dict[str, Any] = {
        "range": _range(finding, lines),
        "severity": SEVERITY.get(finding.severity, 3),
        "code": finding.rule,
        "source": "gulliver",
        "message": f"{finding.rule} {finding.name}: {finding.message}\nFix: {finding.fix}",
    }
    if finding.rule in RULE_DOCS:
        item["codeDescription"] = {"href": f"{HELP_URI}#{finding.rule.lower()}"}
    return item


def diagnostics_for(text: str, uri: str, config: Any = None, dialect: str = "duckdb") -> list[dict[str, Any]]:
    """Lint an in-memory SQL buffer and turn findings into LSP diagnostics."""
    result = _lint_buffer(text, uri, config, dialect)
    lines = text.split("\n")
    return [_diagnostic(f, lines) for f in result.findings]


def _overlaps(selection: dict, span: dict) -> bool:
    def point(pos: dict) -> tuple[int, int]:
        return pos["line"], pos["character"]

    start, end = point(selection["start"]), point(selection["end"])
    left, right = point(span["start"]), point(span["end"])
    if start == end:  # cursor
        return left <= start < right
    return start < right and left < end


def _code_actions(params: dict, session: Session, config: Any, dialect: str) -> list[dict]:
    identifier = params.get("textDocument") or {}
    uri = identifier.get("uri")
    doc = session.documents.get(uri)
    context = params.get("context") or {}
    only = context.get("only")
    if doc is None or not params.get("range") or (only is not None and "quickfix" not in only):
        return []
    # Standard codeAction requests carry only a URI. Honor an explicit version if supplied.
    if identifier.get("version") is not None and identifier["version"] != doc.version:
        return []

    text = doc.text
    result = _lint_buffer(text, uri, config, dialect, fix_range=params["range"])
    if not result.fixes:
        return []
    lines = text.split("\n")
    by_statement: dict[int, list[FileFinding]] = {}
    for finding in result.findings:
        by_statement.setdefault(finding.statement, []).append(finding)
    ignored = {(f.statement, f.rule) for f in result.ignored}
    actions = []
    for fix in result.fixes:
        # The file linter verifies all edits together. Never apply a subset or edit an ignored occurrence.
        if not fix.placed or not fix.edits or any((fix.statement, rule) in ignored for rule in fix.rules):
            continue
        related = [_diagnostic(f, lines) for f in by_statement[fix.statement] if f.rule in fix.rules]
        if not any(_overlaps(params["range"], d["range"]) for d in related):
            continue
        edits = [{"range": _range(e, lines), "newText": e.after} for e in fix.edits]
        edit: dict[str, Any]
        if session.supports_document_changes and doc.version is not None:
            target = {"uri": uri, "version": doc.version}
            edit = {"documentChanges": [{"textDocument": target, "edits": edits}]}
        else:
            edit = {"changes": {uri: edits}}
        actions.append({
            "title": f"Fix {', '.join(fix.rules)} in this statement (same rows)",
            "kind": "quickfix",
            "diagnostics": related,
            "edit": edit,
        })
    return actions


def handle(msg: dict[str, Any], session: Session, config: Any, dialect: str) -> list[dict[str, Any]]:
    """Return the messages to send for one request or notification."""
    method = msg.get("method")
    ident = msg.get("id")
    params = msg.get("params") or {}
    replies: list[dict[str, Any]] = []

    def respond(result: Any) -> None:
        if ident is not None:
            replies.append({"jsonrpc": "2.0", "id": ident, "result": result})

    if method == "initialize":
        workspace = (params.get("capabilities") or {}).get("workspace") or {}
        session.supports_document_changes = (workspace.get("workspaceEdit") or {}).get("documentChanges", False)
        respond({
            "capabilities": {
                "textDocumentSync": {"openClose": True, "change": 1, "save": {"includeText": False}},
                "codeActionProvider": {"codeActionKinds": ["quickfix"]},
            },
            "serverInfo": SERVER_INFO,
        })
    elif method == "initialized" or method == "shutdown":
        respond(None)
    elif method == "exit":
        return replies
    elif method == "textDocument/codeAction":
        respond(_code_actions(params, session, config, dialect))
    elif method in ("textDocument/didOpen", "textDocument/didChange", "textDocument/didSave"):
        item = params.get("textDocument") or {}
        uri = item.get("uri", "")
        version = item.get("version")
        if method == "textDocument/didOpen":
            session.documents[uri] = Document(item.get("text", ""), version)
        elif method == "textDocument/didChange":
            current = session.documents.get(uri)
            changes = params.get("contentChanges")
            if current is None or not changes or "text" not in changes[-1]:
                return replies
            if current.version is not None and version is not None and version <= current.version:
                return replies
            # Full sync: the last change contains the complete text at this version.
            session.documents[uri] = Document(changes[-1]["text"], version)
        if uri in session.documents:
            text = session.documents[uri].text
            replies.append({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                            "params": {"uri": uri, "diagnostics": diagnostics_for(text, uri, config, dialect)}})
    elif method == "textDocument/didClose":
        uri = (params.get("textDocument") or {}).get("uri", "")
        session.documents.pop(uri, None)
        replies.append({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                        "params": {"uri": uri, "diagnostics": []}})
    elif ident is not None:
        replies.append({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return replies


def run_lsp(dialect: str = "duckdb") -> int:
    from .lint_files import load_lint_config

    try:
        config = load_lint_config()
    except Exception:
        config = None
    session = Session()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        msg = read_message(stdin)
        if msg is None:
            return 0
        for reply in handle(msg, session, config, dialect):
            write_message(stdout, reply)
        if msg.get("method") == "exit":
            return 0
