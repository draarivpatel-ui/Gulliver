"""Scale lint: SQL patterns that work on small data and hurt on big data.

Every rule has a stable id (GV001...), a severity and a concrete fix.
  error  blocks gulliver run (fix the SQL first)
  warn   allowed, but shown in the preflight and the receipt
  info   a cheaper alternative exists
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlglot import exp

from .sqlsafety import base_tables, table_ref

SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}

RULES = {
    "GV001": "select-star",
    "GV002": "unbounded-output",
    "GV003": "cartesian-join",
    "GV004": "missing-partition-filter",
    "GV005": "function-on-filter-column",
    "GV006": "order-without-limit",
    "GV007": "exact-count-distinct",
    "GV008": "non-equi-join",
    "GV009": "union-distinct",
    "GV010": "scalar-subquery-in-select",
    "GV011": "window-without-partition",
    "GV012": "not-in-subquery",
    "GV013": "leading-wildcard-like",
    "GV014": "sensitive-column-in-output",
    "GV015": "fan-trap",
    "GV016": "order-by-random",
    "GV017": "deep-offset",
    "GV018": "count-for-existence",
    "GV019": "having-on-group-column",
    "GV020": "null-comparison",
    "GV021": "function-on-join-key",
    "GV022": "always-true-filter",
    "GV023": "always-false-filter",
    "GV024": "limit-without-order",
    "GV025": "unordered-row-number",
    "GV026": "filtered-left-join",
    "GV027": "timestamp-between",
    "GV028": "very-long-in-list",
    "GV029": "unused-join",
    "GV030": "unused-cte",
    "GV031": "endless-recursion",
    "GV032": "wildcard-table-without-suffix",
    "GV033": "or-across-columns",
    "GV034": "distinct-in-semi-join",
}

DEEP_OFFSET_THRESHOLD = 10_000
LONG_IN_LIST_THRESHOLD = 500

WINDOW_RANKING_FUNCTIONS = (exp.RowNumber, exp.Rank, exp.DenseRank, exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue)


@dataclass
class Finding:
    rule: str
    severity: str
    message: str
    fix: str
    node: Any = field(default=None, repr=False, compare=False)  # where it was found (for line/column); not output

    @property
    def name(self) -> str:
        return RULES.get(self.rule, self.rule)

    def as_dict(self) -> dict:
        return {"rule": self.rule, "name": self.name, "severity": self.severity, "message": self.message,
                "fix": self.fix}


AGG_TYPES = (exp.AggFunc,)
COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In, exp.Like, exp.ILike)
JOIN_EQUALITIES = (exp.EQ, exp.NullSafeEQ)


def _is_true_constant(node: exp.Expression, dialect: str) -> bool:
    """True for a literal true: TRUE, 1, or an equality of two identical integer literals."""
    node = node.unnest()
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Literal):
        if node.is_int:
            try:
                return int(node.this) != 0
            except (TypeError, ValueError):
                return False
        return False
    if isinstance(node, exp.EQ):
        left, right = node.this.unnest(), node.expression.unnest()
        return (isinstance(left, exp.Literal) and isinstance(right, exp.Literal)
                and left.sql(dialect=dialect) == right.sql(dialect=dialect))
    return False


def _outer_select(tree: exp.Expression) -> exp.Select | None:
    if isinstance(tree, exp.Select):
        return tree
    if isinstance(tree, exp.Subquery):
        return _outer_select(tree.this)
    return None


def _has_aggregation(select: exp.Select) -> bool:
    """True when this SELECT collapses its own rows: a GROUP BY, or an aggregate it evaluates.

    An aggregate that belongs to a nested SELECT (a scalar subquery in the projection list, say) collapses
    that subquery, not this query: `select u.id, (select count(*) from orders) as n from users u` still
    returns one row per user."""
    if select.args.get("group"):
        return True
    for projection in select.expressions:
        for node in projection.walk():
            if isinstance(node, AGG_TYPES) and not node.find_ancestor(exp.Window) and (
                    node.find_ancestor(exp.Select) is select):
                return True
    return False


def _is_star_projection(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (isinstance(node, exp.Column) and isinstance(node.this, exp.Star))


def _join_condition(join: exp.Join) -> exp.Expression | None:
    # NATURAL JOIN joins on the columns both tables share, so it has an implicit key.
    has_key = join.args.get("using") or (join.args.get("method") or "").upper() == "NATURAL"
    return join.args.get("on") or (exp.true() if has_key else None)


def _and_parts(node: exp.Expression) -> list[exp.Expression]:
    """The top-level AND parts of a condition, looking through parentheses."""
    node = node.unnest()
    if isinstance(node, exp.And):
        return _and_parts(node.this) + _and_parts(node.expression)
    return [node]


def _or_parts(node: exp.Expression) -> list[exp.Expression]:
    """The top-level OR parts of a condition, looking through parentheses."""
    node = node.unnest()
    if isinstance(node, exp.Or):
        return _or_parts(node.this) + _or_parts(node.expression)
    return [node]


def _having_on_group_column(select: exp.Select) -> exp.Expression | None:
    """The first top-level HAVING condition that could move to WHERE, or None.

    It must come from a plain GROUP BY (not ROLLUP, CUBE or GROUPING SETS), use no aggregate, window,
    subquery or random function, and reference only GROUP BY columns (or a grouped expression written
    the same way). Without a GROUP BY, HAVING works on one global group, so WHERE is not the same."""
    group, having = select.args.get("group"), select.args.get("having")
    if group is None or having is None:
        return None
    if any(group.args.get(key) for key in ("grouping_sets", "rollup", "cube", "totals")):
        return None
    grouped: list[exp.Expression] = []
    for item in group.expressions:
        if isinstance(item, exp.Literal) and item.is_int:
            position = int(item.this)
            if not 1 <= position <= len(select.expressions):
                return None
            item = select.expressions[position - 1]
            item = item.this if isinstance(item, exp.Alias) else item
        grouped.append(item)
    names = {g.name.lower() for g in grouped if isinstance(g, exp.Column)}
    expressions = [g for g in grouped if not isinstance(g, exp.Column)]
    # A select alias of an aggregate that shares a name with a grouping column makes the name ambiguous.
    aggregate_aliases = {p.alias.lower() for p in select.expressions
                         if isinstance(p, exp.Alias) and p.find(*AGG_TYPES, exp.Window) is not None}

    def grouped_column(column: exp.Column, part: exp.Expression) -> bool:
        if column.name.lower() in aggregate_aliases:
            return False
        if column.name.lower() in names:
            return True
        node = column.parent
        while node is not None:
            if any(node == g for g in expressions):
                return True
            if node is part:
                break
            node = node.parent
        return False

    for part in _and_parts(having.this):
        if part.find(*AGG_TYPES, exp.Window, exp.Subquery, exp.Select, exp.Rand) is not None:
            continue
        columns = list(part.find_all(exp.Column))
        if columns and all(grouped_column(c, part) for c in columns):
            return part
    return None


def _in_outer_where(expr: exp.Expression, root: exp.Expression) -> bool:
    """True when expr belongs to this WHERE expression itself, not to a nested query."""
    node = expr
    while node is not root:
        if node is None or isinstance(node, (exp.Select, exp.Subquery)):
            return False
        node = node.parent
    return True


def _where_links_table(where: exp.Where, alias: str) -> bool:
    """True when WHERE has an equality that may join this comma-joined table to another table.

    It needs two different columns. When one of them is unqualified it counts as a possible link, because offline
    lint cannot know which table it belongs to. Null-safe equality (`IS NOT DISTINCT FROM`) counts like `=`.
    Equalities inside a nested SELECT do not join the outer tables, even when they mention one of their aliases.
    """
    root = where.this
    for eq in root.find_all(*JOIN_EQUALITIES):
        if not _in_outer_where(eq, root):
            continue
        columns = {(col.table.lower(), col.name.lower()) for col in eq.find_all(exp.Column)
                   if _in_outer_where(col, root)}
        if len(columns) < 2:
            continue
        tables = {table for table, _ in columns}
        if "" in tables:
            return True
        if alias in tables and len(tables) >= 2:
            return True
    return False


def _on_link(on: exp.Expression) -> str:
    """Does an ON condition relate tables to each other?

    "constant": it names no column at all (ON 1=1, ON TRUE).
    "unlinked": it has equalities, but each one stays inside a single table (ON t.id = t.id).
    "ok": some equality compares columns of two tables, or Gulliver cannot tell (an unqualified
    column could come from either side, so it is never guessed).
    """
    if next(on.find_all(exp.Column), None) is None:
        return "constant"
    equalities = list(on.find_all(*JOIN_EQUALITIES))
    if not equalities:
        return "ok"  # no equality at all: GV008 handles it
    for eq in equalities:
        tables: set[str] = set()
        for col in eq.find_all(exp.Column):
            if not col.table:
                return "ok"
            tables.add(col.table.lower())
        if len(tables) >= 2:
            return "ok"
    return "unlinked"


# reading `0 < (SELECT COUNT(*) ...)` as `(SELECT COUNT(*) ...) > 0`
_MIRRORED = {exp.GT: exp.LT, exp.LT: exp.GT, exp.GTE: exp.LTE, exp.LTE: exp.GTE}


def _count_only_subquery(node: exp.Expression) -> exp.Subquery | None:
    """`(SELECT COUNT(*) ...)` or `(SELECT COUNT(1) ...)`, nothing else.

    Only these can become EXISTS: a grouped count returns one row per group, and
    COUNT(column) skips NULLs, so neither answers "does at least one row match?".
    """
    if not isinstance(node, exp.Subquery):
        return None
    select = node.this
    if not isinstance(select, exp.Select):
        return None
    if select.args.get("group") or select.args.get("having") or select.args.get("distinct"):
        return None
    projections = list(select.expressions)
    if len(projections) != 1 or not isinstance(projections[0], exp.Count):
        return None
    count = projections[0]
    if count.args.get("distinct"):
        return None
    arg = count.this
    if isinstance(arg, exp.Star):
        return node
    if isinstance(arg, exp.Literal) and arg.is_int and str(arg.this) == "1":
        return node
    return None


def _count_for_existence(node: exp.Expression) -> str | None:
    """`"exists"` / `"not exists"` when this comparison only asks whether a count is zero."""
    left, right = node.this, node.expression
    if _count_only_subquery(left) is not None:
        other, mirrored = right, False
    elif _count_only_subquery(right) is not None:
        other, mirrored = left, True
    else:
        return None
    if not isinstance(other, exp.Literal) or not other.is_int:
        return None
    try:
        value = int(other.this)
    except (TypeError, ValueError):
        return None
    op = type(node)
    if mirrored:
        op = _MIRRORED.get(op, op)
    if op is exp.GT and value == 0:      # count > 0
        return "exists"
    if op is exp.GTE and value == 1:     # count >= 1
        return "exists"
    if op is exp.NEQ and value == 0:     # count <> 0
        return "exists"
    if op is exp.EQ and value == 0:      # count = 0
        return "not exists"
    if op is exp.LT and value == 1:      # count < 1
        return "not exists"
    return None


def _integer_value(node: exp.Expression | None) -> int | None:
    """The value of an integer literal, with a leading minus sign if there is one."""
    sign = 1
    if isinstance(node, exp.Neg):
        sign, node = -1, node.this
    if isinstance(node, exp.Literal) and node.is_int:
        try:
            return sign * int(str(node.this))
        except (TypeError, ValueError):
            return None
    return None


def _loses_a_fraction(const: exp.Expression | None, divisor: exp.Expression) -> bool:
    """True when ``const / divisor`` drops a fraction under Postgres integer division.

    Moving ``amount * 2 >= 11`` to ``amount >= 11 / 2`` is wrong on Postgres: ``11 / 2`` is 5, so the
    rewrite also keeps rows with ``amount = 5``, whose ``5 * 2`` is 10. Only an exact division, such as
    ``10 / 2``, gives the same rows. A decimal on either side is fine: Postgres divides it as numeric.
    """
    const_value, divisor_value = _integer_value(const), _integer_value(divisor)
    if const_value is None or divisor_value is None or divisor_value == 0:
        return False
    return const_value % divisor_value != 0


def _gv005_fix(
    operand: exp.Expression,
    column_sql: str,
    dialect: str | None = None,
    cmp: exp.Expression | None = None,
) -> str:
    """Advice text for GV005 based on the function or calculation wrapping the filtered column."""
    # 1. Date / time function or cast to date
    if isinstance(operand, (
        exp.Date, exp.TsOrDsToDate, exp.DateTrunc, exp.TimestampTrunc, exp.Extract,
        exp.TimeToStr, exp.StrToTime, exp.StrToDate, exp.DateToDi, exp.DiToDate,
        exp.Year, exp.DayOfYear, exp.TimeTrunc, exp.DatetimeTrunc, exp.DateAdd, exp.DateSub,
    )):
        return (
            f"Compare the raw column to a constant range, e.g. {column_sql} >= '2024-01-01' AND "
            f"{column_sql} < '2024-01-02' instead of DATE({column_sql}) = '2024-01-01'."
        )
    if isinstance(operand, exp.Cast):
        to_sql = operand.to.sql().upper()
        if any(t in to_sql for t in ("DATE", "TIME", "TIMESTAMP")):
            return (
                f"Compare the raw column to a constant range, e.g. {column_sql} >= '2024-01-01' AND "
                f"{column_sql} < '2024-01-02' instead of DATE({column_sql}) = '2024-01-01'."
            )
    if isinstance(operand, exp.Func):
        fname = (operand.key or operand.sql_name()).lower()
        if any(k in fname for k in ("date", "time", "year", "month", "day", "extract", "strftime")):
            return (
                f"Compare the raw column to a constant range, e.g. {column_sql} >= '2024-01-01' AND "
                f"{column_sql} < '2024-01-02' instead of DATE({column_sql}) = '2024-01-01'."
            )

    # 2. Arithmetic with constants (+ - * /)
    if isinstance(operand, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        if not isinstance(cmp, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.EQ, exp.NEQ)):
            return "Move the calculation to the constant side of the comparison."

        if isinstance(operand, exp.Div) and dialect == "postgres":
            return "Move the calculation to the constant side of the comparison."

        if isinstance(operand.this, exp.Column) and not list(operand.expression.find_all(exp.Column)):
            col_on_right = False
            arith_const_node = operand.expression
        elif isinstance(operand.expression, exp.Column) and not list(operand.this.find_all(exp.Column)):
            col_on_right = True
            arith_const_node = operand.this
        else:
            return "Move the calculation to the constant side of the comparison."

        if col_on_right and isinstance(operand, (exp.Sub, exp.Div)):
            return "Move the calculation to the constant side of the comparison."

        if arith_const_node is None:
            return "Move the calculation to the constant side of the comparison."

        const_val_node = arith_const_node.unnest()
        if not isinstance(const_val_node, exp.Literal) or not const_val_node.is_number:
            return "Move the calculation to the constant side of the comparison."

        try:
            val = float(const_val_node.this)
            if val <= 0:
                return "Move the calculation to the constant side of the comparison."
        except (ValueError, TypeError):
            return "Move the calculation to the constant side of the comparison."

        op_map = {
            exp.Add: ("+", "-"),
            exp.Sub: ("-", "+"),
            exp.Mul: ("*", "/"),
            exp.Div: ("/", "*"),
        }
        op, inv_op = op_map[type(operand)]
        arith_const_sql = arith_const_node.sql(dialect=dialect)

        cmp_op_map = {
            exp.GT: ">",
            exp.GTE: ">=",
            exp.LT: "<",
            exp.LTE: "<=",
            exp.EQ: "=",
            exp.NEQ: "<>",
        }
        cmp_op_str = cmp_op_map.get(type(cmp), ">") if cmp is not None else ">"
        cmp_const_node = None
        is_col_left = True
        if cmp is not None:
            if cmp.this == operand:
                cmp_const_node = cmp.args.get("expression")
                is_col_left = True
            elif cmp.args.get("expression") == operand:
                cmp_const_node = cmp.this
                is_col_left = False
        cmp_const_sql = cmp_const_node.sql(dialect=dialect) if cmp_const_node is not None else "100"

        # A multiplication is moved to the other side as a division, and Postgres divides integers with
        # truncation, so `amount * 2 >= 11` must not become `amount >= 11 / 2` (that is 5, which also
        # matches amount = 5). An exact division keeps the same rows, so it is still worth suggesting.
        if isinstance(operand, exp.Mul) and dialect == "postgres" \
                and _loses_a_fraction(cmp_const_node, arith_const_node):
            return "Move the calculation to the constant side of the comparison."

        if is_col_left:
            orig = f"{operand.sql(dialect=dialect)} {cmp_op_str} {cmp_const_sql}"
            rewrite = f"{column_sql} {cmp_op_str} {cmp_const_sql} {inv_op} {arith_const_sql}"
        else:
            flip = {">": "<", ">=": "<=", "<": ">", "<=": ">=", "=": "=", "<>": "<>"}
            flipped_op = flip.get(cmp_op_str, cmp_op_str)
            orig = f"{cmp_const_sql} {cmp_op_str} {operand.sql(dialect=dialect)}"
            rewrite = f"{column_sql} {flipped_op} {cmp_const_sql} {inv_op} {arith_const_sql}"

        return f"Move the calculation to the constant side, e.g. {rewrite} instead of {orig}."

    # 3. Trim function (TRIM, LTRIM, RTRIM)
    is_trim = isinstance(operand, exp.Trim)
    if not is_trim and isinstance(operand, exp.Func):
        fname = (operand.key or operand.sql_name()).lower()
        is_trim = fname in ("trim", "ltrim", "rtrim")
    if is_trim:
        return (
            f"Store a precomputed trimmed column (or trim the data on write), as functions on "
            f"{column_sql} force a full scan."
        )

    # 4. Case function (UPPER, LOWER)
    is_case = isinstance(operand, (exp.Upper, exp.Lower))
    if not is_case and isinstance(operand, exp.Func):
        fname = (operand.key or operand.sql_name()).lower()
        is_case = fname in ("upper", "lower")
    if is_case:
        if dialect == "bigquery":
            return (
                f"Store or compare a normalized value: a precomputed lowercase column, as functions on "
                f"{column_sql} force a full scan."
            )
        return (
            f"Store or compare a normalized value: a case-insensitive comparison (ILIKE where supported) or "
            f"a precomputed lowercase column, as functions on {column_sql} force a full scan."
        )

    # 5. COALESCE / IFNULL / NVL
    is_coalesce = isinstance(operand, exp.Coalesce)
    if not is_coalesce and isinstance(operand, exp.Func):
        fname = (operand.key or operand.sql_name()).lower()
        is_coalesce = fname in ("coalesce", "ifnull", "nvl")
    if is_coalesce:
        if not isinstance(cmp, exp.EQ):
            return "Compare the raw column where possible, or filter on a partition or indexed column first."
        args = ([operand.this] if operand.this is not None else []) + list(operand.expressions or [])
        if len(args) != 2:
            return "Compare the raw column where possible, or filter on a partition or indexed column first."
        if not isinstance(args[0], exp.Column) or not isinstance(args[1], exp.Literal):
            return "Compare the raw column where possible, or filter on a partition or indexed column first."

        target_val = None
        if cmp is not None:
            if cmp.this == operand:
                target_val = cmp.args.get("expression")
            elif cmp.args.get("expression") == operand:
                target_val = cmp.this

        if not isinstance(target_val, exp.Literal):
            return "Compare the raw column where possible, or filter on a partition or indexed column first."

        target_sql = target_val.sql(dialect=dialect)
        default_sql = args[1].sql(dialect=dialect)

        if default_sql == target_sql:
            return f"Write the NULL case out explicitly: ({column_sql} = {target_sql} OR {column_sql} IS NULL)."
        return f"Filter directly on the column: {column_sql} = {target_sql}."

    # 6. Anything else
    return "Compare the raw column where possible, or filter on a partition or indexed column first."


def lint(statement_tree: exp.Expression, dialect: str = "duckdb",
         table_info: dict[str, dict] | None = None) -> list[Finding]:
    """Lint a read tree (the SELECT part). `table_info` maps lower-case table refs to engine
    metadata; when it says a table is partitioned, GV004 can check the filter."""
    tree = statement_tree
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()

    def add(rule: str, severity: str, message: str, fix: str, node: exp.Expression | None = None) -> None:
        key = (rule, message)
        if key not in seen:
            seen.add(key)
            findings.append(Finding(rule, severity, message, fix, node))

    outer = _outer_select(tree)

    # GV001 select-star (only where it reaches the output or a scan; COUNT(*) is fine;
    # an EXISTS subquery is a semi-join, no engine reads its columns)
    for select in tree.find_all(exp.Select):
        if select.find_ancestor(exp.Exists) is not None:
            continue
        stars = [p for p in select.expressions if _is_star_projection(p)]
        if stars:
            add("GV001", "warn",
                "SELECT * reads every column. Columnar engines (BigQuery, Snowflake, DuckDB on Parquet) "
                "charge and work per column.",
                "List only the columns you need.", stars[0])
            break

    # GV002 unbounded-output and GV006 order-without-limit on the outermost query
    if outer is not None:
        has_limit = bool(outer.args.get("limit") or outer.args.get("fetch"))
        has_from = (outer.args.get("from_") or outer.args.get("from")) is not None
        if has_from and not has_limit and not _has_aggregation(outer):
            add("GV002", "warn",
                "The result has no LIMIT and no aggregation, so it can return every row.",
                "Add a LIMIT for exploration, or aggregate (GROUP BY / COUNT) before returning rows.", outer)
        if outer.args.get("order") and not has_limit:
            add("GV006", "warn",
                "ORDER BY without LIMIT sorts the whole result.",
                "Add a LIMIT, or drop the ORDER BY if the order does not matter.", outer.args["order"])
    for select in tree.find_all(exp.Select):
        if select is outer:
            continue
        if select.args.get("order") and not select.args.get("limit") and not select.find_ancestor(exp.Window):
            add("GV006", "info",
                "ORDER BY inside a subquery without LIMIT is usually ignored but may still cost a sort.",
                "Remove the inner ORDER BY.", select.args["order"])

    # GV016 order-by-random, including inner queries and expressions such as ABS(RANDOM()).
    for order in tree.find_all(exp.Order):
        if order.find(exp.Rand) is not None:
            add("GV016", "warn",
                "ORDER BY RANDOM() / RAND() generates a random key for every input row and orders those keys, "
                "even with LIMIT.",
                "For random row sampling, consider TABLESAMPLE (Postgres, BigQuery, Snowflake) or USING SAMPLE "
                "(DuckDB). Check the engine's sampling semantics before replacing the query.", order)

    # GV017 deep-offset: an OFFSET with an integer literal of 10,000 or more
    for offset in tree.find_all(exp.Offset):
        expr = offset.expression
        if isinstance(expr, exp.Literal) and expr.is_int:
            try:
                val = int(expr.this)
            except (ValueError, TypeError):
                continue
            if val >= DEEP_OFFSET_THRESHOLD:
                add("GV017", "warn",
                    f"OFFSET {val:,} produces and discards {val:,} rows before returning results.",
                    "Use keyset pagination (WHERE id > <last id seen> ORDER BY id LIMIT ...) instead of a deep OFFSET.",
                    offset)

    # GV018 count-for-existence: COUNT(*) compared with zero only to ask "is there any row?"
    for comparison in tree.find_all(exp.GT, exp.GTE, exp.NEQ, exp.EQ, exp.LT):
        kind = _count_for_existence(comparison)
        if kind == "exists":
            add("GV018", "info",
                "A subquery counts every matching row only to test that the count is not zero.",
                "Use EXISTS (SELECT 1 FROM ...): it can stop at the first match.", comparison)
        elif kind == "not exists":
            add("GV018", "info",
                "A subquery counts every matching row only to test that the count is zero.",
                "Use NOT EXISTS (SELECT 1 FROM ...): it can stop at the first match.", comparison)

    # GV019 having-on-group-column: a HAVING condition on grouping columns only filters after the aggregation
    for select in tree.find_all(exp.Select):
        part = _having_on_group_column(select)
        if part is not None:
            add("GV019", "info",
                "This HAVING condition uses only GROUP BY columns, so it filters after the aggregation.",
                "Move it to WHERE: the engine then filters rows before it groups them.", part)

    # GV020 null-comparison: equality/inequality with a literal NULL is never true.
    for comparison in tree.find_all(exp.EQ, exp.NEQ):
        if any(isinstance(side.unnest(), exp.Null) for side in (comparison.this, comparison.expression)):
            # BigQuery's generator reduces the whole comparison to NULL, losing its operands.
            operator = "=" if isinstance(comparison, exp.EQ) else "<>"
            expression = (
                f"{comparison.this.sql(dialect=dialect)} {operator} "
                f"{comparison.expression.sql(dialect=dialect)}"
            )
            add("GV020", "warn",
                f"{expression} is never true: a comparison with NULL gives NULL.",
                "Use IS NULL / IS NOT NULL (or IS NOT DISTINCT FROM if you want NULL = NULL to match).",
                comparison)

    # GV024 limit-without-order: LIMIT with a non-zero OFFSET and no ORDER BY gives random pages
    for select in tree.find_all(exp.Select):
        if select.args.get("limit") and select.args.get("offset") and not select.args.get("order"):
            offset = select.args["offset"].expression
            if isinstance(offset, exp.Literal) and offset.is_int:
                try:
                    if int(offset.this) == 0:
                        continue
                except (TypeError, ValueError):
                    pass
            add("GV024", "info",
                "LIMIT with OFFSET but no ORDER BY can repeat or skip rows between pages.",
                "ORDER BY a unique key, or page with keyset pagination: WHERE id > <last id> ORDER BY id LIMIT n.",
                select.args["offset"])

    # GV025 unordered-row-number: ranking window functions without ORDER BY pick an arbitrary row
    for select in tree.find_all(exp.Select):
        definitions = select.args.get("windows") or []
        named = {d.this.name.lower(): bool(d.args.get("order"))
                 for d in definitions if isinstance(d.this, exp.Identifier)}
        for window in select.find_all(exp.Window):
            if window.find_ancestor(exp.Select) is not select:
                continue
            if any(window is d for d in definitions):
                continue
            if not isinstance(window.this, WINDOW_RANKING_FUNCTIONS):
                continue
            if window.args.get("order"):
                continue
            alias = window.args.get("alias")
            ref = getattr(alias, "name", str(alias) if alias else "").lower()
            if ref and named.get(ref):
                continue
            function = window.this.sql(dialect=dialect)
            add("GV025", "warn",
                f"{function} uses a window without ORDER BY, so the engine picks an arbitrary row.",
                "Add ORDER BY inside OVER (...) (or use a named window that has one) to make the result deterministic.",
                window)

    # GV028 very-long-in-list: an IN (...) list with 500 or more literal values
    for node in tree.find_all(exp.In):
        expressions = node.expressions or []
        if not expressions:
            continue
        if any(isinstance(e, (exp.Subquery, exp.Select, exp.Query)) for e in expressions):
            continue
        count = sum(1 for e in expressions if isinstance(e, exp.Literal))
        if count >= LONG_IN_LIST_THRESHOLD:
            add("GV028", "info",
                f"IN list with {count:,} values is slow to plan, can pass the engine's size limit and fills context.",
                "Join with the query that gave the ids, or use IN (SELECT ...).", node)

    # GV022 always-true-filter: a WHERE branch that cannot filter, such as 1=1 OR ... or x = x
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        condition = where.this.unnest()
        if isinstance(condition, exp.Or) and any(_is_true_constant(part, dialect) for part in _or_parts(condition)):
            add("GV022", "warn",
                "This WHERE has an OR branch that is always true, so the whole filter lets every row through.",
                "Remove the always-true OR branch, or combine the conditions with AND.", where)
        for comparison in where.find_all(exp.EQ):
            if comparison.find_ancestor(exp.Select) is not select:
                continue
            left, right = comparison.this.unnest(), comparison.expression.unnest()
            same_column = (isinstance(left, exp.Column) and isinstance(right, exp.Column)
                           and left.sql(dialect=dialect).lower() == right.sql(dialect=dialect).lower())
            if same_column:
                column = left.sql(dialect=dialect)
                add("GV022", "warn",
                    f"{column} = {column} is true for every non-NULL row, so it filters nothing.",
                    f"Use {column} IS NOT NULL if you mean to drop NULLs, or remove the condition.", comparison)

    # GV023 always-false-filter: contradictory comparisons on one column in the top-level AND.
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        contradiction = _always_false_condition(where.this)
        if contradiction is not None:
            add("GV023", "warn",
                f"The filter can never be true: {contradiction}.",
                "Remove the contradictory condition, or check the values you compare.", where.this)

    # GV030 unused-cte: a WITH part that nothing reads.
    for cte in _unused_ctes(tree):
        add("GV030", "info",
            f"CTE {cte.alias_or_name} is never read: the engine may still run it and readers must skip it.",
            "Remove the unused WITH part.", cte)

    # GV034 distinct-in-semi-join: DISTINCT inside IN (...) or EXISTS (...) is wasted work.
    for node in tree.find_all(exp.In, exp.Exists):
        sub = node.args.get("query") if isinstance(node, exp.In) else node.this
        select = sub.this if isinstance(sub, exp.Subquery) and isinstance(sub.this, exp.Select) else (
            sub if isinstance(sub, exp.Select) else None)
        if select is None or not select.args.get("distinct"):
            continue
        if any(select.args.get(key) for key in ("limit", "offset", "fetch")) or select.args["distinct"].args.get("on"):
            continue   # here DISTINCT decides which rows are left
        add("GV034", "info",
            f"DISTINCT inside {node.sql(dialect=dialect)} does not change the answer: "
            "IN and EXISTS only test whether a value is there.",
            "Remove DISTINCT from the subquery: the engine then avoids a sort or hash of the duplicate keys.",
            node)

    # GV026 filtered-left-join: WHERE on the right table turns a LEFT JOIN into an inner join.
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        parts = _and_parts(where.this)
        for join in select.args.get("joins") or []:
            if (join.args.get("side") or "").upper() != "LEFT":
                continue
            alias = (join.this.alias_or_name or "").lower()
            if not alias:
                continue
            for part in parts:
                part = part.unnest()
                if not isinstance(part, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
                                         exp.In, exp.Like, exp.ILike, exp.Between)):
                    continue
                cols = [c for c in part.find_all(exp.Column) if (c.table or "").lower() == alias]
                if not cols or part.find(exp.Coalesce, exp.If) is not None:
                    continue
                add("GV026", "warn",
                    f"WHERE filters {cols[0].sql(dialect=dialect)} from LEFT JOIN {alias}, "
                    "which drops every unmatched LEFT JOIN row (its columns are NULL).",
                    f"Move {part.sql(dialect=dialect)} into the ON clause, or use an INNER JOIN if that is what you mean.", part)

    # GV027 timestamp-between: BETWEEN two date-only literals on a timestamp column loses the last day.
    for between in tree.find_all(exp.Between):
        col = between.this
        if not isinstance(col, exp.Column):
            continue
        low, high = between.args.get("low"), between.args.get("high")
        if not (isinstance(low, exp.Literal) and isinstance(high, exp.Literal)):
            continue
        if not (low.is_string and high.is_string):
            continue
        if not (_is_date_only(low.this) and _is_date_only(high.this)):
            continue
        col_type = _column_type(col, table_info)
        if col_type:
            if not any(tok in col_type.lower() for tok in ("timestamp", "datetime")):
                continue
        elif not _timestamp_like(col.name):
            continue
        add("GV027", "info",
            f"{col.sql(dialect=dialect)} BETWEEN {low.sql(dialect=dialect)} AND {high.sql(dialect=dialect)} "
            f"stops at midnight at the start of {high.this}, so rows on that last day are left out.",
            f"Compare with a half-open range instead: {col.sql(dialect=dialect)} >= "
            f"{low.sql(dialect=dialect)} AND {col.sql(dialect=dialect)} < <the day after {high.this}>.", between)

    # GV033 or-across-columns: OR of equalities on different columns cannot use one index. BigQuery, Snowflake and
    # ClickHouse have no index per column, so splitting the query would only scan twice.
    for select in () if dialect in ("bigquery", "snowflake", "clickhouse") else tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        parts = _or_parts(where.this)
        if len(parts) < 2:
            continue
        cols: list[exp.Column] = []
        ok = True
        for part in parts:
            part = part.unnest()
            if not isinstance(part, exp.EQ):
                ok = False
                break
            left, right = part.this, part.expression
            if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
                cols.append(left)
            elif isinstance(right, exp.Column) and isinstance(left, exp.Literal):
                cols.append(right)
            else:
                ok = False
                break
        if not ok:
            continue
        keys = {(c.table.lower(), c.name.lower()) for c in cols}
        if len(keys) < 2:
            continue
        names = ", ".join(c.sql(dialect=dialect) for c in cols)
        add("GV033", "info",
            f"OR over different columns ({names}) usually cannot use one index, so the engine may read the whole table.",
            "Split it into two queries with UNION ALL (add AND <first column> IS DISTINCT FROM <first value> "
            "to the second half, because a row that matches both would come back twice).", where.this)

    # GV032 wildcard-table-without-suffix: BigQuery wildcard tables need a _TABLE_SUFFIX filter.
    if dialect == "bigquery":
        for table in tree.find_all(exp.Table):
            if not (table.name or "").endswith("*"):
                continue
            suffix_used = any(
                sel.args.get("where") is not None
                and "_TABLE_SUFFIX" in sel.args["where"].sql(dialect=dialect).upper()
                for sel in tree.find_all(exp.Select)
            )
            if suffix_used:
                continue
            add("GV032", "warn",
                f"Wildcard table {table.sql(dialect=dialect)} reads every matching daily table "
                "because _TABLE_SUFFIX is not filtered.",
                "Add WHERE _TABLE_SUFFIX BETWEEN '20260101' AND '20260131' (or another suffix filter).", table)

    # GV031 endless-recursion: recursive CTE with no stop in its recursive half.
    for with_ in tree.find_all(exp.With):
        if not with_.args.get("recursive"):
            continue
        for cte in with_.expressions:
            name = (cte.alias_or_name or "").lower()
            union = cte.this
            if isinstance(union, exp.Subquery):
                union = union.this
            if not isinstance(union, exp.Union):
                continue
            recursive = union.expression
            if not isinstance(recursive, exp.Select):
                continue
            if (recursive.args.get("where") or recursive.args.get("limit") or recursive.args.get("fetch")
                    or union.args.get("limit") or union.args.get("fetch")):
                continue
            table_names = [t.name.lower() for t in recursive.find_all(exp.Table)]
            if name not in table_names or any(t != name for t in table_names):
                continue
            add("GV031", "warn",
                f"Recursive CTE {cte.alias_or_name} has no WHERE, LIMIT or second table in its recursive part, "
                "so it only stops when the budget runs out.",
                "Add a depth column and a WHERE condition such as WHERE depth < 100.", cte)

    # GV029 unused-join: a LEFT JOIN whose right table nobody uses outside its ON.
    for select in tree.find_all(exp.Select):
        if any(_is_star_projection(p) for p in select.expressions):
            continue
        for join in select.args.get("joins") or []:
            if (join.args.get("side") or "").upper() != "LEFT":
                continue
            alias = (join.this.alias_or_name or "").lower()
            if not alias:
                continue
            used = False
            for node in select.walk():
                if not isinstance(node, exp.Column):
                    continue
                if node.find_ancestor(exp.Join) is join:
                    continue
                if (node.table or "").lower() == alias or not node.table:
                    used = True
                    break
            if not used:
                add("GV029", "info",
                    f"LEFT JOIN {alias} is not used outside its ON condition: "
                    "it costs a scan and can multiply rows.",
                    f"Remove the LEFT JOIN {alias} if nothing in the result needs it.", join)

    # GV021 function-on-join-key: a function or cast wraps one side of a JOIN equality.
    for select in tree.find_all(exp.Select):
        for join in select.args.get("joins") or []:
            on = join.args.get("on")
            if on is None:
                continue
            for cond in _top_and_parts(on):
                if isinstance(cond, exp.Subquery):
                    cond = cond.this
                if not isinstance(cond, exp.EQ):
                    continue
                left, right = cond.this, cond.expression
                hit = None
                for wrapped, other in ((left, right), (right, left)):
                    if not isinstance(wrapped, (exp.Func, exp.Cast)) or isinstance(wrapped, exp.Column):
                        continue
                    cols = [c for c in wrapped.find_all(exp.Column) if c.table]
                    if not cols:
                        continue
                    other_cols = [c for c in other.find_all(exp.Column)]
                    tables = {c.table.lower() for c in cols}
                    if not any((c.table or "").lower() not in tables for c in other_cols):
                        continue
                    hit = cols[0]
                    break
                if hit is not None:
                    add("GV021", "info",
                        f"The join key {hit.sql(dialect=dialect)} is wrapped in a function or cast, "
                        "so clustering, indexes and statistics on that side cannot be used.",
                        "Compare the raw columns, cast the smaller side, or fix the column type upstream.", cond)

    # GV003 cartesian-join / GV008 non-equi-join
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        for join in select.args.get("joins") or []:
            target = join.this
            if isinstance(target, (exp.Unnest, exp.Lateral)) or (
                isinstance(target, exp.Table) and isinstance(target.this, exp.Unnest)
            ):
                continue
            alias = (target.alias_or_name or "").lower()
            kind = (join.args.get("kind") or "").upper()
            condition = _join_condition(join)
            if kind == "CROSS":
                add("GV003", "warn",
                    f"CROSS JOIN with {alias or 'a table'} multiplies row counts (rows A x rows B).",
                    "Make sure one side is tiny, or join on a key instead.", join)
                continue
            if condition is None:
                joined_in_where = where is not None and _where_links_table(where, alias)
                if joined_in_where:
                    add("GV003", "info",
                        f"Comma join with {alias} relies on the WHERE clause for its join key.",
                        "Write it as an explicit JOIN ... ON so a missing key cannot slip in.", join)
                else:
                    add("GV003", "error",
                        f"Join with {alias or 'a table'} has no join condition: a cartesian product.",
                        "Add ON <key> = <key> (or USING). If you really want every combination, write CROSS JOIN.",
                        join)
                continue
            if join.args.get("on") is not None:
                on = join.args["on"]
                link = _on_link(on)
                if link == "constant":
                    add("GV003", "error",
                        f"Join with {alias or 'a table'} has a condition that names no column "
                        f"({on.sql(dialect=dialect)}): a cartesian product.",
                        "Add ON <key> = <key>. If you really want every combination, write CROSS JOIN.",
                        join)
                    continue
                if link == "unlinked":
                    add("GV003", "error",
                        f"Join with {alias or 'a table'} has a condition that does not link the two tables "
                        f"({on.sql(dialect=dialect)}): a cartesian product.",
                        "Compare a column of each table, e.g. ON a.id = b.id. If you really want every "
                        "combination, write CROSS JOIN.",
                        join)
                    continue
                has_eq = any(True for _ in on.find_all(*JOIN_EQUALITIES))
                top_or = isinstance(on, exp.Or)
                if not has_eq or top_or:
                    add("GV008", "warn",
                        f"Join with {alias} uses a non-equality or OR condition; these joins can explode "
                        "and cannot use hash joins.",
                        "Join on equality keys where possible; split OR conditions into UNION ALL.", join)

    # GV004 missing-partition-filter (needs engine metadata)
    if table_info:
        where_columns = {
            col.name.lower()
            for select in tree.find_all(exp.Select)
            if select.args.get("where") is not None
            for col in select.args["where"].find_all(exp.Column)
        }
        for table in base_tables(tree, dialect):
            info = table_info.get(table_ref(table, dialect).lower())
            if not info:
                continue
            part = (info.get("partitioned_by") or "")
            part_cols = [p.strip().lower() for p in str(part).split(",") if p.strip()]
            if part_cols and not any(p in where_columns for p in part_cols):
                add("GV004", "error",
                    f"{table_ref(table, dialect)} is partitioned by {', '.join(part_cols)} but the query does not "
                    "filter on it, so every partition is scanned.",
                    f"Add a WHERE filter on {part_cols[0]} (for example a date range).", table)

    # GV005 function-on-filter-column
    for select in tree.find_all(exp.Select):
        where = select.args.get("where")
        if where is None:
            continue
        for cmp in where.find_all(*COMPARISONS):
            operands = [cmp.this, cmp.args.get("expression")]
            for operand in operands:
                if isinstance(operand, (exp.Func, exp.Cast, exp.Binary)) and not isinstance(operand, exp.Column):
                    if isinstance(operand, (exp.Binary,)) and not isinstance(operand, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
                        continue
                    cols = list(operand.find_all(exp.Column))
                    if cols and not isinstance(operand, exp.AggFunc):
                        col_sql = cols[0].sql(dialect=dialect)
                        add("GV005", "warn",
                            f"The filter wraps {col_sql} in a function or calculation, which "
                            "blocks partition pruning and min/max skipping.",
                            _gv005_fix(operand, col_sql, dialect, cmp), cmp)
                        break

    # GV007 exact-count-distinct
    for count in tree.find_all(exp.Count):
        if isinstance(count.this, exp.Distinct):
            add("GV007", "info",
                "COUNT(DISTINCT ...) is exact and memory-heavy on big data.",
                "If an estimate is fine, use APPROX_COUNT_DISTINCT (or the engine's HLL function).", count)
            break

    # GV009 union-distinct
    for union in tree.find_all(exp.Union):
        if union.args.get("distinct"):
            add("GV009", "info",
                "UNION removes duplicates, which needs a full sort or hash of both sides.",
                "Use UNION ALL if duplicates are impossible or acceptable.", union)
            break

    # GV010 scalar subquery in the SELECT list
    for select in tree.find_all(exp.Select):
        for projection in select.expressions:
            if any(isinstance(n, exp.Subquery) for n in projection.walk()):
                add("GV010", "info",
                    "A subquery in the SELECT list can run once per row on some engines.",
                    "Rewrite it as a JOIN on a pre-aggregated subquery.", projection)
                break

    # GV011 window-without-partition
    for window in tree.find_all(exp.Window):
        if not window.args.get("partition_by") and window.args.get("order"):
            add("GV011", "warn",
                "A window function with ORDER BY but no PARTITION BY puts every row in one partition "
                "(one worker, one big sort).",
                "Add PARTITION BY a key, or compute it on a smaller result.", window)
            break

    # GV012 NOT IN (subquery)
    for not_node in tree.find_all(exp.Not):
        inner = not_node.this
        if isinstance(inner, exp.In) and inner.args.get("query") is not None:
            add("GV012", "info",
                "NOT IN (subquery) returns nothing if the subquery has a NULL, and often plans badly.",
                "Use NOT EXISTS or a LEFT JOIN ... WHERE key IS NULL.", not_node)
            break

    # GV013 LIKE / ILIKE with a leading wildcard
    for like in tree.find_all(exp.Like, exp.ILike):
        pattern = like.expression
        if isinstance(pattern, exp.Literal) and pattern.is_string and pattern.name[:1] in ("%", "_"):
            add("GV013", "info",
                f"{like.sql(dialect=dialect)} starts with a wildcard, so no index or min/max statistics can help: "
                "it scans every value.",
                "Filter on another (partition or indexed) column first, or use the engine's full-text / "
                "n-gram search.", like)
            break

    # GV015 fan-trap (kept narrow on purpose: only the `one.id = many.x_id` naming pattern counts)
    for select in tree.find_all(exp.Select):
        trap = _fan_trap(select, tree)
        if trap is not None:
            agg, one, many, cond = trap
            add("GV015", "warn",
                f"{agg.sql(dialect=dialect)} adds up a column of {one} after the join {cond.sql(dialect=dialect)}: "
                f"each {one} row repeats once per matching {many} row, so the total can be multiplied (fan trap).",
                f"Aggregate {many} per key in a subquery before the join, or compute the {one} total separately.",
                agg)

    # GV014 sensitive-column-in-output (column names, lineage, default policy; preflight adds the connection policy)
    from .guard import lint_findings

    for severity, message, fix in lint_findings(tree, dialect, table_info):
        add("GV014", severity, message, fix)

    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], f.rule))
    return findings


def _fan_trap(select: exp.Select, tree: exp.Expression) -> tuple[exp.Expression, str, str, exp.EQ] | None:
    """SUM/AVG/COUNT of a column from the 'one' side of `one.id = many.<x>_id`, in an aggregating SELECT.

    The many side must be a base table (a subquery or CTE may already be aggregated per key), and the query
    must not group by the many side's own id (then each group has one many row)."""
    if not _has_aggregation(select):
        return None
    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    sources: dict[str, exp.Expression] = {}
    from_ = select.args.get("from_") or select.args.get("from")
    for item in ([from_.this] if from_ is not None else []) + [j.this for j in select.args.get("joins") or []]:
        sources[(item.alias_or_name or "").lower()] = item
    group_cols = {(c.table.lower(), c.name.lower()) for c in (select.args.get("group") or exp.Group()).find_all(exp.Column)}
    for join in select.args.get("joins") or []:
        cond = join.args.get("on")
        if not (isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column)
                and isinstance(cond.expression, exp.Column)):
            continue
        left, right = cond.this, cond.expression
        if not (left.table and right.table) or left.table.lower() == right.table.lower():
            continue
        sides = [(left.table.lower(), left.name.lower()), (right.table.lower(), right.name.lower())]
        ones = [s for s in sides if s[1] == "id"]
        manys = [s for s in sides if s[1] != "id" and s[1].endswith("_id")]
        if len(ones) != 1 or len(manys) != 1:
            continue
        one, many = ones[0][0], manys[0][0]
        many_src = sources.get(many)
        if not (isinstance(many_src, exp.Table) and isinstance(many_src.this, exp.Identifier)) or (
                many_src.name.lower() in cte_names and not many_src.args.get("db")):
            continue
        if one not in sources or (many, "id") in group_cols:
            continue
        if _anti_join(select, join, many):
            continue
        for projection in select.expressions:
            for agg in projection.find_all(exp.Sum, exp.Avg, exp.Count):
                if agg.find_ancestor(exp.Window) or agg.find_ancestor(exp.Select) is not select:
                    continue
                if isinstance(agg.this, exp.Distinct):
                    continue
                cols = list(agg.find_all(exp.Column))
                if cols and all(c.table and c.table.lower() == one for c in cols):
                    return agg, one, many, cond
    return None


def _anti_join(select: exp.Select, join: exp.Join, many: str) -> bool:
    """LEFT JOIN many ... WHERE many.<col> IS NULL keeps only the rows with no match: each one row once."""
    side = (join.args.get("side") or "").upper()
    joined = (join.this.alias_or_name or "").lower()
    if not ((side == "LEFT" and joined == many) or (side == "RIGHT" and joined != many)):
        return False
    where = select.args.get("where")
    if where is None:
        return False
    conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
    return any(isinstance(c, exp.Is) and isinstance(c.expression, exp.Null) and isinstance(c.this, exp.Column)
               and (c.this.table or "").lower() == many for c in conds)


def summarize(findings: list[Finding]) -> dict[str, int]:
    out = {"error": 0, "warn": 0, "info": 0}
    for f in findings:
        out[f.severity] += 1
    return out


def _literal_number(node: exp.Expression) -> float | None:
    node = node.unnest()
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
        try:
            return -float(node.this.this)
        except (TypeError, ValueError):
            return None
    if isinstance(node, exp.Literal) and node.is_number:
        try:
            return float(node.this)
        except (TypeError, ValueError):
            return None
    return None


def _always_false_condition(condition: exp.Expression) -> str | None:
    eqs: dict[tuple[str, str], list[tuple[str, exp.Column, exp.Literal]]] = {}
    lower: dict[tuple[str, str], list[tuple[float, str, exp.Column, bool]]] = {}
    upper: dict[tuple[str, str], list[tuple[float, str, exp.Column, bool]]] = {}
    ops = {exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.EQ: "="}
    flipped = {exp.GT: exp.LT, exp.GTE: exp.LTE, exp.LT: exp.GT, exp.LTE: exp.GTE, exp.EQ: exp.EQ}
    for part in _and_parts(condition):
        part = part.unnest()
        if type(part) not in ops:
            continue
        left, right = part.this, part.expression
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
            col, lit, op = left, right, type(part)
        elif isinstance(right, exp.Column) and isinstance(left, exp.Literal):
            col, lit, op = right, left, flipped[type(part)]
        else:
            continue
        key = ((col.table or "").lower(), col.name.lower())
        val_sql = lit.sql()
        if op is exp.EQ:
            seen = eqs.setdefault(key, [])
            number = _literal_number(lit)
            if seen and (number is None) != (_literal_number(seen[0][2]) is None):
                continue   # '1' and 1: the engine casts one of them
            if not any(v == val_sql or (number is not None and number == _literal_number(n)) for v, _, n in seen):
                seen.append((val_sql, col, lit))
            if len(seen) > 1:
                return f"{col.sql()} is compared with {seen[0][0]} and {val_sql}"
            continue
        num = _literal_number(lit)
        if num is None:
            continue
        if op in (exp.GT, exp.GTE):
            lower.setdefault(key, []).append((num, val_sql, col, op is exp.GT))
        else:
            upper.setdefault(key, []).append((num, val_sql, col, op is exp.LT))
    for key in set(lower) & set(upper):
        for lv, ls, col, lstrict in lower[key]:
            for uv, us, _, ustrict in upper[key]:
                if lv > uv or (lv == uv and (lstrict or ustrict)):
                    return f"{col.sql()} is above {ls} and below {us}"
    return None


def _unused_ctes(tree: exp.Expression) -> list[exp.CTE]:
    ctes = [c for c in tree.find_all(exp.CTE) if c.alias_or_name]
    names = {c.alias_or_name.lower(): c for c in ctes}
    if not names:
        return []
    writes = {n for n, c in names.items()
              if c.this.find(exp.Insert, exp.Update, exp.Delete, exp.Merge) is not None}
    inside = {id(t) for c in names.values() for t in c.this.find_all(exp.Table)}
    main_refs = {t.name.lower() for t in tree.find_all(exp.Table)
                 if id(t) not in inside and t.name.lower() in names}
    graph = {n: {t.name.lower() for t in c.this.find_all(exp.Table) if t.name.lower() in names}
             for n, c in names.items()}
    used = set(main_refs)
    changed = True
    while changed:
        changed = False
        for name in list(used):
            for dep in graph.get(name, ()):
                if dep not in used:
                    used.add(dep)
                    changed = True
    return [c for n, c in names.items() if n not in used and n not in writes]


def _is_date_only(text: str) -> bool:
    return len(text) == 10 and text[4] == "-" and text[7] == "-" and text.replace("-", "").isdigit()


def _timestamp_like(name: str) -> bool:
    low = name.lower()
    if low.endswith("_date") or low.endswith("_day") or low == "date":
        return False
    if low in ("ts", "timestamp") or low.endswith(("_ts", "_at", "_time")):
        return True
    return "timestamp" in low


def _column_type(col: exp.Column, table_info: dict[str, dict] | None) -> str | None:
    if not table_info:
        return None
    for info in table_info.values():
        for c in (info or {}).get("columns") or []:
            if str(c.get("name", "")).lower() == col.name.lower():
                typ = str(c.get("type", ""))
                if typ:
                    return typ
    return None


def _top_and_parts(node: exp.Expression) -> list[exp.Expression]:
    node = node.unnest()
    if isinstance(node, exp.Paren) and node.this is not None:
        return _top_and_parts(node.this)
    if isinstance(node, exp.And):
        return _top_and_parts(node.this) + _top_and_parts(node.expression)
    return [node]
