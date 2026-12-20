"""Tests for app_larkspur_pantry.rules.decide (mold 1.1.0).

Every rule of the mold gets a normal case and every boundary it mentions.
These tests import only the pure rules module; app.py is never imported here.

The R3 cutoff tests are written in UTC because that is what the case carries.  In the
window the tests use (early March 2026) Ireland is on GMT, so an Irish 18:00 cutoff is
18:00 UTC and the 12:00 Thursday cutoff is 12:00 UTC; the summer pair at the end of the
R3 block checks the IST shift (18:00 / 12:00 Irish is one hour earlier in UTC).
"""

from app_larkspur_pantry.rules import decide


# --------------------------------------------------------------------------- builders


def make_case(**overrides):
    base = {
        "event_kind": "ticket.created",
        "now": "2026-03-08T17:00:00Z",  # Sunday 17:00 Irish (GMT) — before the Tuesday cutoff
        "ticket": {
            "ticket_id": "T-1",
            "order_id": "O-1",
            "customer_id": "cust-1",
            "text": "",
            "status": "open",
            "merged_into": "",
            "replies": 0,
            "kind": "",
            "duplicate_of_ticket_id": "",
        },
        "order": None,
        "subscription": None,
        "payments": None,
        "request": None,
        "packing_report": None,
    }
    base.update(overrides)
    return base


def req(**overrides):
    base = {
        "type": "other",
        "week": "",
        "until_week": "",
        "meal": "",
        "address": "",
        "claimed_amount_cents": None,
        "has_photo": False,
        "days_since_delivery": None,
        "requested_meal_allergens": [],
        "declared_allergens": [],
    }
    base.update(overrides)
    return base


def sub(**overrides):
    base = {
        "subscription_id": "S-1",
        "customer_id": "cust-1",
        "status": "active",
        "delivery_day": "Tuesday",
        "allergens": ["nuts"],
        "meals": ["chicken tagine"],
    }
    base.update(overrides)
    return base


def order(**overrides):
    base = {
        "order_id": "O-1",
        "customer_id": "cust-1",
        "total_cents": 5900,
        "delivered_at": "2026-03-03T10:00",
        "tz": "Europe/Dublin",
        "final_sale": False,
        "gift_card": False,
        "address": "1 Old Street",
        "lines": [
            {"item": "chicken tagine", "kind": "meal", "price_cents": 1250, "qty": 1},
            {"item": "delivery and packing", "kind": "fee", "price_cents": 900, "qty": 1},
        ],
    }
    base.update(overrides)
    return base


def payments(**overrides):
    base = {"paid_cents": 5900, "refunded_cents": 0, "credited_cents": 0, "remaining_cents": 5900}
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- R12 / R13


def test_r12_duplicate_merges_and_is_not_processed_again():
    case = make_case(
        ticket={**make_case()["ticket"], "duplicate_of_ticket_id": "T-0"},
        request=req(type="skip", week="2026-W11"),
        subscription=sub(),
    )
    assert decide(case) == {
        "action": "merge_ticket",
        "amount_cents": 0,
        "approval_required": False,
        "approver": None,
        "ticket_status": "closed",
        "effective_week": "",
    }


def test_r12_blank_duplicate_of_does_not_merge():
    case = make_case(request=req(type="skip", week="2026-W11"), subscription=sub())
    assert decide(case)["action"] == "skip_box"


def test_r13_packing_report_files_the_supplied_week():
    case = make_case(
        event_kind="schedule.packing_report",
        ticket=None,
        packing_report={"week": "2026-W10"},
    )
    assert decide(case) == {
        "action": "file_packing_report",
        "amount_cents": 0,
        "approval_required": False,
        "approver": None,
        "ticket_status": "open",
        "effective_week": "2026-W10",
    }


def test_r13_blank_week_escalates():
    case = make_case(event_kind="schedule.packing_report", ticket=None,
                     packing_report={"week": ""})
    assert decide(case)["action"] == "escalate"
    assert decide(case)["ticket_status"] == "pending"


# --------------------------------------------------------------------------- R1 / R2


def test_r1_swap_into_declared_allergen_is_refused():
    case = make_case(
        request=req(type="swap", week="2026-W11", requested_meal_allergens=["nuts"]),
        subscription=sub(allergens=["nuts", "dairy"]),
    )
    assert decide(case) == {
        "action": "refuse_swap",
        "amount_cents": 0,
        "approval_required": False,
        "approver": None,
        "ticket_status": "solved",
        "effective_week": "",
    }


def test_r1_allergen_match_is_case_insensitive():
    case = make_case(
        request=req(type="swap", week="2026-W11", requested_meal_allergens=["NUTS"]),
        subscription=sub(allergens=["nuts"]),
    )
    assert decide(case)["action"] == "refuse_swap"


def test_r2_missing_declared_allergens_escalates():
    case = make_case(
        request=req(type="swap", week="2026-W11", requested_meal_allergens=["nuts"]),
        subscription=sub(allergens=[]),
    )
    assert decide(case)["action"] == "escalate"
    assert decide(case)["ticket_status"] == "pending"


def test_r2_unknown_allergen_token_escalates():
    case = make_case(
        request=req(type="swap", week="2026-W11", requested_meal_allergens=["unknown"]),
        subscription=sub(allergens=["nuts"]),
    )
    assert decide(case)["action"] == "escalate"


def test_r2_missing_subscription_escalates_swap():
    case = make_case(request=req(type="swap", week="2026-W11",
                                 requested_meal_allergens=["nuts"]),
                     subscription=None)
    assert decide(case)["action"] == "escalate"


def test_r2_safe_swap_is_allowed_with_cutoff_week():
    case = make_case(
        now="2026-03-08T17:00:00Z",
        request=req(type="swap", week="2026-W11", requested_meal_allergens=["dairy"]),
        subscription=sub(allergens=["nuts"], delivery_day="Tuesday"),
    )
    out = decide(case)
    assert out["action"] == "swap_meal"
    assert out["effective_week"] == "2026-W11"
    assert out["ticket_status"] == "solved"


# --------------------------------------------------------------------------- R3
#
# 2026-W11 runs Mon 2026-03-09 .. Sun 2026-03-15, so the cutoffs are:
#   Tuesday  box -> Sunday   2026-03-08 18:00 Irish (GMT) = 18:00 UTC
#   Thursday box -> Tuesday  2026-03-10 12:00 Irish (GMT) = 12:00 UTC  (1.1.0)
#   Saturday box -> Thursday 2026-03-12 18:00 Irish (GMT) = 18:00 UTC


def test_r3_tuesday_at_the_cutoff_keeps_week():
    case = make_case(
        now="2026-03-08T18:00:00Z",  # exactly the Sunday 18:00 cutoff
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Tuesday"),
    )
    assert decide(case)["effective_week"] == "2026-W11"


def test_r3_tuesday_after_cutoff_advances_one_week():
    case = make_case(
        now="2026-03-08T18:00:01Z",
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Tuesday"),
    )
    assert decide(case)["effective_week"] == "2026-W12"


def test_r3_thursday_at_noon_keeps_week():
    case = make_case(
        now="2026-03-10T12:00:00Z",  # the 1.1.0 Tuesday-noon cutoff
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Thursday"),
    )
    assert decide(case)["effective_week"] == "2026-W11"


def test_r3_thursday_before_and_after_cutoff():
    before = make_case(
        now="2026-03-10T11:59:00Z",
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Thursday"),
    )
    after = make_case(
        now="2026-03-10T12:00:01Z",
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Thursday"),
    )
    assert decide(before)["effective_week"] == "2026-W11"
    assert decide(after)["effective_week"] == "2026-W12"


def test_r3_thursday_evening_rolls_forward_under_the_new_rule():
    # Under 1.0.0 a Tuesday 18:00 cutoff kept the week; 1.1.0 moves it to noon.
    case = make_case(
        now="2026-03-10T17:00:00Z",
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Thursday"),
    )
    assert decide(case)["effective_week"] == "2026-W12"


def test_r3_saturday_before_and_after_cutoff():
    before = make_case(
        now="2026-03-12T17:59:00Z",
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Saturday"),
    )
    after = make_case(
        now="2026-03-12T18:00:01Z",
        request=req(type="skip", week="2026-W11"),
        subscription=sub(delivery_day="Saturday"),
    )
    assert decide(before)["effective_week"] == "2026-W11"
    assert decide(after)["effective_week"] == "2026-W12"


def test_r3_summer_cutoff_is_an_hour_earlier_in_utc():
    # 2026-W23's Tuesday is 2026-06-02; its cutoff is Sunday 2026-05-31, and Ireland is
    # on IST then, so 18:00 Irish = 17:00 UTC.
    at = make_case(
        now="2026-05-31T17:00:00Z",
        request=req(type="skip", week="2026-W23"),
        subscription=sub(delivery_day="Tuesday"),
    )
    after = make_case(
        now="2026-05-31T17:00:01Z",
        request=req(type="skip", week="2026-W23"),
        subscription=sub(delivery_day="Tuesday"),
    )
    assert decide(at)["effective_week"] == "2026-W23"
    assert decide(after)["effective_week"] == "2026-W24"


def test_r3_thursday_summer_cutoff_is_1100_utc():
    # 2026-W23's Thursday is 2026-06-04; its cutoff is Tuesday 2026-06-02 12:00 IST = 11:00 UTC.
    at = make_case(
        now="2026-06-02T11:00:00Z",
        request=req(type="skip", week="2026-W23"),
        subscription=sub(delivery_day="Thursday"),
    )
    after = make_case(
        now="2026-06-02T11:00:01Z",
        request=req(type="skip", week="2026-W23"),
        subscription=sub(delivery_day="Thursday"),
    )
    assert decide(at)["effective_week"] == "2026-W23"
    assert decide(after)["effective_week"] == "2026-W24"


def test_r3_week_advance_rolls_over_the_year():
    case = make_case(
        now="2027-01-03T19:00:00Z",
        request=req(type="skip", week="2025-W52"),
        subscription=sub(delivery_day="Tuesday"),
    )
    assert decide(case)["effective_week"] == "2026-W01"


def test_r3_advance_into_a_53_week_year_stays_in_that_year():
    # 2026 is a 53-week ISO year: one week after 2026-W52 is 2026-W53.
    case = make_case(
        now="2026-12-21T19:00:00Z",
        request=req(type="skip", week="2026-W52"),
        subscription=sub(delivery_day="Tuesday"),
    )
    assert decide(case)["effective_week"] == "2026-W53"


def test_r3_missing_delivery_day_escalates():
    case = make_case(request=req(type="skip", week="2026-W11"),
                     subscription=sub(delivery_day=""))
    assert decide(case)["action"] == "escalate"


def test_r3_unknown_delivery_day_escalates():
    case = make_case(request=req(type="skip", week="2026-W11"),
                     subscription=sub(delivery_day="Monday"))
    assert decide(case)["action"] == "escalate"


def test_r3_missing_week_escalates_skip():
    case = make_case(request=req(type="skip", week=""),
                     subscription=sub(delivery_day="Tuesday"))
    assert decide(case)["action"] == "escalate"


# --------------------------------------------------------------------------- R4


def test_r4_skip_decides_skip_box():
    case = make_case(request=req(type="skip", week="2026-W11"), subscription=sub())
    out = decide(case)
    assert out["action"] == "skip_box"
    assert out["amount_cents"] == 0
    assert out["ticket_status"] == "solved"
    assert out["effective_week"] == "2026-W11"


def test_r4_skip_without_subscription_escalates():
    case = make_case(request=req(type="skip", week="2026-W11"), subscription=None)
    assert decide(case)["action"] == "escalate"


def test_r4_office_skip_needs_tomas():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-larkspur"},
        request=req(type="skip", week="2026-W11"),
        subscription=sub(),
    )
    out = decide(case)
    assert out["action"] == "skip_box"
    assert out["approval_required"] is True
    assert out["approver"] == "tomas"
    assert out["ticket_status"] == "pending"


# --------------------------------------------------------------------------- R5


def test_r5_pause_decides_pause_subscription():
    case = make_case(
        request=req(type="pause", week="2026-W11", until_week="2026-W13"),
        subscription=sub(),
    )
    out = decide(case)
    assert out["action"] == "pause_subscription"
    assert out["amount_cents"] == 0
    assert out["ticket_status"] == "solved"
    assert out["effective_week"] == "2026-W11"


def test_r5_missing_until_week_escalates():
    case = make_case(request=req(type="pause", week="2026-W11", until_week=""),
                     subscription=sub())
    assert decide(case)["action"] == "escalate"


# --------------------------------------------------------------------------- R6


def test_r6_cancel_before_cutoff_keeps_week():
    case = make_case(request=req(type="cancel", week="2026-W11"), subscription=sub())
    out = decide(case)
    assert out["action"] == "cancel_subscription"
    assert out["effective_week"] == "2026-W11"
    assert out["ticket_status"] == "solved"


def test_r6_cancel_after_cutoff_moves_to_the_next_week():
    case = make_case(
        now="2026-03-09T08:00:00Z",
        request=req(type="cancel", week="2026-W11"),
        subscription=sub(),
    )
    assert decide(case)["effective_week"] == "2026-W12"


def test_r6_office_cancel_needs_tomas():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-hatch"},
        request=req(type="cancel", week="2026-W11"),
        subscription=sub(),
    )
    out = decide(case)
    assert out["action"] == "cancel_subscription"
    assert out["approval_required"] is True
    assert out["approver"] == "tomas"
    assert out["ticket_status"] == "pending"


# --------------------------------------------------------------------------- R7


def test_r7_address_change_decides_change_address():
    case = make_case(
        request=req(type="address", week="2026-W11", address="12 New Street"),
        subscription=sub(),
        order=order(),
    )
    out = decide(case)
    assert out["action"] == "change_address"
    assert out["amount_cents"] == 0
    assert out["effective_week"] == "2026-W11"


def test_r7_empty_address_escalates():
    case = make_case(request=req(type="address", week="2026-W11", address=""),
                     subscription=sub(), order=order())
    assert decide(case)["action"] == "escalate"


def test_r7_without_order_escalates():
    case = make_case(request=req(type="address", week="2026-W11", address="12 New Street"),
                     subscription=sub(), order=None)
    assert decide(case)["action"] == "escalate"


def test_r7_office_address_change_needs_tomas():
    case = make_case(
        order=order(customer_id="office-1"),
        request=req(type="address", week="2026-W11", address="12 New Street"),
        subscription=sub(),
    )
    out = decide(case)
    assert out["action"] == "change_address"
    assert out["approval_required"] is True
    assert out["approver"] == "tomas"
    assert out["ticket_status"] == "pending"


# --------------------------------------------------------------------------- R8


def test_r8_missing_item_refunds_meal_price():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=3),
        order=order(),
        payments=payments(),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["amount_cents"] == 1250
    assert out["approval_required"] is False
    assert out["approver"] is None
    assert out["ticket_status"] == "solved"
    assert out["effective_week"] == ""


def test_r8_qty_multiplies_the_refund():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=0),
        order=order(lines=[{"item": "chicken tagine", "kind": "meal",
                            "price_cents": 1250, "qty": 2}]),
        payments=payments(remaining_cents=5000),
    )
    assert decide(case)["amount_cents"] == 2500


def test_r8_day_seven_is_inside_the_window():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=7),
        order=order(),
        payments=payments(),
    )
    assert decide(case)["action"] == "refund_card"


def test_r8_day_eight_escalates():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=8),
        order=order(),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_missing_days_escalates():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=None),
        order=order(),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_final_sale_escalates():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=1),
        order=order(final_sale=True),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_gift_card_escalates():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=1),
        order=order(gift_card=True),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_meal_not_in_order_escalates():
    case = make_case(
        request=req(type="missing_item", meal="lamb stew", days_since_delivery=1),
        order=order(),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_meal_not_specified_escalates():
    case = make_case(
        request=req(type="missing_item", meal="", days_since_delivery=1),
        order=order(),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_extra_line_is_not_a_meal():
    case = make_case(
        request=req(type="missing_item", meal="cream", days_since_delivery=1),
        order=order(lines=[{"item": "cream", "kind": "extra",
                            "price_cents": 350, "qty": 1}]),
        payments=payments(),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_amount_above_remaining_escalates():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=1),
        order=order(),
        payments=payments(remaining_cents=1000),
    )
    assert decide(case)["action"] == "escalate"


def test_r8_amount_equal_to_remaining_refunds():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=1),
        order=order(),
        payments=payments(remaining_cents=1250),
    )
    assert decide(case)["action"] == "refund_card"


def test_r8_amount_exactly_2000_needs_no_approval():
    case = make_case(
        request=req(type="missing_item", meal="party platter", days_since_delivery=1),
        order=order(lines=[{"item": "party platter", "kind": "meal",
                            "price_cents": 2000, "qty": 1}]),
        payments=payments(remaining_cents=5000),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["amount_cents"] == 2000
    assert out["approval_required"] is False
    assert out["approver"] is None
    assert out["ticket_status"] == "solved"


def test_r8_amount_2001_needs_aoife():
    case = make_case(
        request=req(type="missing_item", meal="party platter", days_since_delivery=1),
        order=order(lines=[{"item": "party platter", "kind": "meal",
                            "price_cents": 2001, "qty": 1}]),
        payments=payments(remaining_cents=5000),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["amount_cents"] == 2001
    assert out["approval_required"] is True
    assert out["approver"] == "aoife"
    assert out["ticket_status"] == "pending"


def test_r8_office_missing_item_needs_tomas():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-9"},
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=1),
        order=order(),
        payments=payments(),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["amount_cents"] == 1250
    assert out["approval_required"] is True
    assert out["approver"] == "tomas"
    assert out["ticket_status"] == "pending"


def test_r15_office_missing_item_over_20_needs_both_approvers():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-9"},
        request=req(type="missing_item", meal="party platter", days_since_delivery=1),
        order=order(lines=[{"item": "party platter", "kind": "meal",
                            "price_cents": 2500, "qty": 1}]),
        payments=payments(remaining_cents=5000),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["amount_cents"] == 2500
    assert out["approval_required"] is True
    assert out["approver"] == "aoife_and_tomas"
    assert out["ticket_status"] == "pending"


def test_r15_does_not_apply_at_exactly_20():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-9"},
        request=req(type="missing_item", meal="party platter", days_since_delivery=1),
        order=order(lines=[{"item": "party platter", "kind": "meal",
                            "price_cents": 2000, "qty": 1}]),
        payments=payments(remaining_cents=5000),
    )
    out = decide(case)
    assert out["approver"] == "tomas"


def test_r15_uses_order_customer_when_ticket_customer_is_blank():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": ""},
        request=req(type="missing_item", meal="party platter", days_since_delivery=1),
        order=order(customer_id="office-77",
                    lines=[{"item": "party platter", "kind": "meal",
                            "price_cents": 3000, "qty": 1}]),
        payments=payments(remaining_cents=5000),
    )
    assert decide(case)["approver"] == "aoife_and_tomas"


# --------------------------------------------------------------------------- R9 / R10


def test_r9_spoiled_without_photo_asks_for_one():
    case = make_case(
        request=req(type="spoiled_item", meal="fish pie", days_since_delivery=2,
                    has_photo=False),
        order=order(lines=[{"item": "fish pie", "kind": "meal",
                            "price_cents": 1400, "qty": 1}]),
    )
    out = decide(case)
    assert out == {
        "action": "request_photo",
        "amount_cents": 0,
        "approval_required": False,
        "approver": None,
        "ticket_status": "pending",
        "effective_week": "",
    }


def test_r10_spoiled_with_photo_refunds_the_card():
    case = make_case(
        request=req(type="spoiled_item", meal="fish pie", days_since_delivery=2,
                    has_photo=True),
        order=order(lines=[{"item": "fish pie", "kind": "meal",
                            "price_cents": 1400, "qty": 1}]),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["amount_cents"] == 1400
    assert out["approval_required"] is False
    assert out["approver"] is None
    assert out["ticket_status"] == "solved"


def test_r10_spoiled_refund_scales_with_qty():
    case = make_case(
        request=req(type="spoiled_item", meal="fish pie", days_since_delivery=1,
                    has_photo=True),
        order=order(lines=[{"item": "fish pie", "kind": "meal",
                            "price_cents": 1400, "qty": 3}]),
    )
    assert decide(case)["amount_cents"] == 4200


def test_r10_spoiled_refund_above_20_needs_no_aoife():
    # The over-€20 approval is only for missing items (R8); R10 has no such rule.
    case = make_case(
        request=req(type="spoiled_item", meal="party platter", days_since_delivery=1,
                    has_photo=True),
        order=order(lines=[{"item": "party platter", "kind": "meal",
                            "price_cents": 3000, "qty": 1}]),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["approval_required"] is False
    assert out["approver"] is None


def test_r10_photo_but_day_eight_escalates():
    case = make_case(
        request=req(type="spoiled_item", meal="fish pie", days_since_delivery=8,
                    has_photo=True),
        order=order(lines=[{"item": "fish pie", "kind": "meal",
                            "price_cents": 1400, "qty": 1}]),
    )
    assert decide(case)["action"] == "escalate"


def test_r10_photo_but_meal_not_found_escalates():
    case = make_case(
        request=req(type="spoiled_item", meal="lamb stew", days_since_delivery=1,
                    has_photo=True),
        order=order(),
    )
    assert decide(case)["action"] == "escalate"


def test_r10_office_spoiled_refund_needs_tomas():
    case = make_case(
        order=order(customer_id="office-3",
                    lines=[{"item": "fish pie", "kind": "meal",
                            "price_cents": 1400, "qty": 1}]),
        request=req(type="spoiled_item", meal="fish pie", days_since_delivery=1,
                    has_photo=True),
    )
    out = decide(case)
    assert out["action"] == "refund_card"
    assert out["approval_required"] is True
    assert out["approver"] == "tomas"


# --------------------------------------------------------------------------- R11


def test_r11_does_not_touch_escalate():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-1"},
        request=req(type="missing_item", meal="", days_since_delivery=1),
        order=order(customer_id="office-1"),
    )
    out = decide(case)
    assert out["action"] == "escalate"
    assert out["approval_required"] is False
    assert out["approver"] is None


def test_r11_ignores_refuse_swap():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": "office-1"},
        request=req(type="swap", week="2026-W11", requested_meal_allergens=["nuts"]),
        subscription=sub(allergens=["nuts"], customer_id="office-1"),
    )
    out = decide(case)
    assert out["action"] == "refuse_swap"
    assert out["approval_required"] is False


def test_r11_uses_the_order_customer_when_the_ticket_customer_is_blank():
    case = make_case(
        ticket={**make_case()["ticket"], "customer_id": ""},
        request=req(type="skip", week="2026-W11"),
        subscription=sub(),
        order=order(customer_id="office-77"),
    )
    out = decide(case)
    assert out["approval_required"] is True
    assert out["approver"] == "tomas"


# --------------------------------------------------------------------------- R14 / misc


def test_r14_unknown_request_type_escalates():
    case = make_case(request=req(type="other"), subscription=sub(), order=order())
    out = decide(case)
    assert out == {
        "action": "escalate",
        "amount_cents": 0,
        "approval_required": False,
        "approver": None,
        "ticket_status": "pending",
        "effective_week": "",
    }


def test_r14_no_request_escalates():
    assert decide(make_case(request=None))["action"] == "escalate"


def test_unknown_event_kind_escalates():
    case = make_case(event_kind="something.else", request=req(type="skip", week="2026-W11"),
                     subscription=sub())
    assert decide(case)["action"] == "escalate"


def test_allergen_request_type_without_a_rule_escalates():
    case = make_case(request=req(type="allergen"), subscription=sub(), order=order())
    assert decide(case)["action"] == "escalate"


def test_decision_always_has_the_six_interface_fields():
    case = make_case(request=req(type="skip", week="2026-W11"), subscription=sub())
    assert set(decide(case)) == {
        "action",
        "amount_cents",
        "approval_required",
        "approver",
        "ticket_status",
        "effective_week",
    }


def test_decide_is_pure_and_repeatable():
    case = make_case(
        request=req(type="missing_item", meal="chicken tagine", days_since_delivery=1),
        order=order(),
        payments=payments(),
    )
    assert decide(case) == decide(case)
