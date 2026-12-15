"""Tests for VISION_ALIGN: Safe-to-Spend modes, subscriptions in STS/upcoming,
card payoff guidance metadata, and month/today summary payloads.

Frozen clock: 2026-10-01 (October has 31 days).
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import clock
from app.engine import this_month_plan
from app.main import create_app
from app.sts import safe_to_spend

AUTH = ("user", "test")
TODAY = date(2026, 10, 1)
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
MONTH = "2026-10"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: TODAY)
    monkeypatch.setattr(clock, "now", lambda: NOW)
    app = create_app(str(tmp_path / "budget.db"), "user", "test")
    with TestClient(app) as c:
        yield c


def _payday(payday_date="2026-10-11"):
    return {
        "payday": {
            "date": payday_date,
            "schedule_id": 1,
            "name": "Paycheck",
            "expected_cents": 200000,
            "status": "upcoming",
        },
        "missed": [],
        "last_payday": "2026-09-27",
    }


# --- Pure STS tests -------------------------------------------------------------

def test_sts_reserve_modes_and_deducted_identity():
    # Window: Oct 1 -> Oct 11 (10 days in a 31-day month).
    # spending_monthly_cents = 93000 ($930/mo) -> round_half_up(93000 * 10 / 31) = 30000 ($300).
    # cash_total = 400000, pending = 10000, bill due = 150000, card min = 20000,
    # card extra = 50000, goals = 30000, cash_floor = 50000.
    # base_safe = 400000 - 10000 - (150000 + 20000) - 30000 - 50000 = 140000.
    # after_spending = 140000 - 30000 = 110000.
    # after_plan = 140000 - 30000 - 50000 = 60000.
    kwargs = dict(
        today=TODAY,
        now=NOW,
        payday_info=_payday("2026-10-11"),
        has_schedules=True,
        cash_total_cents=400000,
        pending_out_cents=10000,
        cash_as_of=NOW,
        cash_floor_cents=50000,
        goals_set_aside_cents=30000,
        bills=[{"id": 1, "name": "Rent", "amount_cents": 150000, "due_day": 5, "paid_from": "cash"}],
        bill_payments=set(),
        card_rows={
            MONTH: [{
                "card_id": 1,
                "name": "Visa",
                "recommended_cents": 70000,
                "remaining_cents": 70000,
                "min_remaining_cents": 20000,
                "due_day": 8,
                "sync": "manual",
            }]
        },
        spending_monthly_cents=93000,
        extra_warnings=[],
    )

    r_min = safe_to_spend(**kwargs, sts_reserve_mode="minimums")
    assert r_min["sts_reserve_mode"] == "minimums"
    assert r_min["planned_spending_cents"] == 30000
    assert r_min["planned_extra_cents"] == 50000
    assert r_min["safe_to_spend_cents"] == 140000
    assert r_min["after_spending_cents"] == 110000
    assert r_min["after_plan_cents"] == 60000
    assert r_min["cash_total_cents"] - r_min["total_deducted_cents"] == r_min["safe_to_spend_cents"]

    r_sp = safe_to_spend(**kwargs, sts_reserve_mode="with_spending")
    assert r_sp["safe_to_spend_cents"] == 110000
    assert r_sp["after_spending_cents"] == 110000
    assert r_sp["after_plan_cents"] == 60000
    assert r_sp["cash_total_cents"] - r_sp["total_deducted_cents"] == r_sp["safe_to_spend_cents"]

    r_pl = safe_to_spend(**kwargs, sts_reserve_mode="with_plan")
    assert r_pl["safe_to_spend_cents"] == 60000
    assert r_pl["cash_total_cents"] - r_pl["total_deducted_cents"] == r_pl["safe_to_spend_cents"]


def test_sts_reserves_cash_subscriptions_and_skips_card_subscriptions():
    subs = [
        {"id": 10, "name": "Weekly Box", "amount_cents": 2500, "cycle": "weekly", "next_date": "2026-10-03", "paid_from": "cash"},
        {"id": 11, "name": "Cloud", "amount_cents": 1500, "cycle": "monthly", "next_date": "2026-10-05", "paid_from": "card"},
        {"id": 12, "name": "After Payday", "amount_cents": 9900, "cycle": "monthly", "next_date": "2026-10-15", "paid_from": "cash"},
    ]
    r = safe_to_spend(
        today=TODAY,
        now=NOW,
        payday_info=_payday("2026-10-11"),
        has_schedules=True,
        cash_total_cents=100000,
        pending_out_cents=0,
        cash_as_of=NOW,
        cash_floor_cents=0,
        goals_set_aside_cents=0,
        bills=[],
        bill_payments=set(),
        card_rows={MONTH: []},
        spending_monthly_cents=0,
        extra_warnings=[],
        subscriptions=subs,
    )
    # Weekly Box hits Oct 3 and Oct 10 before Oct 11 -> 2 * 2500 = 5000.
    assert r["subscriptions_due_cents"] == 5000
    assert r["safe_to_spend_cents"] == 95000
    sub_obs = [o for o in r["obligations"] if o["kind"] == "subscription"]
    assert [(o["name"], o["date"], o["reserved"], o["status"]) for o in sub_obs] == [
        ("Weekly Box", "2026-10-03", True, "due"),
        ("Cloud", "2026-10-05", False, "on_card"),
        ("Weekly Box", "2026-10-10", True, "due"),
    ]


# --- Pure Engine guidance tests -------------------------------------------------

def test_this_month_plan_emits_guidance_metadata():
    cards = [
        {"id": 1, "name": "Low APR", "balance_cents": 100000, "apr": 10.0, "min_payment_cents": 5000, "priority": 2},
        {"id": 2, "name": "High APR", "balance_cents": 40000, "apr": 29.0, "min_payment_cents": 2000, "priority": 1},
        {"id": 3, "name": "Mid APR", "balance_cents": 80000, "apr": 20.0, "min_payment_cents": 3000, "priority": 0},
    ]
    # Budget 60000 covers minimums (10000) + 50000 extra -> High APR (40000 bal + ~967 int = 40967)
    # gets paid off, remaining extra spills over to Mid APR!
    plan = this_month_plan(cards, 60000, "avalanche", MONTH)
    by_id = {r["card_id"]: r for r in plan}

    assert by_id[2]["priority_rank"] == 1
    assert by_id[2]["action"] == "pay_extra"
    assert by_id[2]["balance_cents"] == 40000
    assert by_id[2]["apr"] == 29.0
    assert "29.00%" in by_id[2]["reason"]

    assert by_id[3]["priority_rank"] == 2
    assert by_id[3]["action"] == "pay_extra"

    assert by_id[1]["priority_rank"] == 3
    assert by_id[1]["action"] == "minimum_only"
    assert by_id[1]["extra_cents"] == 0
    assert "High APR" in by_id[1]["reason"]

    # Snowball puts High APR (smallest balance 40000) #1 and Mid APR #2.
    sb = {r["card_id"]: r for r in this_month_plan(cards, 15000, "snowball", MONTH)}
    assert sb[2]["action"] == "pay_extra"
    assert "Smallest" in sb[2]["reason"]
    assert sb[3]["action"] == "minimum_only"

    # Custom puts Mid APR (priority 0) #1.
    cu = {r["card_id"]: r for r in this_month_plan(cards, 15000, "custom", MONTH)}
    assert cu[3]["priority_rank"] == 1
    assert cu[3]["action"] == "pay_extra"
    assert "Custom priority #1" in cu[3]["reason"]

    # When rank-1 card's minimum already covers balance + interest (extra == 0 on rank 1),
    # extra goes to rank 2, and rank 3's reason must name rank 2, not rank 1.
    min_eq_cards = [
        {"id": 1, "name": "Tiny MinEq", "balance_cents": 5000, "apr": 0.0, "min_payment_cents": 5000, "priority": 0},
        {"id": 2, "name": "Real Target", "balance_cents": 50000, "apr": 24.0, "min_payment_cents": 2000, "priority": 1},
        {"id": 3, "name": "Low Card", "balance_cents": 80000, "apr": 10.0, "min_payment_cents": 3000, "priority": 2},
    ]
    p2 = {r["card_id"]: r for r in this_month_plan(min_eq_cards, 20000, "custom", MONTH)}
    assert p2[1]["extra_cents"] == 0
    assert p2[2]["action"] == "pay_extra"
    assert "Real Target" in p2[3]["reason"]


# --- API integration tests ------------------------------------------------------

def test_api_month_sts_upcoming_and_mobile_home_alignment(env):
    c = env
    c.post("/api/income", json={"name": "Salary", "amount_cents": 120000}, auth=AUTH)
    c.post("/api/cash-accounts", json={"name": "Checking", "kind": "checking", "balance_cents": 300000}, auth=AUTH)
    c.post("/api/pay-schedules", json={
        "name": "Biweekly", "frequency": "biweekly", "anchor_date": "2026-10-15",
        "amount_cents": 200000,
    }, auth=AUTH)

    card_hi = c.post("/api/cards", json={
        "name": "Store Card", "balance_cents": 100000, "apr": 28.0,
        "min_payment_cents": 4000, "credit_limit_cents": 200000, "due_day": 10,
    }, auth=AUTH).json()
    card_lo = c.post("/api/cards", json={
        "name": "Travel Card", "balance_cents": 300000, "apr": 15.0,
        "min_payment_cents": 10000, "credit_limit_cents": 600000, "due_day": 12,
    }, auth=AUTH).json()

    # Overpay the minimum-only card (Travel Card rec=10000, pay 25000 -> 15000 off-plan)
    c.post("/api/payments", json={
        "card_id": card_lo["id"], "amount_cents": 25000, "paid_on": "2026-10-01", "month": MONTH,
    }, auth=AUTH)

    # Bill converted to subscription preserves paid_from='card' vs cash subscription
    bill = c.post("/api/expenses", json={
        "name": "Streaming", "amount_cents": 1500, "kind": "bill", "due_day": 6, "paid_from": "card",
    }, auth=AUTH).json()
    conv = c.post(f"/api/subscriptions/from-expense/{bill['id']}", auth=AUTH).json()
    assert conv["paid_from"] == "card"

    c.post("/api/subscriptions", json={
        "name": "Gym", "amount_cents": 4500, "cycle": "monthly", "next_date": "2026-10-08", "paid_from": "cash",
    }, auth=AUTH)

    c.post("/api/expenses", json={
        "name": "Groceries", "amount_cents": 62000, "kind": "spending",
    }, auth=AUTH)

    # Month bundle: cards_summary + enriched plan rows
    m = c.get(f"/api/month/{MONTH}", auth=AUTH).json()
    cs = m["cards_summary"]
    assert cs["open_count"] == 2
    assert cs["total_balance_cents"] == 375000  # 100000 + (300000 - 25000)
    assert cs["total_minimums_cents"] == 14000
    assert cs["total_credit_limit_cents"] == 800000
    assert cs["utilization_pct"] == 46.9
    assert cs["target_card_id"] == card_hi["id"]
    assert cs["overpaid_off_plan_cents"] == 15000

    plan_by_id = {r["card_id"]: r for r in m["plan"]}
    assert plan_by_id[card_hi["id"]]["action"] == "pay_extra"
    assert plan_by_id[card_hi["id"]]["priority_rank"] == 1
    assert plan_by_id[card_lo["id"]]["action"] == "minimum_only"

    # Upcoming: both subscriptions appear (Gym due, Streaming on_card)
    up = c.get("/api/upcoming?days=30", auth=AUTH).json()
    up_subs = {r["name"]: r for r in up if r["kind"] == "subscription"}
    assert up_subs["Gym"]["status"] == "due"
    assert up_subs["Streaming"]["status"] == "on_card"

    # Settings: sts_reserve_mode switches safe_to_spend_cents
    s_default = c.get("/api/safe-to-spend", auth=AUTH).json()
    assert s_default["subscriptions_due_cents"] == 4500
    assert s_default["payoff_summary"]["target_card"]["card_id"] == card_hi["id"]
    assert s_default["payoff_summary"]["total_card_balance_cents"] == 375000
    assert s_default["payoff_summary"]["total_minimums_cents"] == 14000

    r_put = c.put("/api/settings", json={"sts_reserve_mode": "with_spending"}, auth=AUTH)
    assert r_put.status_code == 200
    assert r_put.json()["sts_reserve_mode"] == "with_spending"
    s_sp = c.get("/api/safe-to-spend", auth=AUTH).json()
    assert s_sp["safe_to_spend_cents"] == s_default["after_spending_cents"]
    assert s_sp["cash_total_cents"] - s_sp["total_deducted_cents"] == s_sp["safe_to_spend_cents"]

    assert c.put("/api/settings", json={"sts_reserve_mode": "with_plan"}, auth=AUTH).status_code == 200
    s_pl = c.get("/api/safe-to-spend", auth=AUTH).json()
    assert s_pl["safe_to_spend_cents"] == s_default["after_plan_cents"]
    assert s_pl["cash_total_cents"] - s_pl["total_deducted_cents"] == s_pl["safe_to_spend_cents"]

    # Subscription paid_from updates and export/import roundtrips both new columns
    sub_id = conv["id"]
    upd = c.put(f"/api/subscriptions/{sub_id}", json={
        "name": "Streaming", "amount_cents": 1500, "cycle": "monthly",
        "next_date": "2026-10-06", "paid_from": "cash",
    }, auth=AUTH)
    assert upd.status_code == 200 and upd.json()["paid_from"] == "cash"
    exported = c.get("/api/export", auth=AUTH).json()
    assert c.post("/api/import", json=exported, auth=AUTH).status_code == 200
    assert c.get("/api/settings", auth=AUTH).json()["sts_reserve_mode"] == "with_plan"
    assert c.get("/api/subscriptions", auth=AUTH).json()["active"][0]["paid_from"] in ("cash", "card")

    assert c.put("/api/settings", json={"sts_reserve_mode": "bogus"}, auth=AUTH).status_code == 422

    # API1 parity: /api/mobile/home matches individual endpoints
    home = c.get("/api/mobile/home", auth=AUTH).json()
    assert home["cards_summary"] == c.get(f"/api/month/{MONTH}", auth=AUTH).json()["cards_summary"]
    assert home["safe_to_spend"] == c.get("/api/safe-to-spend", auth=AUTH).json()
    assert home["upcoming"] == c.get("/api/upcoming?days=30", auth=AUTH).json()
    assert home["settings"] == c.get("/api/settings", auth=AUTH).json()
