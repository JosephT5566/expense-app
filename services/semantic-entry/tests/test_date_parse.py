from semantic_entry.date_parse import parse_expense_date


def test_month_day_this_year_past():
    result = parse_expense_date("11/24 中午便當110", "2026-11-26")
    assert result == {"status": "resolved", "kind": "absolute", "value": "2026-11-24"}


def test_month_day_chinese():
    result = parse_expense_date("10月15日 午餐100元", "2026-10-18")
    assert result["value"] == "2026-10-15"


def test_month_day_future_asks_no_year_rollback():
    assert (
        parse_expense_date("11/27 午餐", "2026-11-26")["status"]
        == "needs_clarification"
    )
    assert (
        parse_expense_date("12/20 午餐", "2026-01-05")["status"]
        == "needs_clarification"
    )


def test_invalid_and_future_absolute():
    assert (
        parse_expense_date("11/31 午餐", "2026-11-26")["status"]
        == "needs_clarification"
    )
    assert (
        parse_expense_date("2026-02-30午餐", "2026-11-26")["status"]
        == "needs_clarification"
    )
    assert (
        parse_expense_date("2026-11-27 午餐", "2026-11-26")["status"]
        == "needs_clarification"
    )


def test_day_before_yesterday_wednesday():
    result = parse_expense_date("前天禮拜三", "2026-11-27")
    assert result["status"] == "resolved"
    assert result["kind"] == "day_before_yesterday"
    assert result["value"] is None


def test_weekday_conflict_asks():
    # 2026-11-27 is Friday, 前天 is Wednesday, 禮拜五 does not match.
    assert (
        parse_expense_date("前天禮拜五", "2026-11-27")["status"]
        == "needs_clarification"
    )


def test_last_week_monday_start():
    # 2026-11-26 is Thursday; last week's Wednesday is 2026-11-18.
    result = parse_expense_date("上週三 午餐", "2026-11-26")
    assert result == {"status": "resolved", "kind": "absolute", "value": "2026-11-18"}


def test_bare_weekday_this_week_if_not_future():
    # 2026-11-26 Thursday; 禮拜三 is 2026-11-25.
    result = parse_expense_date("禮拜三 午餐", "2026-11-26")
    assert result["value"] == "2026-11-25"


def test_this_week_future_weekday_asks():
    # 2026-11-26 Thursday; 這週五 is 2026-11-27, after today.
    assert (
        parse_expense_date("這週五 午餐", "2026-11-26")["status"]
        == "needs_clarification"
    )


def test_full_date():
    result = parse_expense_date("2026年11月24日便當", "2026-11-26")
    assert result["value"] == "2026-11-24"


def test_absent():
    assert parse_expense_date("便當110", "2026-11-26")["status"] == "absent"


def test_uncertain_withdrawal_that_mentions_yesterday_still_needs_clarification():
    parsed = parse_expense_date("撤回昨天，日期不確定", "2026-03-01")
    assert parsed["status"] == "needs_clarification"
    assert parsed["value"] is None


def test_uncertain_withdrawal_month_day_needs_clarification():
    parsed = parse_expense_date("撤回11/24，日期不確定", "2026-11-26")
    assert parsed["status"] == "needs_clarification"
    assert parsed["value"] is None


def test_withdrawn_date_allows_concrete_replacement():
    for text in (
        "撤回11/24，日期不確定，改成11/25",
        "撤回11/24改成11/25，日期不確定",
        "撤回11/24，日期不確定，2026-11-25",
    ):
        assert parse_expense_date(text, "2026-11-26") == {
            "status": "resolved",
            "kind": "absolute",
            "value": "2026-11-25",
        }
