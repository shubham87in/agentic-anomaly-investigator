import pytest

from anomaly_investigator.sql_guard import SQLRejected, check

ALLOWED = frozenset({"fct_orders_daily"})


def test_select_gets_limit():
    assert check("SELECT region FROM fct_orders_daily", ALLOWED).endswith("LIMIT 1000")


def test_existing_limit_kept():
    assert check("select 1 from fct_orders_daily limit 5;", ALLOWED).count("LIMIT") == 0


def test_cte_names_are_not_tables():
    check("WITH t AS (SELECT * FROM fct_orders_daily) SELECT * FROM t", ALLOWED)


def test_keywords_inside_string_literals_are_fine():
    check("SELECT * FROM fct_orders_daily WHERE region = 'drop; delete'", ALLOWED)


@pytest.mark.parametrize(
    "sql, reason",
    [
        ("DELETE FROM fct_orders_daily", "Only SELECT"),
        ("SELECT 1; DROP TABLE fct_orders_daily", "single statement"),
        ("SELECT * FROM fct_orders_daily UNION SELECT * FROM users", "not permitted"),
        ("SELECT * FROM secret.salaries", "not permitted"),
        ("WITH x AS (DELETE FROM fct_orders_daily) SELECT 1", "Forbidden keyword"),
        ("SELECT * FROM fct_orders_daily -- harmless\n; ATTACH 'x' AS y", "single statement"),
        ("", "Empty"),
    ],
)
def test_rejections(sql, reason):
    with pytest.raises(SQLRejected, match=reason):
        check(sql, ALLOWED)
