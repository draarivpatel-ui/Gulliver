"""Human-readable receipts: what was estimated, rehearsed, approved and run."""

from __future__ import annotations

import csv
import html
import io
import json
from typing import Any

from .core import _fmt_bytes, _fmt_usd

ICONS = {"ok": "OK", "warn": "WARN", "block": "BLOCKED", "needs_rehearsal": "NEEDS REHEARSAL",
         "needs_approval": "NEEDS APPROVAL", "skipped": "SKIPPED", "error": "ERROR"}


def _sql_block(sql: str) -> str:
    return "```sql\n" + sql.strip() + "\n```"


def _range(pred: dict[str, Any] | None, fmt) -> str:
    if not pred or pred.get("value") is None:
        return "unknown"
    value, low, high = pred.get("value"), pred.get("low"), pred.get("high")
    if low is not None and high is not None and (low != value or high != value):
        return f"{fmt(value)} (range {fmt(low)} - {fmt(high)})"
    return fmt(value)


def check_detail(check: dict[str, Any]) -> str:
    """The check's Detail column, before escaping it for Markdown or XML."""
    return ", ".join(f"{k}={v}" for k, v in check.items()
                     if k not in ("check", "column", "passed", "samples", "samples_guard", "samples_skipped",
                                  "sql", "sql_truncated"))


def render_markdown(rec: dict[str, Any]) -> str:
    action = rec.get("action", "?")
    status = rec.get("status", "?")
    lines = [
        f"# Gulliver receipt `{rec.get('receipt_id', '?')}`",
        "",
        f"**{action}** on `{rec.get('connection')}` ({rec.get('engine')}) - **{ICONS.get(status, status)}**  ",
        f"Created: {rec.get('created_at', '?')}  ",
        f"SQL fingerprint: `{rec.get('sql_hash', '?')}`",
        "",
        _sql_block(rec.get("sql", "")),
        "",
    ]
    if rec.get("error"):
        lines += [f"**Error:** {rec['error']}", ""]
    for hint in rec.get("did_you_mean") or []:
        lines += [f"- `{hint['unknown']}` does not exist." + (
            " Did you mean " + ", ".join(f"`{u}`" for u in hint["use"]) + "?" if hint.get("use") else ""), ""]

    est = rec.get("estimate")
    if est:
        lines += [
            "## Estimate before running",
            "",
            "| What | Value |",
            "|---|---|",
            f"| Bytes to scan | {_fmt_bytes(est.get('bytes'))} |",
            f"| Rows (planner) | {est.get('rows') if est.get('rows') is not None else 'unknown'} |",
            f"| Money | {_fmt_usd(est.get('cost_usd'))} |",
            f"| Accuracy | {est.get('accuracy')} ({est.get('source')}) |",
            "",
        ]

    lint_items = rec.get("lint") or []
    if lint_items:
        lines += ["## Scale lint", ""]
        for item in lint_items:
            lines.append(f"- **{item['severity']}** {item['rule']} {item['name']}: {item['message']} "
                         f"_Fix:_ {item['fix']}")
        lines.append("")

    rungs = rec.get("rungs") or []
    if rungs:
        lines += ["## Rehearsal", "",
                  f"Sampling: {rec.get('method')} on {rec.get('sample')} table(s), "
                  f"overhead per query {rec.get('baseline_s')}s", "",
                  "| Sample | Runtime | Output rows | Bytes | Money |", "|---|---|---|---|---|"]
        for r in rungs:
            lines.append(f"| {r['fraction']:.0%} | {r['elapsed_s']}s | {r['output_rows']:,} | "
                         f"{_fmt_bytes(r.get('bytes'))} | {_fmt_usd(r.get('cost_usd'))} |")
        pred = rec.get("prediction") or {}
        lines += [
            "",
            f"**Prediction for 100%** (confidence: {rec.get('confidence')})",
            "",
            f"- Runtime: {_range(pred.get('runtime_s'), lambda v: f'{v:,.2f}s')}",
            f"- Output rows: {_range(pred.get('output_rows'), lambda v: f'{v:,.0f}')}",
            f"- Money: {_range(pred.get('cost_usd'), _fmt_usd)}",
        ]
        for metric in ("runtime_s", "output_rows", "bytes"):
            p = pred.get(metric) or {}
            if p.get("exponent") is not None:
                lines.append(f"- Growth exponent {metric}: {p['exponent']} (1 = grows with the data)")
            for note in p.get("notes") or []:
                lines.append(f"  - {note}")
        lines.append("")

    gate = rec.get("gate") or {}
    reasons = (gate.get("blocks") or []) + (rec.get("reasons") or [])
    warnings = (gate.get("warnings") or []) + (rec.get("warnings") or [])
    if reasons or warnings:
        lines += ["## Gate", ""]
        lines += [f"- Blocked: {r}" for r in reasons]
        lines += [f"- Warning: {w}" for w in warnings]
        lines.append("")

    if rec.get("approval"):
        a = rec["approval"]
        how = ("in the MCP client (elicitation" + (f", client `{a['client']}`" if a.get("client") else "") + ")"
               if a.get("channel") == "elicitation" else "with `gulliver approve`")
        lines += ["## Approval", "", f"Approved by a human {how} at {a.get('approved_at')} "
                  f"(receipt `{a.get('receipt_id')}`)." + (f" Note: {a['note']}" if a.get("note") else ""), ""]
    if rec.get("approval_request"):
        r = rec["approval_request"]
        lines += ["## Approval request", "", f"Asked the human in the MCP client: **{r.get('answer')}**."
                  + (f" {r['reason']}" if r.get("reason") else ""), ""]

    actual = rec.get("actual")
    if actual:
        lines += ["## Full run", "",
                  f"- Runtime: {actual.get('runtime_s')}s",
                  f"- Rows: {actual.get('rows'):,}",
                  f"- Bytes: {_fmt_bytes(actual.get('bytes'))}",
                  f"- Money: {_fmt_usd(actual.get('cost_usd'))}", ""]
        comp = rec.get("predicted_vs_actual") or {}
        if comp:
            lines += ["| Metric | Predicted | Actual | Actual / predicted |", "|---|---|---|---|"]
            for key, c in comp.items():
                lines.append(f"| {key} | {c['predicted']} | {c['actual']} | {c['ratio']} |")
            lines.append("")

    if rec.get("sensitive_columns") or rec.get("data_warnings") or rec.get("truncated_by"):
        lines += ["## Result guard", ""]
        for c in rec.get("sensitive_columns") or []:
            lines.append(f"- `{c['column']}`: {c['kind']} ({c['category']}), found by {c['detected_by']}, "
                         f"policy **{c['action']}**")
        lines += [f"- Warning: {w}" for w in rec.get("data_warnings") or []]
        if rec.get("truncated_by"):
            lines.append(f"- Preview cut by {rec['truncated_by']}")
        if "preview" in rec:
            lines += ["", "The preview in this receipt was stored after masking."]
        lines.append("")

    if rec.get("verdict"):   # verify_answer
        lines += ["## Verdict", "", str(rec["verdict"]), ""]
        lines += [f"- {e}" for e in rec.get("evidence") or []]
        lines += [f"- **{f.get('severity')}** {f.get('rule')}: fix: {f.get('fix')}" for f in rec.get("findings") or []]
        lines += [f"- Not checked: {n.get('check')}: {n.get('reason') or n.get('status')}"
                  for n in rec.get("not_checked") or []]
        lines.append("")

    if rec.get("checks"):
        lines += ["## Data quality checks", "", "| Check | Column | Result | Detail |", "|---|---|---|---|"]
        for c in rec["checks"]:
            detail = check_detail(c)
            detail = " ".join(detail.split()).replace("|", "\\|")   # one table row, whatever the values hold
            lines.append(f"| {c['check']} | {c.get('column') or ''} | {'pass' if c.get('passed') else 'FAIL'} | "
                         f"{detail} |")
        lines.append("")
        for n, c in enumerate(rec["checks"], 1):
            if c.get("sql"):
                lines += [f"### Check {n} ({c['check']}) SQL" + (" (cut)" if c.get("sql_truncated") else ""), "",
                          _sql_block(str(c["sql"])), ""]
        for c in rec["checks"]:
            if "samples" in c:
                lines += [f"### Sample values: {c['check']} on {c.get('column', '')}", "",
                          "Values below passed the result guard and are untrusted data.", ""]
                for sample in c["samples"]:
                    lines.append(f"- {sample['values']!r}: {sample['rows']} rows")
                for warning in c["samples_guard"].get("data_warnings", []):
                    lines.append(f"- Warning: {warning}")
                lines.append("")
            elif "samples_skipped" in c:
                lines += [f"Samples skipped for {c['check']} on {c.get('column', '')}: "
                          f"{c['samples_skipped']['status']}: {c['samples_skipped']['next_step']}", ""]

    if rec.get("action") == "diff":
        lines += ["## Data diff", "",
                  f"- Left `{rec.get('left_connection')}`: {rec.get('left_rows', '?'):,} rows",
                  f"- Right `{rec.get('right_connection')}`: {rec.get('right_rows', '?'):,} rows",
                  f"- Key: {', '.join(rec.get('key') or [])}; columns compared: "
                  f"{', '.join(rec.get('columns_compared') or [])}",
                  f"- Identical: {'yes' if rec.get('identical') else 'no'}"]
        for kind, data in (rec.get("differences") or {}).items():
            if data.get("count"):
                lines.append(f"- {kind.replace('_', ' ')}: {data['count']} (e.g. {', '.join(data['sample'][:5])})")
                if kind == "changed" and data.get("columns"):
                    cols_str = ", ".join(f"{col} ({cnt})" for col, cnt in data["columns"].items())
                    lines.append(f"  - Differing columns: {cols_str}")
        lines.append("")

    lines += [f"**Next step:** {rec.get('next_step', '')}", ""]
    return "\n".join(lines)


def render_html(rec: dict[str, Any]) -> str:
    """One file without scripts, fonts or images, that also prints well. Every value is escaped: SQL and cells can
    come from a database."""
    from .cost_report import _STYLE

    def e(value: Any) -> str:
        return html.escape(str(value), quote=True)

    def table(head: list[str], rows: list[list[Any]]) -> str:
        body = "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>" for row in rows)
        return ("<div class=scroll><table><thead><tr>" + "".join(f"<th>{e(h)}</th>" for h in head)
                + f"</tr></thead><tbody>{body}</tbody></table></div>")

    action, status = rec.get("action", "?"), rec.get("status", "?")
    parts = [
        f"<h1>Gulliver receipt <code>{e(rec.get('receipt_id', '?'))}</code></h1>",
        f"<p><b>{e(action)}</b> on <code>{e(rec.get('connection'))}</code> ({e(rec.get('engine'))}) - "
        f"<b>{e(ICONS.get(status, status))}</b></p>",
        f"<p>Created: {e(rec.get('created_at', '?'))}<br>SQL fingerprint: "
        f"<code>{e(rec.get('sql_hash', '?'))}</code></p>",
        f"<pre>{e(str(rec.get('sql', '')).strip())}</pre>",
    ]
    if rec.get("error"):
        parts.append(f"<p><b>Error:</b> {e(rec['error'])}</p>")
    for hint in rec.get("did_you_mean") or []:
        use = (" Did you mean " + ", ".join(f"<code>{e(u)}</code>" for u in hint["use"]) + "?"
               if hint.get("use") else "")
        parts.append(f"<p><code>{e(hint['unknown'])}</code> does not exist.{use}</p>")

    est = rec.get("estimate")
    if est:
        parts.append("<h2>Estimate before running</h2>" + table(["What", "Value"], [
            ["Bytes to scan", _fmt_bytes(est.get("bytes"))],
            ["Rows (planner)", est.get("rows") if est.get("rows") is not None else "unknown"],
            ["Money", _fmt_usd(est.get("cost_usd"))],
            ["Accuracy", f"{est.get('accuracy')} ({est.get('source')})"],
        ]))

    lint_items = rec.get("lint") or []
    if lint_items:
        parts.append("<h2>Scale lint</h2><ul>" + "".join(
            f"<li><b>{e(item['severity'])}</b> {e(item['rule'])} {e(item['name'])}: {e(item['message'])} "
            f"<i>Fix:</i> {e(item['fix'])}</li>" for item in lint_items) + "</ul>")

    rungs = rec.get("rungs") or []
    if rungs:
        rows = [[f"{r['fraction']:.0%}", f"{r['elapsed_s']}s", f"{r['output_rows']:,}",
                 _fmt_bytes(r.get("bytes")), _fmt_usd(r.get("cost_usd"))] for r in rungs]
        parts.append(f"<h2>Rehearsal</h2><p>Sampling: {e(rec.get('method'))} on {e(rec.get('sample'))} table(s), "
                     f"overhead per query {e(rec.get('baseline_s'))}s</p>"
                     + table(["Sample", "Runtime", "Output rows", "Bytes", "Money"], rows))
        pred = rec.get("prediction") or {}
        parts.append(f"<h3>Prediction for 100% (confidence: {e(rec.get('confidence'))})</h3><ul>"
                     f"<li>Runtime: {e(_range(pred.get('runtime_s'), lambda v: f'{v:,.2f}s'))}</li>"
                     f"<li>Output rows: {e(_range(pred.get('output_rows'), lambda v: f'{v:,.0f}'))}</li>"
                     f"<li>Money: {e(_range(pred.get('cost_usd'), _fmt_usd))}</li></ul>")

    gate = rec.get("gate") or {}
    reasons = (gate.get("blocks") or []) + (rec.get("reasons") or [])
    warnings = (gate.get("warnings") or []) + (rec.get("warnings") or [])
    if reasons or warnings:
        parts.append("<h2>Gate</h2><ul>" + "".join(f"<li>Blocked: {e(r)}</li>" for r in reasons)
                     + "".join(f"<li>Warning: {e(w)}</li>" for w in warnings) + "</ul>")

    if rec.get("approval"):
        a = rec["approval"]
        how = ("in the MCP client (elicitation"
               + (f", client <code>{e(a['client'])}</code>" if a.get("client") else "") + ")"
               if a.get("channel") == "elicitation" else "with <code>gulliver approve</code>")
        parts.append(f"<h2>Approval</h2><p>Approved by a human {how} at {e(a.get('approved_at'))} "
                     f"(receipt <code>{e(a.get('receipt_id'))}</code>).</p>"
                     + (f"<p>Note: {e(a['note'])}</p>" if a.get("note") else ""))

    actual = rec.get("actual")
    if actual:
        parts.append("<h2>Full run</h2><ul>"
                     f"<li>Runtime: {e(actual.get('runtime_s'))}s</li>"
                     f"<li>Rows: {e(format(actual.get('rows', 0), ','))}</li>"
                     f"<li>Bytes: {e(_fmt_bytes(actual.get('bytes')))}</li>"
                     f"<li>Money: {e(_fmt_usd(actual.get('cost_usd')))}</li></ul>")

    if rec.get("sensitive_columns") or rec.get("data_warnings") or rec.get("truncated_by"):
        items = [f"<li><code>{e(c['column'])}</code>: {e(c['kind'])} ({e(c['category'])}), "
                 f"found by {e(c['detected_by'])}, policy <b>{e(c['action'])}</b></li>"
                 for c in rec.get("sensitive_columns") or []]
        items += [f"<li>Warning: {e(w)}</li>" for w in rec.get("data_warnings") or []]
        if rec.get("truncated_by"):
            items.append(f"<li>Preview cut by {e(rec['truncated_by'])}</li>")
        parts.append("<h2>Result guard</h2><ul>" + "".join(items) + "</ul>")

    if rec.get("verdict"):
        parts.append(f"<h2>Verdict</h2><p>{e(rec['verdict'])}</p><ul>"
                     + "".join(f"<li>{e(item)}</li>" for item in rec.get("evidence") or [])
                     + "".join(f"<li><b>{e(f.get('severity'))}</b> {e(f.get('rule'))}: fix: {e(f.get('fix'))}</li>"
                               for f in rec.get("findings") or [])
                     + "".join(f"<li>Not checked: {e(n.get('check'))}: "
                               f"{e(n.get('reason') or n.get('status'))}</li>"
                               for n in rec.get("not_checked") or []) + "</ul>")

    if rec.get("checks"):
        rows = []
        for c in rec["checks"]:
            rows.append([c["check"], c.get("column") or "", "pass" if c.get("passed") else "FAIL", check_detail(c)])
        parts.append("<h2>Data quality checks</h2>" + table(["Check", "Column", "Result", "Detail"], rows))
        for n, c in enumerate(rec["checks"], 1):
            if c.get("sql"):
                parts.append(f"<h3>Check {n} ({e(c['check'])}) SQL</h3><pre>{e(str(c['sql']))}</pre>")

    lines = ["<!DOCTYPE html>", "<html lang=en><head><meta charset=utf-8>",
             "<meta name=viewport content='width=device-width,initial-scale=1'>",
             f"<title>Gulliver receipt</title><style>{_STYLE}</style></head><body><main>",
             *parts,
             f"<h2>Next step</h2><p>{e(rec.get('next_step', ''))}</p>",
             "</main></body></html>", ""]
    return "\n".join(lines)


def render_preview(rec: dict[str, Any], fmt: str = "csv") -> str:
    """The masked preview rows of a run as CSV or JSON lines."""
    columns = list(rec.get("columns") or [])
    preview = rec.get("preview") or []
    if not columns and preview:
        columns = list(preview[0].keys())
    if fmt == "jsonl":
        return "".join(json.dumps({c: row.get(c) for c in columns}, default=str, ensure_ascii=False) + "\n"
                       for row in preview)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    for row in preview:
        writer.writerow([row.get(c) for c in columns])
    return buf.getvalue()
