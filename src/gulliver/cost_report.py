"""One report for whoever pays the bill: what was spent, by whom, how good the predictions were, what a rewrite really
saved, and when the budget runs out at this pace. Reads the local ledger and receipts; runs no SQL.

Every amount says where it comes from:
  measured   the engine reported it, or Gulliver's cost model applied to a measured runtime or byte count
  assumed    a query that was stopped half-way: booked at its estimate, because it may have been billed
  estimated  never ran in this form
"Not spent" is not called a saving: a blocked query may have been needed.
"""

from __future__ import annotations

import csv
import html
import io
import math
import statistics
from collections import defaultdict
from datetime import timedelta
from typing import Any

from .calibration import calibration
from .config import Settings
from .core import _error, _fmt_bytes, _fmt_usd
from .runaway import MAX_SPEND_DAYS, _when, read_ledger
from .sqlsafety import sql_fingerprint
from .store import Store, now_utc

MIN_DAYS = 5              # days with data before a month is projected
PACE_MIN = 60             # minutes that decide today's pace
RAN = ("ok", "warn")


def cost_report(settings: Settings, days: int = 30, limit: int = 10) -> dict[str, Any]:
    if days < 1 or days > MAX_SPEND_DAYS:
        return _error(f"--days must be between 1 and {MAX_SPEND_DAYS}.", "For example --days 30.")
    if limit < 1:
        return _error("--limit must be at least 1.", "For example --limit 10.")
    store = Store(settings.state_dir)
    now = now_utc()
    first = now.date() - timedelta(days=days - 1)
    ledger = [e for e in read_ledger(store) if first <= e["_at"].date() <= now.date()]
    receipts = [r for r in store.receipts() if isinstance(r, dict)
                and (at := _when(r.get("created_at"))) is not None and at.date() >= first]

    assumed = [e for e in ledger if e.get("assumed")]
    total = {"usd": _usd(ledger), "measured_usd": _usd(e for e in ledger if not e.get("assumed")),
             "assumed_usd": _usd(assumed), "executions": len(ledger), "bytes": sum(int(e.get("bytes") or 0) for e in ledger)}
    sql_of = {str(r.get("sql_hash")): " ".join(str(r.get("sql") or "").split()) for r in reversed(receipts)}
    queries = _groups(ledger, "sql_hash", limit)
    for q in queries:
        q["sql"] = sql_of.get(str(q["sql_hash"]), "")[:200] or None
    savings = _savings(receipts, limit)
    out: dict[str, Any] = {
        "status": "ok", "action": "cost_report", "days": days, "since": first.isoformat(), "until": now.date().isoformat(),
        "total": total,
        "by_agent": _groups(ledger, "agent", limit), "by_kind": _groups(ledger, "kind", limit),
        "by_day": sorted(_groups([{**e, "day": e["_at"].date().isoformat()} for e in ledger], "day", days),
                         key=lambda g: g["day"]),
        "queries": queries,
        "forecast": _forecast(settings, ledger, now, first),
        "accuracy": {k: v for k, v in calibration(settings, days=days)["metrics"].items() if v},
        "savings": savings,
        "not_spent": _not_spent(receipts, limit),
        "notes": ["Money that did not go through Gulliver is not in this report."],
    }
    if assumed:
        out["notes"].append(f"{len(assumed)} stopped queries are booked at their estimate ({_fmt_usd(total['assumed_usd'])}); "
                            "the bill can be lower.")
    if not ledger:
        out["next_step"] = "Nothing was run in this period. Use Gulliver to run a query first, or give more --days."
    else:
        out["next_step"] = ("Share this with the human. " + (
            "Look at the most expensive query first: `gulliver top` looks for a rewrite with the same rows."
            if total["usd"] else "These engines bill no money, so bytes and time are what counts."))
    return out


def _usd(entries: Any) -> float:
    return round(sum(float(e.get("cost_usd") or 0.0) for e in entries), 6)


def _groups(entries: list[dict[str, Any]], key: str, limit: int) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        groups[str(e.get(key) or "(unknown)")].append(e)
    rows = [{key: name, "usd": _usd(es), "executions": len(es), "bytes": sum(int(e.get("bytes") or 0) for e in es),
             "seconds": round(sum(float(e.get("elapsed_s") or 0.0) for e in es), 3)} for name, es in groups.items()]
    rows.sort(key=lambda g: (-g["usd"], -g["bytes"], -g["seconds"], g[key]))
    return rows[:limit]


# -- forecast ----------------------------------------------------------------------------------
def _forecast(settings: Settings, ledger: list[dict[str, Any]], now: Any, first: Any) -> dict[str, Any]:
    limit = settings.budget.day_usd
    today = _usd(e for e in ledger if e["_at"].date() == now.date())
    recent = _usd(e for e in ledger if e["_at"] >= now - timedelta(minutes=PACE_MIN) and e["_at"].date() == now.date())
    out: dict[str, Any] = {"day_limit_usd": limit, "spent_today_usd": today, "last_hour_usd": recent}
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if today >= limit > 0:
        out["day_budget"] = "used up"
    elif recent > 0:
        at = now + timedelta(minutes=(limit - today) / (recent / PACE_MIN))
        if at < midnight:
            out.update(day_budget="reached today at this pace", reached_at=at.isoformat(timespec="minutes"))
        else:
            out["day_budget"] = "lasts today at this pace"
    else:
        out["day_budget"] = "nothing was spent in the last hour"

    seen = [e["_at"].date() for e in ledger]
    start = max(first, min(seen)) if seen else now.date()
    whole = [start + timedelta(days=i) for i in range((now.date() - start).days)]     # today is not over yet
    if len(whole) < MIN_DAYS:
        out["month"] = {"value": None, "why": f"needs at least {MIN_DAYS} complete days since the first query, "
                                              f"there are {len(whole)}"}
        return out
    per_day = [_usd(e for e in ledger if e["_at"].date() == day) for day in whole]
    mean = statistics.mean(per_day)
    # 30 more days like these: the spread of a sum of 30 days plus the uncertainty of the mean itself
    spread = 1.96 * statistics.stdev(per_day) * math.sqrt(30 + 900 / len(per_day))
    out["month"] = {"value": round(30 * mean, 4), "low": round(max(0.0, 30 * mean - spread), 4),
                    "high": round(30 * mean + spread, 4), "based_on_days": len(per_day),
                    "assumes": "the next 30 days look like the last ones: no growth, no new workloads"}
    return out


# -- savings -----------------------------------------------------------------------------------
def _measured(runs: list[dict[str, Any]], key: str) -> float | None:
    values = [float(v) for r in runs if (v := (r.get("actual") or {}).get(key)) is not None]
    return statistics.mean(values) if values else None


def _savings(receipts: list[dict[str, Any]], limit: int) -> dict[str, Any]:
    """Rewrites that Gulliver offered (same rows) and that were then really run, against the original query."""
    runs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in receipts:
        if r.get("action") == "run" and r.get("status") in RAN and r.get("actual"):
            runs[(str(r.get("connection")), str(r.get("sql_hash")))].append(r)
    pairs: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in receipts:                      # newest first: keep the newest estimate of the original
        fix = r.get("autofix")
        if not isinstance(fix, dict) or not fix.get("same_result") or not fix.get("fixed_sql"):
            continue
        name = (str(r.get("connection")), str(r.get("sql_hash")), sql_fingerprint(str(fix["fixed_sql"])))
        if name[1] != name[2]:
            pairs.setdefault(name, {"receipt": r, "rules": fix.get("rules") or []})
    items = []
    for (conn, before, after), pair in pairs.items():
        used = runs.get((conn, after), [])
        if not used:
            continue
        old_runs, estimate = runs.get((conn, before), []), pair["receipt"].get("estimate") or {}
        basis = "measured" if old_runs else "estimated"
        item: dict[str, Any] = {"rules": pair["rules"], "runs": len(used), "basis": basis, "connection": conn,
                                "sql": " ".join(str(pair["receipt"].get("sql") or "").split())[:200]}
        if not old_runs:
            item["estimate_accuracy"] = estimate.get("accuracy", "unknown")
        for key, unit in (("cost_usd", "usd"), ("bytes", "bytes"), ("runtime_s", "seconds")):
            old = _measured(old_runs, key) if old_runs else estimate.get(key)
            new = _measured(used, key)
            if old is None or new is None:
                continue
            item[f"{unit}_before"], item[f"{unit}_after"] = round(float(old), 6), round(new, 6)
            item[f"{unit}_saved"] = round((float(old) - new) * len(used), 6)      # can be negative, and is then shown
        items.append(item)
    items.sort(key=lambda i: (-(i.get("usd_saved") or 0.0), -(i.get("bytes_saved") or 0.0)))
    out: dict[str, Any] = {"rewrites_used": len(items), "items": items[:limit]}
    for basis in ("measured", "estimated"):
        out[f"{basis}_usd"] = round(sum(i.get("usd_saved") or 0.0 for i in items if i["basis"] == basis), 6)
    return out


def _not_spent(receipts: list[dict[str, Any]], limit: int) -> dict[str, Any]:
    """Queries that the gate stopped and that did not run later in this form, once each."""
    ran = {(r.get("connection"), r.get("sql_hash")) for r in receipts if r.get("action") == "run"
           and r.get("status") in RAN and r.get("actual")}
    found: dict[tuple[Any, Any], dict[str, Any]] = {}
    for r in receipts:
        name = (r.get("connection"), r.get("sql_hash"))
        if r.get("status") not in ("block", "needs_approval") or name in ran or name in found or not name[1]:
            continue
        cost = (r.get("gate") or {}).get("cost_for_gate_usd")
        if cost is None:
            cost = (r.get("estimate") or {}).get("cost_usd")
        found[name] = {"status": r["status"], "reason": r.get("reason") or (r.get("reasons") or [None])[0]
                       or ((r.get("gate") or {}).get("blocks") or [None])[0], "estimated_usd": cost,
                       "sql": " ".join(str(r.get("sql") or "").split())[:200], "receipt_id": r.get("receipt_id")}
    items = sorted(found.values(), key=lambda i: -(i["estimated_usd"] or 0.0))
    return {"queries": len(items), "estimated_usd": round(sum(i["estimated_usd"] or 0.0 for i in items), 6),
            "without_estimate": sum(i["estimated_usd"] is None for i in items), "items": items[:limit],
            "meaning": "Stopped before running. Not a saving: the query may have been needed."}


# -- rendering --------------------------------------------------------------------------------
Table = tuple[str, list[str], list[list[str]], str]


def _tables(r: dict[str, Any]) -> list[Table]:
    """(title, header, rows, remark) for every part; markdown and HTML both draw these."""
    def spend(rows: list[dict[str, Any]], key: str, label: str) -> tuple[list[str], list[list[str]]]:
        return [label, "Money", "Executions", "Bytes", "Time"], [
            [str(g[key]), _fmt_usd(g["usd"]), str(g["executions"]), _fmt_bytes(g["bytes"]), f"{g['seconds']:,.1f} s"]
            for g in rows]

    out: list[Table] = [("Spend by agent", *spend(r["by_agent"], "agent", "Agent"), ""),
                        ("Spend by kind", *spend(r["by_kind"], "kind", "Kind"),
                         "`rehearsal` is what the samples cost; `interrupted` is booked at its estimate.")]
    out.append(("Most expensive queries", ["Query", "Money", "Executions", "Bytes", "Time"], [
        [q["sql"] or q["sql_hash"], _fmt_usd(q["usd"]), str(q["executions"]), _fmt_bytes(q["bytes"]),
         f"{q['seconds']:,.1f} s"] for q in r["queries"]], ""))
    saved = r["savings"]
    out.append(("Rewrites that were used", ["Query", "Rules", "Runs", "Before", "After", "Saved", "Basis"], [
        [i["sql"], ", ".join(i["rules"]), str(i["runs"]), _amount(i, "before"), _amount(i, "after"), _amount(i, "saved"),
         i["basis"] + (f" ({i['estimate_accuracy']})" if "estimate_accuracy" in i else "")] for i in saved["items"]],
        f"Saved: {_fmt_signed(saved['measured_usd'])} measured, {_fmt_signed(saved['estimated_usd'])} against an estimate "
        "of the original. Same rows, per run times the number of runs."))
    held = r["not_spent"]
    out.append(("Stopped before running", ["Query", "Status", "Why", "Estimated"], [
        [i["sql"], i["status"], str(i["reason"] or ""), _fmt_usd(i["estimated_usd"])] for i in held["items"]],
        f"{held['queries']} queries, {_fmt_usd(held['estimated_usd'])} estimated"
        + (f" ({held['without_estimate']} without an estimate)" if held["without_estimate"] else "")
        + f". {held['meaning']}"))
    out.append(("How good the predictions were", ["Metric", "Confidence", "Runs", "In range", "Median actual / predicted"], [
        [metric, level, str(g["runs"]), f"{g['in_range'] / g['runs']:.0%}",
         f"{g['median_ratio']:.2f}" if g["median_ratio"] is not None else "-"]
        for metric, levels in r["accuracy"].items() for level, g in levels.items()],
        "Only runs that were rehearsed first."))
    return out


def _fmt_signed(value: float) -> str:
    return f"-{_fmt_usd(-value)}" if value < 0 else _fmt_usd(value)


def _amount(item: dict[str, Any], what: str) -> str:
    if item.get(f"usd_{what}"):
        return _fmt_signed(item[f"usd_{what}"])
    if item.get(f"bytes_{what}") is not None:
        value = item[f"bytes_{what}"]
        return ("-" if value < 0 else "") + _fmt_bytes(abs(value))
    seconds = item.get(f"seconds_{what}")
    return f"{seconds:,.3f} s" if seconds is not None else "-"


def _headline(r: dict[str, Any]) -> list[tuple[str, str, str]]:
    total, f = r["total"], r["forecast"]
    month = f["month"]
    return [
        ("Spent", _fmt_usd(total["usd"]), f"{total['executions']} executions, {_fmt_bytes(total['bytes'])} read"
         + (f"; {_fmt_usd(total['assumed_usd'])} of it assumed" if total["assumed_usd"] else "")),
        ("Today", f"{_fmt_usd(f['spent_today_usd'])} of {_fmt_usd(f['day_limit_usd'])}",
         f["day_budget"] + (f" ({f['reached_at'][11:16]} UTC)" if "reached_at" in f else "")),
        ("Next 30 days", _fmt_usd(month["value"]) if month["value"] is not None else "unknown",
         f"{_fmt_usd(month['low'])} to {_fmt_usd(month['high'])} if {month['assumes']}" if month["value"] is not None
         else month["why"]),
        ("Saved by rewrites", _fmt_signed(r["savings"]["measured_usd"]),
         f"measured; {_fmt_signed(r['savings']['estimated_usd'])} more against estimates"),
    ]


def render_csv(r: dict[str, Any]) -> str:
    """Spend per day as CSV, the most useful table for a spreadsheet."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["day", "usd", "executions", "bytes", "seconds"])
    for g in r.get("by_day") or []:
        writer.writerow([g.get("day"), g.get("usd"), g.get("executions"), g.get("bytes"), g.get("seconds")])
    return buf.getvalue()


def render_markdown(r: dict[str, Any]) -> str:
    def cell(text: str) -> str:
        return text.replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace("`", "'") or "-"

    lines = [f"# Gulliver cost report, {r['since']} to {r['until']}", ""]
    lines += [f"- **{name}:** {value} ({remark})" for name, value, remark in _headline(r)]
    for title, header, rows, remark in _tables(r):
        lines += ["", f"## {title}", ""]
        if rows:
            lines += ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
            lines += ["| " + " | ".join(cell(c) for c in row) + " |" for row in rows]
        else:
            lines.append("Nothing in this period.")
        if remark and rows:
            lines += ["", remark]
    return "\n".join([*lines, "", "## Notes", "", *(f"- {n}" for n in r["notes"])]) + "\n"


_STYLE = """
:root{color-scheme:light dark;--bg:#f6f8fb;--card:#fff;--ink:#16202e;--soft:#55647a;--line:#dbe2ec;--blue:#1f6feb}
@media(prefers-color-scheme:dark){:root{--bg:#0d1420;--card:#141d2c;--ink:#e6edf7;--soft:#9db0c9;--line:#263347;--blue:#6ea8ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 20px}h1{font-size:1.6rem;margin:0 0 4px}h2{font-size:1.1rem;margin:32px 0 8px}
p{color:var(--soft);margin:4px 0 12px}.top{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.tile,.scroll,.days{background:var(--card);border:1px solid var(--line);border-radius:10px}.tile{padding:14px 16px}
.tile b{display:block;font-size:1.5rem;font-variant-numeric:tabular-nums}.tile span{color:var(--soft);font-size:.875rem}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.9rem}th,td{padding:8px 12px;text-align:left;
vertical-align:top;border-bottom:1px solid var(--line)}tr:last-child td{border-bottom:0}th{color:var(--soft);font-weight:600}
td{font-variant-numeric:tabular-nums}td:first-child{max-width:460px;overflow-wrap:anywhere}
.days{padding:16px}.day{display:grid;grid-template-columns:96px 1fr 90px;gap:10px;align-items:center;font-size:.875rem}
.bar{height:12px;background:var(--blue);border-radius:0 3px 3px 0;min-width:1px}.day span:last-child{text-align:right}
"""


def render_html(r: dict[str, Any]) -> str:
    """One file, no scripts, nothing loaded from elsewhere. Every value is escaped: SQL and names come from agents."""
    def e(text: Any) -> str:
        return html.escape(str(text), quote=True)

    tiles = "".join(f"<div class=tile><span>{e(n)}</span><b>{e(v)}</b><span>{e(t)}</span></div>" for n, v, t in _headline(r))
    unit = "usd" if r["total"]["usd"] else "bytes"
    most = max((d[unit] for d in r["by_day"]), default=0) or 1
    days = "".join(
        f"<div class=day><span>{e(d['day'])}</span><div class=bar style='width:{100 * d[unit] / most:.1f}%'></div>"
        f"<span>{e(_fmt_usd(d['usd']) if unit == 'usd' else _fmt_bytes(d['bytes']))}</span></div>" for d in r["by_day"])
    parts = []
    for title, header, rows, remark in _tables(r):
        body = "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in row) + "</tr>" for row in rows)
        table = (f"<div class=scroll><table><thead><tr>{''.join(f'<th>{e(h)}</th>' for h in header)}</tr></thead>"
                 f"<tbody>{body}</tbody></table></div>") if rows else "<p>Nothing in this period.</p>"
        parts.append(f"<h2>{e(title)}</h2>" + (f"<p>{e(remark.replace('`', ''))}</p>" if remark and rows else "") + table)
    return ("<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,"
            f"initial-scale=1'><title>Gulliver cost report</title><style>{_STYLE}</style></head><body><main>"
            f"<h1>Cost report</h1><p>{e(r['since'])} to {e(r['until'])}, from Gulliver's own ledger and receipts</p>"
            f"<div class=top>{tiles}</div>"
            + (f"<h2>{'Money' if unit == 'usd' else 'Bytes read'} per day</h2><div class=days>{days}</div>" if days else "")
            + "".join(parts) + "<h2>Notes</h2>" + "".join(f"<p>{e(n)}</p>" for n in r["notes"])
            + "</main></body></html>\n")
