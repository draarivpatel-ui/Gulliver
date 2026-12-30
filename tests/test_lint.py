import pytest

from gulliver.lint import lint
from gulliver.sqlsafety import classify


def rules(sql, dialect="duckdb", table_info=None):
    stmt = classify(sql, dialect)
    return {f.rule: f.severity for f in lint(stmt.select, dialect, table_info)}


def test_clean_aggregate_has_no_findings():
    assert rules("select country, count(*) from users where signup_date >= '2024-01-01' group by 1") == {}


def test_unbounded_output_absent_when_the_outer_query_aggregates():
    for sql in ("select count(*) from events",
                "select country, count(*) from users group by 1",
                "select exists (select 1 from orders) as any_orders",
                "select (select count(*) from events) as n",
                "select 1"):
        for dialect in ("duckdb", "postgres"):
            assert "GV002" not in rules(sql, dialect), (sql, dialect)


def test_aggregate_in_a_scalar_subquery_does_not_collapse_the_outer_rows():
    # The COUNT(*) belongs to the subquery: the outer query still returns one row per user.
    for dialect in ("duckdb", "postgres"):
        r = rules("select u.id, (select count(*) from orders o where o.user_id = u.id) as n from users u",
                  dialect)
        assert r["GV002"] == "warn", (r, dialect)


def test_unbounded_output_still_reported_for_a_plain_select():
    for dialect in ("duckdb", "postgres"):
        assert rules("select id from users", dialect)["GV002"] == "warn"


def test_select_star_and_unbounded_output():
    r = rules("select * from events")
    assert r["GV001"] == "warn"
    assert r["GV002"] == "warn"


def test_exists_subquery_star_is_not_a_scan():
    for dialect in ("duckdb", "postgres"):
        sql = "select u.id from users u where exists (select * from orders o where o.user_id = u.id) limit 10"
        assert "GV001" not in rules(sql, dialect), dialect
        not_exists = sql.replace("exists", "not exists")
        assert "GV001" not in rules(not_exists, dialect), dialect


def test_star_after_an_exists_subquery_is_still_found():
    derived = ("select u.id from users u where exists (select * from orders o where o.user_id = u.id) "
               "and u.id in (select * from ids) limit 10")
    assert rules(derived)["GV001"] == "warn"
    nested = ("select u.id from users u where exists (select * from orders o where o.user_id = u.id) "
              "and exists (select 1 from flags f where f.user_id = u.id) limit 10")
    assert "GV001" not in rules(nested)


def test_plain_and_derived_table_star_still_warn():
    assert rules("select * from users limit 10")["GV001"] == "warn"
    assert rules("select id from (select * from users) t limit 10")["GV001"] == "warn"
    assert rules("select * from users limit 10", "postgres")["GV001"] == "warn"


def test_limit_removes_unbounded_warning():
    assert "GV002" not in rules("select id from events limit 10")


def test_missing_join_condition_is_an_error():
    assert rules("select e.id from events e, users u")["GV003"] == "error"


def test_natural_join_has_an_implicit_key_and_is_not_cartesian():
    for sql in ("select a from t natural join u limit 5",
                "select a from t natural left join u limit 5"):
        for dialect in ("duckdb", "postgres"):
            assert "GV003" not in rules(sql, dialect), (sql, dialect)


def test_comma_join_with_where_key_is_info():
    assert rules("select e.id from events e, users u where e.user_id = u.user_id limit 5")["GV003"] == "info"


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "snowflake"])
def test_comma_join_with_null_safe_where_key_is_info(dialect):
    sql = "select e.id from events e, users u where e.user_id is not distinct from u.user_id limit 5"
    assert rules(sql, dialect)["GV003"] == "info"


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "bigquery", "snowflake", "clickhouse"])
def test_comma_join_null_safe_where_key_matches_plain_equality(dialect):
    equality = rules("select e.id from events e, users u where e.user_id = u.user_id limit 5", dialect)
    null_safe = rules(
        "select e.id from events e, users u where e.user_id is not distinct from u.user_id limit 5",
        dialect,
    )
    assert null_safe == equality


@pytest.mark.parametrize("condition", [
    "u.id = u.id",
    "u.x = u.y",
    "u.id is not distinct from u.id",
    "u.x is not distinct from u.y",
    "u.id = u.id and 1=1",
    "id = 1",
    "id = id",
    "u.id = 1 and id = 1",
    "e.user_id is distinct from u.user_id",
    "exists (select 1 from accounts a where a.user_id = u.id)",
    "exists (select 1 from accounts a where a.user_id is not distinct from u.id)",
    "u.id = (select max(a.user_id) from accounts a)",
])
def test_comma_join_where_condition_must_link_the_tables(condition):
    r = rules(f"select e.id from events e, users u where {condition} limit 5")
    assert r["GV003"] == "error"


@pytest.mark.parametrize("operator", ["=", "is not distinct from"])
def test_comma_join_with_two_unqualified_columns_may_be_a_key(operator):
    sql = f"select e.id from events e, users u where user_id {operator} id limit 5"
    assert rules(sql)["GV003"] == "info"


def test_cross_join_is_a_warning():
    assert rules("select e.id from events e cross join users u limit 5")["GV003"] == "warn"


def test_unnest_join_is_not_cartesian():
    r = rules("select x from t, unnest(t.arr) as x limit 5", "bigquery")
    assert "GV003" not in r


def test_non_equi_join():
    assert rules("select a.id from a join b on a.ts between b.start_ts and b.end_ts limit 5")["GV008"] == "warn"


@pytest.mark.parametrize("on", ["1=1", "true", "'a' = 'a'", "t.id = t.id", "u.x = u.y", "t.id = t.id and 1=1"])
def test_join_condition_that_does_not_link_the_tables_is_a_cartesian_error(on):
    r = rules(f"select t.a from t join u on {on} limit 5")
    assert r["GV003"] == "error"
    assert "GV008" not in r


@pytest.mark.parametrize("on", [
    "t.id = u.id",
    "t.id = u.id and 1=1",
    "t.id = u.id and u.kind = 'x'",
    "1=1 and t.id = u.id",
    "id = user_id",
])
def test_join_condition_with_a_real_key_or_unknown_columns_is_not_flagged(on):
    r = rules(f"select t.a from t join u on {on} limit 5")
    assert "GV003" not in r


@pytest.mark.parametrize("on", [
    "t.id is not distinct from u.id",
    "t.id is not distinct from u.id and u.kind = 'x'",
])
def test_join_condition_with_null_safe_equality_is_not_flagged(on):
    r = rules(f"select t.a from t join u on {on} limit 5")
    assert "GV003" not in r
    assert "GV008" not in r


def test_clickhouse_spaceship_join_condition_is_not_flagged():
    r = rules("select t.a from t join u on t.id <=> u.id limit 5", "clickhouse")
    assert "GV003" not in r
    assert "GV008" not in r


def test_join_condition_with_is_distinct_from_is_non_equi():
    assert rules("select t.a from t join u on t.id is distinct from u.id limit 5")["GV008"] == "warn"


def test_join_using_and_cross_join_behave_as_before():
    assert "GV003" not in rules("select a from t join u using (id) limit 5")
    assert rules("select a from t cross join u limit 5")["GV003"] == "warn"


def test_unlinked_condition_message_names_the_condition():
    stmt = classify("select t.a from t join u on t.id = t.id limit 5", "duckdb")
    finding, = [f for f in lint(stmt.select, "duckdb") if f.rule == "GV003"]
    assert "does not link the two tables" in finding.message
    assert "t.id = t.id" in finding.message


def test_missing_partition_filter_uses_metadata():
    info = {"events": {"partitioned_by": "event_date"}}
    assert rules("select count(*) from events", table_info=info)["GV004"] == "error"
    assert "GV004" not in rules("select count(*) from events where event_date = '2026-01-01'", table_info=info)


def test_function_on_filter_column():
    assert rules("select count(*) from events where date(ts) = '2024-01-01'")["GV005"] == "warn"
    assert "GV005" not in rules("select count(*) from events where ts >= '2024-01-01'")


@pytest.mark.parametrize("dialect", ["duckdb", "bigquery"])
def test_gv005_contextual_fix_advice(dialect):
    def get_fix(sql):
        stmt = classify(sql, dialect)
        findings = lint(stmt.select, dialect)
        for f in findings:
            if f.rule == "GV005":
                return f.fix
        return None

    # 1. Date / time function and casts
    fix_date = get_fix("select a from t where date(created_at) = '2024-01-01' limit 5")
    assert fix_date is not None
    assert "Compare the raw column to a constant range" in fix_date
    assert "created_at >= '2024-01-01'" in fix_date
    assert "DATE(created_at)" in fix_date
    assert "ts" not in fix_date

    fix_cast = get_fix("select a from t where cast(event_time as date) = '2024-01-01' limit 5")
    assert fix_cast is not None
    assert "Compare the raw column to a constant range" in fix_cast
    assert "event_time >= '2024-01-01'" in fix_cast
    assert "ts" not in fix_cast

    # 2. Arithmetic with constants (+ - * /)
    fix_mul = get_fix("select a from t where amount * 1.2 > 100 limit 5")
    assert fix_mul == "Move the calculation to the constant side, e.g. amount > 100 / 1.2 instead of amount * 1.2 > 100."
    assert "ts" not in fix_mul

    fix_cmp_left = get_fix("select a from t where 100 < amount * 1.2 limit 5")
    assert fix_cmp_left == "Move the calculation to the constant side, e.g. amount > 100 / 1.2 instead of 100 < amount * 1.2."
    assert "ts" not in fix_cmp_left

    fix_add = get_fix("select a from t where amount + 5 > 100 limit 5")
    assert fix_add == "Move the calculation to the constant side, e.g. amount > 100 - 5 instead of amount + 5 > 100."
    assert "ts" not in fix_add

    fix_sub = get_fix("select a from t where amount - 5 > 100 limit 5")
    assert fix_sub == "Move the calculation to the constant side, e.g. amount > 100 + 5 instead of amount - 5 > 100."
    assert "ts" not in fix_sub

    fix_div = get_fix("select a from t where amount / 2 > 10 limit 5")
    assert fix_div == "Move the calculation to the constant side, e.g. amount > 10 * 2 instead of amount / 2 > 10."
    assert "ts" not in fix_div

    fix_non_comm = get_fix("select a from t where 5 - amount > 100 limit 5")
    assert fix_non_comm == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_non_comm

    fix_neg = get_fix("select a from t where amount * -2 > 100 limit 5")
    assert fix_neg == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_neg

    fix_nested_paren = get_fix("select a from t where (amount + 5) * 2 > 100 limit 5")
    assert fix_nested_paren == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_nested_paren

    fix_nested_op = get_fix("select a from t where amount * 2 + 5 > 100 limit 5")
    assert fix_nested_op == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_nested_op

    fix_between = get_fix("select a from t where amount + 5 between 10 and 20 limit 5")
    assert fix_between == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_between

    fix_in = get_fix("select a from t where amount * 2 in (10, 20) limit 5")
    assert fix_in == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_in

    fix_zero = get_fix("select a from t where amount * 0 > 1 limit 5")
    assert fix_zero == "Move the calculation to the constant side of the comparison."
    assert "ts" not in fix_zero

    # 3. Case or trim function
    fix_case = get_fix("select a from t where upper(user_name) like 'A%' limit 5")
    assert fix_case is not None
    assert "user_name" in fix_case
    assert "functions on user_name force a full scan" in fix_case
    if dialect == "bigquery":
        assert "precomputed lowercase column" in fix_case
        assert "ILIKE" not in fix_case
    else:
        assert "ILIKE where supported" in fix_case
    assert "ts" not in fix_case

    fix_trim = get_fix("select id from t where trim(name) = 'a' limit 5")
    assert fix_trim == "Store a precomputed trimmed column (or trim the data on write), as functions on name force a full scan."

    fix_ltrim = get_fix("select id from t where ltrim(name) = 'a' limit 5")
    assert fix_ltrim == "Store a precomputed trimmed column (or trim the data on write), as functions on name force a full scan."

    fix_rtrim = get_fix("select id from t where rtrim(name) = 'a' limit 5")
    assert fix_rtrim == "Store a precomputed trimmed column (or trim the data on write), as functions on name force a full scan."

    # 4. COALESCE / NULL handling
    fix_null_match = get_fix("select a from t where coalesce(order_status, 'x') = 'x' limit 5")
    assert fix_null_match == "Write the NULL case out explicitly: (order_status = 'x' OR order_status IS NULL)."
    assert "ts" not in fix_null_match

    fix_null_diff = get_fix("select a from t where coalesce(status, 'unknown') = 'x' limit 5")
    assert fix_null_diff == "Filter directly on the column: status = 'x'."
    assert "ts" not in fix_null_diff

    fix_null_col = get_fix("select id from t where coalesce(status, other_col) = 'x' limit 5")
    assert fix_null_col == "Compare the raw column where possible, or filter on a partition or indexed column first."

    fix_null_upper = get_fix("select id from t where coalesce(upper(name), 'X') = 'X' limit 5")
    assert fix_null_upper == "Compare the raw column where possible, or filter on a partition or indexed column first."

    fix_null_neq = get_fix("select a from t where coalesce(status, 'x') <> 'x' limit 5")
    assert fix_null_neq == "Compare the raw column where possible, or filter on a partition or indexed column first."
    assert "ts" not in fix_null_neq

    fix_null_in = get_fix("select a from t where coalesce(status, 'x') in ('x', 'y') limit 5")
    assert fix_null_in == "Compare the raw column where possible, or filter on a partition or indexed column first."
    assert "ts" not in fix_null_in

    # 5. Other function fallback
    fix_other = get_fix("select a from t where substr(country_code, 1, 2) = 'NL' limit 5")
    assert fix_other is not None
    assert fix_other == "Compare the raw column where possible, or filter on a partition or indexed column first."
    assert "ts" not in fix_other


def test_gv005_postgres_div_integer_division():
    stmt_pg = classify("select id from t where amount / 2 > 10 limit 5", "postgres")
    findings_pg = [f for f in lint(stmt_pg.select, "postgres") if f.rule == "GV005"]
    assert len(findings_pg) == 1
    assert findings_pg[0].fix == "Move the calculation to the constant side of the comparison."

    stmt_duck = classify("select id from t where amount / 2 > 10 limit 5", "duckdb")
    findings_duck = [f for f in lint(stmt_duck.select, "duckdb") if f.rule == "GV005"]
    assert len(findings_duck) == 1
    assert findings_duck[0].fix == "Move the calculation to the constant side, e.g. amount > 10 * 2 instead of amount / 2 > 10."


def test_gv005_postgres_mul_is_not_rewritten_as_a_truncating_division():
    """`amount * 2 >= 11` must not become `amount >= 11 / 2`: Postgres truncates that to 5."""

    def fix(sql, dialect):
        stmt = classify(sql, dialect)
        findings = [f for f in lint(stmt.select, dialect) if f.rule == "GV005"]
        assert len(findings) == 1, (sql, dialect)
        return findings[0].fix

    generic = "Move the calculation to the constant side of the comparison."
    assert fix("select id from t where amount * 2 >= 11 limit 5", "postgres") == generic
    # Same comparison written the other way round, and with a negative constant.
    assert fix("select id from t where 11 <= amount * 2 limit 5", "postgres") == generic
    assert fix("select id from t where amount * 2 >= -11 limit 5", "postgres") == generic
    # An exact division changes nothing on Postgres, so the concrete rewrite is still offered.
    assert fix("select id from t where amount * 2 >= 10 limit 5", "postgres") == (
        "Move the calculation to the constant side, e.g. amount >= 10 / 2 instead of amount * 2 >= 10.")
    # A decimal on either side is divided as numeric by Postgres, so it keeps the concrete rewrite.
    assert fix("select id from t where amount * 1.2 > 100 limit 5", "postgres") == (
        "Move the calculation to the constant side, e.g. amount > 100 / 1.2 instead of amount * 1.2 > 100.")
    assert fix("select id from t where amount * 2.0 >= 11 limit 5", "postgres") == (
        "Move the calculation to the constant side, e.g. amount >= 11 / 2.0 instead of amount * 2.0 >= 11.")
    # DuckDB, BigQuery and Snowflake divide with decimals, so nothing changes for them.
    for dialect in ("duckdb", "bigquery", "snowflake"):
        assert fix("select id from t where amount * 2 >= 11 limit 5", dialect) == (
            "Move the calculation to the constant side, e.g. amount >= 11 / 2 instead of amount * 2 >= 11.")


def test_order_without_limit():
    assert rules("select id from events order by id")["GV006"] == "warn"


@pytest.mark.parametrize("dialect, function", [("duckdb", "random()"), ("postgres", "random()"),
                                               ("bigquery", "rand()")])
@pytest.mark.parametrize("suffix", ["", " limit 100"])
def test_order_by_random_warns_even_with_limit(dialect, function, suffix):
    stmt = classify(f"select id from events order by {function}{suffix}", dialect)
    finding, = [f for f in lint(stmt.select, dialect) if f.rule == "GV016"]
    assert finding.severity == "warn"
    assert finding.name == "order-by-random"
    assert "TABLESAMPLE" in finding.fix and "USING SAMPLE" in finding.fix
    assert finding.node is not None


@pytest.mark.parametrize("sql", [
    "select random() as r from events limit 10",
    "select id from events where random() < 0.1 limit 10",
    "select random() as r from events order by id limit 10",
    "select id from events order by id limit 10",
])
def test_random_outside_order_by_does_not_warn(sql):
    assert "GV016" not in rules(sql)


def test_order_by_random_inside_subquery_and_expression():
    sql = "select id from (select id from events order by abs(random()) limit 100) sample limit 10"
    assert rules(sql)["GV016"] == "warn"


def test_order_by_random_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV016"]
    assert rule["name"] == "order-by-random"
    assert rule["default_severity"] == "warn"
    assert rule["autofix"] == "none"
    assert "TABLESAMPLE" in rule["fix"] and "USING SAMPLE" in rule["fix"]


def test_count_distinct_union_window_not_in():
    r = rules("select count(distinct user_id) from events")
    assert r["GV007"] == "info"
    assert rules("select id from a union select id from b")["GV009"] == "info"
    assert rules("select id, row_number() over (order by ts) from events limit 5")["GV011"] == "warn"
    assert rules("select id from a where id not in (select id from b) limit 5")["GV012"] == "info"


def test_scalar_subquery_in_select():
    assert rules("select id, (select max(x) from b where b.id = a.id) from a limit 5")["GV010"] == "info"


def test_leading_wildcard_like_is_info():
    assert rules("select a from t where b like '%x'")["GV013"] == "info"
    assert rules("select a from t where b like '_x'")["GV013"] == "info"
    assert rules("select a from t where b ilike '%x%' limit 5")["GV013"] == "info"
    assert rules("select a from t where b ilike '__x%' limit 5")["GV013"] == "info"
    assert "GV013" not in rules("select a from t where b like 'x%'")
    assert "GV013" not in rules("select a from t where b like 'a_c'")
    # an escaped underscore is a literal prefix, not a wildcard
    assert "GV013" not in rules("select a from t where b like '\\_x' escape '\\'")


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "bigquery"])
def test_deep_offset_flagged_across_dialects(dialect):
    stmt = classify("select id from events order by id limit 50 offset 200000", dialect)
    findings = [f for f in lint(stmt.select, dialect) if f.rule == "GV017"]
    assert len(findings) == 1
    assert findings[0].severity == "warn"
    assert findings[0].name == "deep-offset"
    assert "keyset pagination" in findings[0].fix.lower()
    assert findings[0].node is not None


def test_deep_offset_fetch_next_postgres():
    stmt = classify("select id from events offset 200000 rows fetch next 50 rows only", "postgres")
    findings = [f for f in lint(stmt.select, "postgres") if f.rule == "GV017"]
    assert len(findings) == 1
    assert findings[0].severity == "warn"
    assert "keyset pagination" in findings[0].fix.lower()


def test_deep_offset_in_subquery():
    stmt = classify("select * from (select id from events offset 200000)", "duckdb")
    findings = [f for f in lint(stmt.select, "duckdb") if f.rule == "GV017"]
    assert len(findings) == 1
    assert findings[0].severity == "warn"


@pytest.mark.parametrize("sql", [
    "select id from events offset 100",
    "select id from events offset 9999",
    "select id from events offset ?",
    "select id from events limit 50",
])
def test_deep_offset_negatives(sql):
    stmt = classify(sql, "duckdb")
    findings = [f for f in lint(stmt.select, "duckdb") if f.rule == "GV017"]
    assert len(findings) == 0


COUNT_SUBQUERY = "(select count(*) from orders o where o.user_id = u.id)"


@pytest.mark.parametrize("dialect", ["duckdb", "postgres"])
@pytest.mark.parametrize("sql", [
    f"select u.id from users u where {COUNT_SUBQUERY} > 0 limit 10",
    f"select u.id from users u where {COUNT_SUBQUERY} >= 1 limit 10",
    f"select u.id from users u where {COUNT_SUBQUERY} <> 0 limit 10",
    f"select u.id from users u where 0 < {COUNT_SUBQUERY} limit 10",
    "select u.id from users u where (select count(1) from orders o where o.user_id = u.id) > 0 limit 10",
    f"select u.id from users u where {COUNT_SUBQUERY} = 0 limit 10",
    f"select u.id from users u where {COUNT_SUBQUERY} < 1 limit 10",
])
def test_count_for_existence_flagged(sql, dialect):
    stmt = classify(sql, dialect)
    findings = [f for f in lint(stmt.select, dialect) if f.rule == "GV018"]
    assert len(findings) == 1, (sql, dialect, findings)
    assert findings[0].severity == "info"
    assert findings[0].name == "count-for-existence"
    assert findings[0].node is not None


def test_count_for_existence_suggests_exists():
    stmt = classify(f"select u.id from users u where {COUNT_SUBQUERY} > 0 limit 10", "duckdb")
    finding, = [f for f in lint(stmt.select, "duckdb") if f.rule == "GV018"]
    assert "EXISTS" in finding.fix
    assert "NOT EXISTS" not in finding.fix


def test_count_for_existence_suggests_not_exists():
    stmt = classify(f"select u.id from users u where {COUNT_SUBQUERY} = 0 limit 10", "duckdb")
    finding, = [f for f in lint(stmt.select, "duckdb") if f.rule == "GV018"]
    assert "NOT EXISTS" in finding.fix


def test_count_for_existence_in_case_when():
    # GV010 may fire on the same subquery; that is fine.
    sql = "select case when (select count(*) from orders o) > 0 then 1 else 0 end as n from users limit 10"
    assert rules(sql)["GV018"] == "info"


@pytest.mark.parametrize("sql", [
    f"select u.id from users u where {COUNT_SUBQUERY} > 5 limit 10",
    f"select u.id from users u where {COUNT_SUBQUERY} = 3 limit 10",
    f"select u.id from users u where {COUNT_SUBQUERY} >= 2 limit 10",
    "select u.id from users u where (select count(*) from orders o group by o.user_id) > 0 limit 10",
    "select u.id from users u where (select count(o.id) from orders o) > 0 limit 10",
    "select user_id from orders group by user_id having count(*) > 0",
    "select count(*) from users",
    "select u.id from users u where exists (select 1 from orders o where o.user_id = u.id) limit 10",
])
def test_count_for_existence_not_flagged(sql):
    assert "GV018" not in rules(sql), sql


def test_count_for_existence_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV018"]
    assert rule["name"] == "count-for-existence"
    assert rule["default_severity"] == "info"
    assert rule["autofix"] == "none"
    assert "EXISTS" in rule["fix"]


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "bigquery", "snowflake"])
@pytest.mark.parametrize("comparison", [
    "amount = NULL", "amount <> NULL", "amount != NULL",
    "NULL = amount", "NULL <> amount", "NULL != amount", "NULL = NULL",
    "amount = (NULL)",
])
def test_null_comparison_warns(comparison, dialect):
    stmt = classify(f"select event_id from events where {comparison} limit 5", dialect)
    finding, = [f for f in lint(stmt.select, dialect) if f.rule == "GV020"]
    assert finding.name == "null-comparison"
    assert finding.severity == "warn"
    assert finding.message == (
        f"{comparison.replace('!=', '<>')} is never true: a comparison with NULL gives NULL."
    )
    assert "IS NULL" in finding.fix and "IS NOT NULL" in finding.fix
    assert "IS NOT DISTINCT FROM" in finding.fix
    assert finding.node is not None


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "bigquery", "snowflake"])
@pytest.mark.parametrize("comparison", [
    "u.deleted_at = NULL", "NULL = u.deleted_at", "u.deleted_at <> NULL",
])
def test_null_comparison_message_preserves_join_operands(comparison, dialect):
    stmt = classify(
        f"select e.event_id from events e join users u on e.user_id = u.id and {comparison} limit 5",
        dialect,
    )
    finding, = [f for f in lint(stmt.select, dialect) if f.rule == "GV020"]
    assert finding.message == f"{comparison} is never true: a comparison with NULL gives NULL."


@pytest.mark.parametrize("sql", [
    "select e.event_id from events e join users u on e.user_id = u.id and e.amount = NULL limit 5",
    "select case when NULL != amount then 1 else 0 end as flag from events limit 5",
    "select event_id from events where exists (select 1 from users where id <> NULL) limit 5",
])
def test_null_comparison_in_join_case_and_subquery(sql):
    assert rules(sql)["GV020"] == "warn"


@pytest.mark.parametrize("comparison", [
    "amount IS NULL", "amount IS NOT NULL", "amount IS NOT DISTINCT FROM NULL",
    "amount IS DISTINCT FROM NULL", "amount IN (1, NULL)",
    "amount = 1", "amount <> 1", "amount = 'NULL'", "amount = coalesce(NULL, 1)",
])
def test_null_comparison_leaves_other_comparisons_alone(comparison):
    assert "GV020" not in rules(f"select event_id from events where {comparison} limit 5")


def test_null_comparison_is_listed_without_autofix():
    from gulliver.fixer import rewrite
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV020"]
    assert rule["name"] == "null-comparison"
    assert rule["default_severity"] == "warn"
    assert rule["autofix"] == "none"
    sql = "select event_id from events where amount = NULL limit 5"
    for mode in ("safe", "all"):
        result = rewrite(sql, mode=mode)
        assert result["changes"] == []


HAVING_BASE = "select event_type, count(*) as n from events group by event_type having "


@pytest.mark.parametrize("having", [
    "event_type = 'purchase'",
    "event_type = 'purchase' and count(*) > 10",
    "count(*) > 10 and event_type in ('a', 'b')",
    "(event_type = 'a')",
])
def test_having_on_group_column_flagged(having):
    assert rules(HAVING_BASE + having)["GV019"] == "info"


def test_having_on_group_column_by_position_and_grouped_expression():
    assert "GV019" in rules("select lower(name) as k, count(*) from t group by 1 having lower(name) = 'a'")
    assert "GV019" in rules("select event_type, count(*) from events group by 1 having event_type = 'a'")


@pytest.mark.parametrize("sql", [
    "select event_type, count(*) as n from events group by event_type having count(*) > 10",
    "select count(*) as n from events having count(*) > 10",
    "select event_type, count(*) as n from events group by event_type having n > 10",
    "select event_type, count(*) as n from events group by rollup (event_type) having event_type = 'a'",
    "select event_type, count(*) as n from events group by cube (event_type) having event_type = 'a'",
    "select event_type, count(*) as n from events group by grouping sets ((event_type)) having event_type = 'a'",
    "select event_type, count(*) from events group by event_type "
    "having event_type in (select event_type from other)",
    "select event_type, count(*) from events group by event_type having random() < 0.5",
    "select event_type, count(*) from events group by event_type having event_type = 'a' or count(*) > 3",
    "select event_type, count(*) from events group by event_type having user_id = 3",
    "select event_type, count(*) as event_type from events group by event_type having event_type > 3",
    "select event_type, count(*) from events group by event_type having 1 = 1",
])
def test_having_on_group_column_not_flagged(sql):
    assert "GV019" not in rules(sql), sql


def test_having_on_group_column_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV019"]
    assert rule["name"] == "having-on-group-column"
    assert rule["default_severity"] == "info"
    assert rule["autofix"] == "none"
    assert "WHERE" in rule["fix"]


def test_limit_without_order_flags_limit_with_offset():
    for sql in ("select user_id from events limit 10 offset 100",
                "select user_id from events where id > 5 limit 10 offset 100"):
        assert rules(sql)["GV024"] == "info", sql


@pytest.mark.parametrize("sql", [
    "select user_id from events order by user_id limit 10 offset 100",
    "select user_id from events limit 10",
    "select user_id from events limit 10 offset 0",
])
def test_limit_without_order_quiet(sql):
    assert "GV024" not in rules(sql), sql


def test_limit_without_order_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV024"]
    assert rule["name"] == "limit-without-order"
    assert rule["default_severity"] == "info"
    assert rule["autofix"] == "none"


@pytest.mark.parametrize("function", [
    "row_number()", "rank()", "dense_rank()", "lag(ts)", "lead(ts)", "first_value(ts)", "last_value(ts)",
])
def test_unordered_window_ranking_flagged(function):
    sql = f"select user_id, {function} over (partition by user_id) as v from events limit 5"
    assert rules(sql)["GV025"] == "warn"


def test_unordered_window_named_window():
    unused = "select user_id, row_number() over w as rn from events window w as (partition by user_id) limit 5"
    ordered = ("select user_id, row_number() over w as rn from events "
               "window w as (partition by user_id order by ts) limit 5")
    assert rules(unused)["GV025"] == "warn"
    assert "GV025" not in rules(ordered)


@pytest.mark.parametrize("sql", [
    "select user_id, row_number() over (partition by user_id order by ts) as rn from events limit 5",
    "select user_id, sum(amount) over (partition by user_id) as total from events limit 5",
])
def test_unordered_window_quiet(sql):
    assert "GV025" not in rules(sql), sql


def test_unordered_window_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV025"]
    assert rule["name"] == "unordered-row-number"
    assert rule["default_severity"] == "warn"
    assert rule["autofix"] == "none"


def test_very_long_in_list_flags_500_or_more():
    for n in (500, 1500):
        values = ", ".join(str(i) for i in range(n))
        finding, = [f for f in lint(classify(
            f"select count(*) from events where user_id in ({values})", "duckdb").select) if f.rule == "GV028"]
        assert finding.severity == "info"
        assert f"{n:,}" in finding.message and "1500" not in finding.message


@pytest.mark.parametrize("n", [10, 499])
def test_very_long_in_list_quiet_for_short_lists(n):
    values = ", ".join(str(i) for i in range(n))
    assert "GV028" not in rules(f"select count(*) from events where user_id in ({values})")


def test_very_long_in_list_quiet_for_subquery():
    assert "GV028" not in rules("select count(*) from events where user_id in (select id from other)")


def test_very_long_in_list_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV028"]
    assert rule["name"] == "very-long-in-list"
    assert rule["default_severity"] == "info"
    assert rule["autofix"] == "none"


@pytest.mark.parametrize("sql", [
    "select count(*) from events where 1 = 1 or user_id = 3",
    "select count(*) from events where true or user_id = 3",
    "select count(*) from events where amount = amount",
    "select count(*) from events where event_id = 5 and amount = amount",
])
def test_always_true_filter_flagged(sql):
    assert rules(sql)["GV022"] == "warn"


@pytest.mark.parametrize("sql", [
    "select count(*) from events where 1 = 1 and user_id = 3",
    "select count(*) from events a join users b on a.user_id = b.id where a.user_id = b.id",
    "select count(*) from events where 1 = 1",
    "select count(*) from events where true",
])
def test_always_true_filter_quiet(sql):
    assert "GV022" not in rules(sql), sql


def test_always_true_filter_advice_mentions_is_not_null():
    found = [f for f in lint(classify("select count(*) from events where amount = amount", "duckdb").select)
             if f.rule == "GV022"]
    assert found and "IS NOT NULL" in found[0].fix


def test_always_true_filter_is_listed_with_rule_metadata():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV022"]
    assert rule["name"] == "always-true-filter"
    assert rule["default_severity"] == "warn"
    assert rule["autofix"] == "none"


@pytest.mark.parametrize("sql", [
    "select count(*) from events where status = 'a' and status = 'b'",
    "select count(*) from events where amount > 10 and amount < 5",
    "select count(*) from events where amount >= 5 and amount < 5",
    "select count(*) from events where e.status = 'a' and e.status = 'b'",
])
def test_gv023_always_false_filter_warns(sql):
    assert rules(sql)["GV023"] == "warn"


@pytest.mark.parametrize("sql", [
    "select count(*) from events where status = 'a' and amount = 1",
    "select count(*) from events where amount > 5 and amount < 10",
    "select count(*) from events where status = 'a' or status = 'b'",
    "select count(*) from events where lower(status) = 'a' and lower(status) = 'b'",
    "select count(*) from events where amount > 10 and amount_param < 5",
])
def test_gv023_always_false_filter_stays_quiet(sql):
    assert "GV023" not in rules(sql)


def test_gv023_is_documented():
    from gulliver.lint_report import rules as rule_docs

    rule, = [r for r in rule_docs() if r["rule"] == "GV023"]
    assert rule["name"] == "always-false-filter"
    assert rule["default_severity"] == "warn"


@pytest.mark.parametrize("sql", [
    "with e as (select id from events) select count(*) from users",
    "with a as (select id from events), b as (select id from a) select count(*) from users",
    "with online as (select id from users) select count(*) from events where kind = 'paid'",
])
def test_gv030_unused_cte_is_info(sql):
    assert rules(sql)["GV030"] == "info"


@pytest.mark.parametrize("sql", [
    "with e as (select id from events) select count(*) from e",
    "with a as (select id from events), b as (select id from a) select count(*) from b",
    "with e as (select id from events) select count(*) from users where id in (select id from e)",
])
def test_gv030_used_or_writing_cte_stays_quiet(sql):
    assert "GV030" not in rules(sql)


@pytest.mark.parametrize("sql", [
    "select count(*) from users where id in (select distinct user_id from events)",
    "select count(*) from users where id not in (select distinct user_id from events)",
    "select count(*) from users where exists (select distinct 1 from events where events.user_id = users.id)",
    "select count(*) from users u where u.id in (select distinct e.user_id from events e)",
])
def test_gv034_distinct_in_semi_join_is_info(sql):
    assert rules(sql)["GV034"] == "info"


@pytest.mark.parametrize("sql", [
    "select count(*) from users where id in (select user_id from events)",
    "select count(*) from users where id in (select distinct user_id from events order by user_id limit 5)",
    "select count(distinct user_id) from events",
])
def test_gv034_distinct_in_semi_join_stays_quiet(sql):
    assert "GV034" not in rules(sql)


@pytest.mark.parametrize("sql", [
    "select count(*) from users u left join events e on e.user_id = u.id where e.kind = 'paid'",
    "select count(*) from users u left join events e on e.user_id = u.id where u.active = 1 and e.amount > 10",
    "select count(*) from users u left outer join events e on e.user_id = u.id where e.kind in ('paid', 'free')",
])
def test_gv026_filtered_left_join_warns(sql):
    assert rules(sql)["GV026"] == "warn"


@pytest.mark.parametrize("sql", [
    "select count(*) from users u left join events e on e.user_id = u.id",
    "select count(*) from users u left join events e on e.user_id = u.id where e.id is null",
    "select count(*) from users u left join events e on e.user_id = u.id where coalesce(e.kind, '') = ''",
    "select count(*) from users u join events e on e.user_id = u.id where e.kind = 'paid'",
    "select count(*) from users u left join events e on e.user_id = u.id where u.country = 'NL'",
])
def test_gv026_filtered_left_join_stays_quiet(sql):
    assert "GV026" not in rules(sql)


@pytest.mark.parametrize("sql", [
    "select count(*) from events where ts between '2026-01-01' and '2026-01-31'",
    "select count(*) from events where created_at between '2026-01-01' and '2026-01-31'",
    "select count(*) from events where event_time between '2026-01-01' and '2026-01-31'",
])
def test_gv027_timestamp_between_is_info(sql):
    assert rules(sql)["GV027"] == "info"


@pytest.mark.parametrize("sql", [
    "select count(*) from events where ts between '2026-01-01 00:00:00' and '2026-01-31 23:59:59'",
    "select count(*) from events where event_date between '2026-01-01' and '2026-01-31'",
    "select count(*) from events where sale_day between '2026-01-01' and '2026-01-31'",
    "select count(*) from events where amount between 1 and 100",
    "select count(*) from events where name between 'a' and 'z'",
    "select count(*) from events where ts between date '2026-01-01' and date '2026-01-31'",
])
def test_gv027_timestamp_between_stays_quiet(sql):
    assert "GV027" not in rules(sql)


def test_gv027_uses_column_metadata():
    info = {"events": {"columns": [{"name": "seen", "type": "timestamp without time zone"}]}}
    assert "GV027" in rules("select count(*) from events where seen between '2026-01-01' and '2026-01-31'",
                            table_info=info)
    date_info = {"events": {"columns": [{"name": "ts", "type": "date"}]}}
    assert "GV027" not in rules("select count(*) from events where ts between '2026-01-01' and '2026-01-31'",
                                table_info=date_info)


@pytest.mark.parametrize("sql", [
    "select id from events where user_id = 5 or email = 'x' limit 10",
    "select id from events where (a = 1 or b = 2) limit 10",
    "select id from events where a = 1 or b = 'x' or c = 3 limit 10",
])
def test_gv033_or_across_columns_is_info(sql):
    assert rules(sql)["GV033"] == "info"


@pytest.mark.parametrize("sql", [
    "select id from events where user_id = 5 or user_id = 6 limit 10",
    "select id from events where a = 1 and b = 2 limit 10",
    "select id from events where a > 1 or b = 2 limit 10",
    "select id from events where lower(a) = 'x' or b = 2 limit 10",
])
def test_gv033_or_across_columns_stays_quiet(sql):
    assert "GV033" not in rules(sql)


def test_gv033_fix_mentions_union_all_duplicates():
    from gulliver.lint import lint as _lint
    stmt = classify("select id from events where user_id = 5 or email = 'x' limit 10")
    finding, = [f for f in _lint(stmt.select) if f.rule == "GV033"]
    assert "UNION ALL" in finding.fix and "IS DISTINCT FROM" in finding.fix


@pytest.mark.parametrize("sql", [
    "select count(*) from `p.analytics.events_*`",
    "select count(*) from `p.analytics.events_*` where event = 'paid'",
])
def test_gv032_wildcard_table_without_suffix_warns(sql):
    assert rules(sql, "bigquery")["GV032"] == "warn"


@pytest.mark.parametrize("sql,dialect", [
    ("select count(*) from `p.analytics.events_*` where _TABLE_SUFFIX between '20260101' and '20260131'", "bigquery"),
    ("select count(*) from `p.analytics.events_*` where _TABLE_SUFFIX = '20260101'", "bigquery"),
    ("select count(*) from `p.analytics.events`", "bigquery"),
    ("select count(*) from events", "duckdb"),
])
def test_gv032_wildcard_table_stays_quiet(sql, dialect):
    assert "GV032" not in rules(sql, dialect)


def test_gv032_is_documented():
    from gulliver.lint_report import rules as _docs
    rule, = [r for r in _docs() if r["rule"] == "GV032"]
    assert rule["name"] == "wildcard-table-without-suffix"
    assert rule["default_severity"] == "warn"


@pytest.mark.parametrize("sql", [
    "with recursive r as (select 1 as n union all select n + 1 from r) select count(*) from r",
    "with recursive r as (select 1 as n union select n + 1 from r) select count(*) from r",
])
def test_gv031_endless_recursion_warns(sql):
    assert rules(sql)["GV031"] == "warn"


@pytest.mark.parametrize("sql", [
    "with recursive r as (select 1 as n union all select n + 1 from r where n < 100) select count(*) from r",
    "with recursive r as (select 1 as n union all select n + 1 from r limit 100) select count(*) from r",
    "with recursive r as (select 1 as n union all select n + 1 from r join t on t.id = r.n) select count(*) from r",
    "with r as (select 1 as n) select count(*) from r",
])
def test_gv031_endless_recursion_stays_quiet(sql):
    assert "GV031" not in rules(sql)


@pytest.mark.parametrize("sql", [
    "select count(*) from users u left join events e on e.user_id = u.id",
    "select u.id from users u left join events e on e.user_id = u.id",
    "select u.id from users u left outer join events e on e.user_id = u.id where u.active = 1",
])
def test_gv029_unused_join_is_info(sql):
    assert rules(sql)["GV029"] == "info"


@pytest.mark.parametrize("sql", [
    "select e.kind, count(*) from users u left join events e on e.user_id = u.id group by 1",
    "select u.id from users u left join events e on e.user_id = u.id where e.kind = 'paid'",
    "select id from users u left join events e on e.user_id = u.id",
    "select * from users u left join events e on e.user_id = u.id",
    "select u.id from users u inner join events e on e.user_id = u.id",
])
def test_gv029_unused_join_stays_quiet(sql):
    assert "GV029" not in rules(sql)


@pytest.mark.parametrize("sql", [
    "SELECT e.user_id FROM events e JOIN users u ON LOWER(e.user_id) = LOWER(u.id) LIMIT 10",
    "SELECT e.user_id FROM events e JOIN users u ON LOWER(e.user_id) = u.id LIMIT 10",
    "SELECT e.user_id FROM events e JOIN users u ON CAST(e.user_id AS VARCHAR) = u.id_text LIMIT 10",
    "SELECT e.user_id FROM events e JOIN users u ON DATE(e.ts) = u.d LIMIT 10",
])
def test_gv021_function_on_join_key_is_info(sql):
    assert rules(sql)["GV021"] == "info"


def test_gv021_postgres_cast_syntax():
    assert rules("SELECT e.user_id FROM events e JOIN users u ON e.user_id::text = u.id_text LIMIT 10",
                 "postgres")["GV021"] == "info"


@pytest.mark.parametrize("sql", [
    "SELECT e.user_id FROM events e JOIN users u ON e.user_id = u.id LIMIT 10",
    "SELECT e.user_id FROM events e JOIN users u USING (user_id) LIMIT 10",
    "SELECT e.user_id FROM events e JOIN users u ON LOWER(e.user_id) = 'x' LIMIT 10",
    "SELECT e.user_id FROM events e JOIN users u ON LOWER(e.user_id) = LOWER(u.id) OR e.user_id = u.id LIMIT 10",
    "SELECT user_id FROM events WHERE LOWER(event_type) = 'purchase' LIMIT 10",
])
def test_gv021_other_cases_stay_quiet(sql):
    r = rules(sql)
    assert "GV021" not in r


def test_gv021_is_documented_and_disableable():
    from gulliver.lint_report import rules as _docs
    rule, = [r for r in _docs() if r["rule"] == "GV021"]
    assert rule["name"] == "function-on-join-key"
    assert rule["default_severity"] == "info"


@pytest.mark.parametrize("sql", [
    "select id from t where a in (select distinct on (x) y from b) limit 5",
    "select id from t where a in (select distinct y from b offset 3) limit 5",
    "select id from t where a = 1 and a = 1.0 limit 5",
    "select id from t where a = '1' and a = 1 limit 5",
])
def test_new_rules_stay_quiet_when_the_query_is_right(sql):
    assert not {"GV023", "GV034"} & set(rules(sql))


@pytest.mark.parametrize("dialect, found", [("postgres", True), ("sqlite", True), ("bigquery", False),
                                            ("snowflake", False), ("clickhouse", False)])
def test_or_across_columns_only_where_an_index_exists(dialect, found):
    assert ("GV033" in rules("select id from t where a = 5 or b = 'x' limit 10", dialect)) is found
