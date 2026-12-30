"""CLI commands and flags added after 0.4.0: explain, profile, query, verify-answer, and the extra flags of inspect, lint,
lineage, impact, diff and top. Kept in one file so cli.py only has two hooks (arguments and dispatch)."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from .config import Settings


def add_arguments(sub: Any, add_sql_args: Any, dialects: list[str]) -> None:
    p = sub.add_parser("explain", help="The query plan as findings, plus index candidates (EXPLAIN, not run)")
    add_sql_args(p)
    p.add_argument("--analyze", action="store_true",
                   help="EXPLAIN ANALYZE: executes the query, only when `gulliver run` could run it now")
    p.add_argument("--no-indexes", action="store_true", help="Leave out the index candidates")

    p = sub.add_parser("profile", help="Column profile in one scan: nulls, distinct, min/max, top values, histogram")
    p.add_argument("target", help="Table name or one SELECT query")
    p.add_argument("--where", help="SQL filter, e.g. \"ts >= DATE '2026-01-01'\"")
    p.add_argument("--columns", help="Only these columns (comma-separated)")
    p.add_argument("--top-k", type=int, default=5, help="Most frequent values per column (0-20, default 5)")
    p.add_argument("--bins", type=int, default=10, help="Histogram buckets for numbers (0-50, default 10)")
    p.add_argument("--max-columns", type=int, default=30, help="Columns to profile (1-100, default 30)")

    p = sub.add_parser("query", help="List the named queries of gulliver.toml, or run one by name")
    p.add_argument("name", nargs="?", help="Query name; omit to list them")
    p.add_argument("-p", "--param", action="append", default=[], metavar="NAME=VALUE",
                   help="A parameter value (repeatable)")
    p.add_argument("--params-json", metavar="JSON", help="All parameters as one JSON object")
    p.add_argument("--max-rows", type=int, default=None)
    p.add_argument("--limit", type=int, default=20, help="Listing: queries per page (1-50)")
    p.add_argument("--offset", type=int, default=0, help="Listing: skip this many queries")

    p = sub.add_parser("verify-answer", help="Check a query's answer for silent traps on the real data: joins that "
                                             "repeat or drop rows, NOT IN with NULLs, grain and totals (exit 4 = "
                                             "do not trust it)")
    add_sql_args(p)
    p.add_argument("--grain", metavar="COLS", help="Output columns the answer must be unique on, e.g. region,month")
    p.add_argument("--total", metavar="COL", help="Output column to add up and compare with --expect or --against")
    p.add_argument("--expect", type=float, metavar="NUMBER", help="The total --total must add up to")
    p.add_argument("--against", metavar="SQL", help="An independent SELECT that returns the expected total")
    p.add_argument("--tolerance", type=float, default=0.0,
                   help="Relative difference allowed for the total (0-1; 0.01 = 1%%, default 0)")
    p.add_argument("--max-checks", type=int, default=8, help="Gated join and NULL queries to run (0-20, default 8)")

    p = sub.add_parser("health", help="Postgres health: invalid, duplicate and unused indexes, vacuum, wraparound, "
                                      "sequences, connections, replication (exit 4 = an urgent problem)")
    p.add_argument("--checks", metavar="NAMES", help="Only these checks, comma-separated (default: all)")
    p.add_argument("--limit", type=int, default=25, help="Findings to print, worst first (1-200, default 25)")

    p = sub.add_parser("discover", help="Find the databases this project uses (environment, .env, dbt profiles, files) "
                                        "and write a gulliver.toml for them")
    p.add_argument("--write", action="store_true", help="Write ./gulliver.toml (never overwrites one)")
    p.add_argument("--test", action="store_true", help="Also connect to each one, read-only, and count its tables")

    p = sub.add_parser("completion", help="Print a shell completion script for bash, zsh or fish")
    p.add_argument("shell", nargs="?", choices=["bash", "zsh", "fish"], default="bash",
                   help="Shell to print the script for (default: bash)")

    p = sub.add_parser("setup", help="Add the Gulliver MCP server to your agents: Claude, Codex, Cursor, Gemini, "
                                     "Copilot, VS Code, ...")
    p.add_argument("agents", nargs="*", metavar="AGENT", help="Which agents; leave out to see the list")
    p.add_argument("--all", action="store_true", help="Every agent found on this machine")
    p.add_argument("--dry-run", action="store_true", help="Print what would be written")
    p.add_argument("--force", action="store_true", help="Replace a gulliver server that is already there")

    # flags on commands that already exist
    p = sub.choices["inspect"]
    p.add_argument("--search", metavar="TEXT", help="Find tables by part of a table or column name (* and ? wildcards)")
    p.add_argument("--detail", choices=["names", "summary", "columns"], default=None,
                   help="With --search or --offset: how much to print per table (default summary)")
    p.add_argument("--offset", type=int, default=0, help="Skip this many results (next_offset of the last page)")
    compiled_help = "dbt's compiled folder (target/compiled): use a model's compiled SQL when it is there"
    for name in ("lint", "lineage", "impact"):
        sub.choices[name].add_argument("--compiled", metavar="DIR", default=None, help=compiled_help)
    p = sub.choices["diff"]
    p.add_argument("--values", type=int, default=0, metavar="N",
                   help="Also show left and right values for up to N changed keys (0-20; guarded, default 0)")
    p.add_argument("--profile", action="store_true", help="Also compare a column profile of both sides")
    sub.choices["top"].add_argument("--indexes", action="store_true",
                                    help="Also list index candidates, priced from the history")


def _commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _options(command_parser: argparse.ArgumentParser) -> list[str]:
    opts: list[str] = []
    for action in command_parser._actions:
        for opt in action.option_strings:
            if opt.startswith("--"):
                opts.append(opt)
    return sorted(set(opts))


def completion_script(parser: argparse.ArgumentParser, shell: str = "bash") -> str:
    """Build the completion script from the parser, so it never goes out of date."""
    commands = _commands(parser)
    names = sorted(commands)
    if shell == "bash":
        cases = []
        for name in names:
            opts = " ".join(_options(commands[name]))
            cases.append(f'        {name}) opts="{opts}" ;;')
        joined = " ".join(names)
        return ("# bash completion for gulliver: eval \"$(gulliver completion bash)\"\n"
                "_gulliver_complete() {\n"
                "    local cur=\"${COMP_WORDS[COMP_CWORD]}\"\n"
                "    if [[ ${COMP_CWORD} -eq 1 ]]; then\n"
                f'        COMPREPLY=( $(compgen -W "{joined}" -- "$cur") )\n'
                "        return\n"
                "    fi\n"
                "    local opts=\"\"\n"
                "    case \"${COMP_WORDS[1]}\" in\n"
                + "\n".join(cases) + "\n"
                "    esac\n"
                "    COMPREPLY=( $(compgen -W \"$opts\" -- \"$cur\") )\n"
                "}\n"
                "complete -F _gulliver_complete gulliver\n")
    if shell == "zsh":
        entries = []
        for name in names:
            opts = " ".join(_options(commands[name]))
            entries.append(f"        {name}) compadd -- {opts}; _files ;;")
        return ("#compdef gulliver\n"
                "# zsh completion for gulliver: eval \"$(gulliver completion zsh)\"\n"
                "_gulliver() {\n"
                "    if (( CURRENT == 2 )); then\n"
                f"        compadd {' '.join(names)}\n"
                "        return\n"
                "    fi\n"
                "    case \"${words[2]}\" in\n"
                + "\n".join(entries) + "\n"
                "    esac\n"
                "}\n"
                # as a file in $fpath zsh calls it itself; with eval it has to be registered
                "if [[ ${funcstack[1]} == _gulliver ]]; then _gulliver \"$@\"; else compdef _gulliver gulliver; fi\n")
    lines = ["# fish completion for gulliver: gulliver completion fish | source",
             f"complete -c gulliver -n '__fish_use_subcommand' -a '{' '.join(names)}'"]
    for name in names:
        for opt in _options(commands[name]):
            lines.append(f"complete -c gulliver -n '__fish_seen_subcommand_from {name}' -l {opt[2:]}")
    return "\n".join(lines) + "\n"


def _params(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if args.params_json:
        try:
            loaded = json.loads(args.params_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--params-json is not valid JSON: {exc.msg}") from None
        if not isinstance(loaded, dict):
            raise ValueError("--params-json must be a JSON object, for example '{\"country\": \"NL\"}'")
        out.update(loaded)
    for item in args.param:
        name, sep, value = item.partition("=")
        if not sep or not name.strip():
            raise ValueError(f"--param needs NAME=VALUE, not {item!r}")
        out[name.strip()] = value
    return out


def dispatch(args: argparse.Namespace, settings: Settings, conn: str | None, read_sql: Any, emit: Any,
             exit_codes: dict[str, int]) -> int | None:
    """The exit code when this module handles the command, else None."""

    def csv(text: str | None) -> list[str] | None:
        return [c.strip() for c in text.split(",") if c.strip()] if text else None

    def text_or_json(result: dict[str, Any], render: Any) -> int:
        if args.json:
            return emit(result, True)
        print(render(result))
        return exit_codes.get(str(result.get("status")), 1)

    if args.command == "completion":
        from .cli import build_parser

        print(completion_script(build_parser(), args.shell), end="")
        return 0
    if args.command == "explain":
        from . import plan

        result = plan.explain(settings, read_sql(args), connection=conn, analyze=args.analyze,
                              indexes=not args.no_indexes)
        return text_or_json(result, plan.render_text)
    if args.command == "profile":
        from . import profile

        result = profile.profile(settings, args.target, connection=conn, where=args.where, columns=csv(args.columns),
                                 top_k=args.top_k, bins=args.bins, max_columns=args.max_columns)
        return text_or_json(result, profile.render_text)
    if args.command == "verify-answer":
        from . import answer_check

        result = answer_check.verify_answer(settings, read_sql(args), connection=conn, grain=csv(args.grain),
                                            total_column=args.total, expect_total=args.expect, against=args.against,
                                            tolerance=args.tolerance, max_checks=args.max_checks)
        return text_or_json(result, answer_check.render_text)
    if args.command == "setup":
        from . import setup_agents

        return text_or_json(setup_agents.setup(settings, agents=args.agents, every=args.all, dry_run=args.dry_run,
                                               force=args.force, dsn=args.dsn or os.environ.get("GULLIVER_DSN"),
                                               config=args.config), setup_agents.render_text)
    if args.command == "health":
        from . import health

        return text_or_json(health.health(settings, connection=conn, checks=csv(args.checks), limit=args.limit),
                            health.render_text)
    if args.command == "query":
        from . import queries

        if not args.name:
            return text_or_json(queries.list_queries(settings, connection=conn, limit=args.limit, offset=args.offset),
                                queries.render_text)
        return emit(queries.run_query(settings, args.name, params=_params(args), connection=conn,
                                      max_rows=args.max_rows), args.json)
    if (args.command == "inspect" and not args.table and not (args.sensitive or args.scan)
            and (args.search is not None or args.detail is not None or args.offset)):
        from .search import search

        return emit(search(settings, connection=conn, search=args.search, detail=args.detail or "summary",
                           limit=args.limit, offset=args.offset), args.json)
    return None
