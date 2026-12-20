"""Larkspur Pantry box-desk rules (mold "larkspur-pantry" version 1.1.0).

Pure: no I/O, no clock, no randomness.  The same case always gives the same decision.
Money is a whole number of cents; weeks are ISO weeks such as "2026-W11"; dates and
timestamps arrive in the case as ISO strings and are never read from the clock.

The public entry point is :func:`decide`, which returns exactly the output fields of the
mold's ``decision_interface``:
``action``, ``amount_cents``, ``approval_required``, ``approver``, ``ticket_status``,
``effective_week``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone


#: Actions that R11 turns into an approval for office- customers.
CHANGE_ACTIONS = frozenset(
    {
        "skip_box",
        "pause_subscription",
        "cancel_subscription",
        "change_address",
        "swap_meal",
        "refund_card",
        "issue_store_credit",
    }
)

#: R3 packing cutoffs, expressed as (day offset from that ISO week's Monday, local hour).
#:   Tuesday  boxes close Sunday  18:00 (the Sunday before that week's Tuesday)
#:   Thursday boxes close Tuesday 12:00 (same week; 1.1.0 change from 18:00)
#:   Saturday boxes close Thursday 18:00 (same week)
CUTOFFS = {
    "Tuesday": (-1, 18),
    "Thursday": (1, 12),
    "Saturday": (3, 18),
}

#: Every enum value the interface allows, for the rare defensive fallbacks.
ACTIONS = (
    "skip_box",
    "pause_subscription",
    "cancel_subscription",
    "change_address",
    "swap_meal",
    "refuse_swap",
    "refund_card",
    "issue_store_credit",
    "request_photo",
    "merge_ticket",
    "file_packing_report",
    "escalate",
    "no_action",
)

#: R8/R15: the missing-item refund approval threshold, in minor units.
MISSING_ITEM_APPROVAL_CENTS = 2000


# --------------------------------------------------------------------------- helpers


def _out(action, amount_cents=0, approval_required=False, approver=None,
         ticket_status="solved", effective_week=""):
    if action not in ACTIONS:  # never let a typo leave the pure core
        action = "escalate"
        ticket_status = "pending"
    return {
        "action": action,
        "amount_cents": int(amount_cents),
        "approval_required": bool(approval_required),
        "approver": approver,
        "ticket_status": ticket_status,
        "effective_week": effective_week or "",
    }


def _escalate():
    """R14 (and R2/R3/R5/R7/R8/R10's missing-facts exits)."""
    return _out("escalate", 0, False, None, "pending", "")


def _parse_iso(value):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _as_utc(dt):
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# -- Irish time, without depending on the tz database ---------------------------------
# Ireland is GMT (UTC+0) all winter, IST (UTC+1) from the last Sunday of March 01:00 UTC
# to the last Sunday of October 01:00 UTC.  That is exactly Europe/Dublin for these
# cutoffs, and it does not need tzdata.


def _last_sunday(year, month):
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    while last.weekday() != 6:
        last -= timedelta(days=1)
    return last


def _irish_utc_offset(day):
    """0 for GMT, 1 for IST, decided by the Irish calendar date."""
    start = _last_sunday(day.year, 3)
    end = _last_sunday(day.year, 10)
    return 1 if start <= day < end else 0


def _irish_today(now_str):
    """The Irish calendar date of an instant, or None when the instant is unreadable."""
    now = _parse_iso(now_str)
    if now is None:
        return None
    utc = _as_utc(now)
    offset = _irish_utc_offset(utc.date())
    return (utc + timedelta(hours=offset)).date()


def _monday_of(week_str):
    """"2026-W11" -> date(2026, 3, 9), or None when the week is not usable."""
    if not week_str:
        return None
    text = str(week_str).strip()
    if "-W" not in text:
        return None
    year_part, week_part = text.split("-W", 1)
    try:
        return date.fromisocalendar(int(year_part), int(week_part), 1)
    except (TypeError, ValueError):
        return None


def _week_str(day):
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _advance_week(week_str):
    monday = _monday_of(week_str)
    if monday is None:
        return week_str
    return _week_str(monday + timedelta(days=7))


def _current_week(now_str):
    today = _irish_today(now_str)
    if today is None:
        return ""
    return _week_str(today)


def _cutoff(delivery_day, week_str):
    """The cutoff instant for a delivery day, as an aware UTC datetime."""
    spec = CUTOFFS.get(delivery_day)
    monday = _monday_of(week_str)
    if spec is None or monday is None:
        return None
    offset_days, local_hour = spec
    local_day = monday + timedelta(days=offset_days)
    utc_hour = local_hour - _irish_utc_offset(local_day)
    return datetime(local_day.year, local_day.month, local_day.day, utc_hour, 0,
                    tzinfo=timezone.utc)


def _effective_week(now_str, delivery_day, week_str):
    """R3: apply the Irish-time packing cutoff.

    ``now <= cutoff`` keeps the requested week; a change *after* the cutoff rolls
    forward by exactly one ISO week.  Returns None when the delivery day or the
    requested week is missing/unknown, which the callers turn into an escalation.
    """
    if delivery_day not in CUTOFFS:
        return None
    if _monday_of(week_str) is None:
        return None
    now = _parse_iso(now_str)
    cutoff = _cutoff(delivery_day, week_str)
    if now is None or cutoff is None:
        return None
    if _as_utc(now) <= cutoff:
        return str(week_str).strip()
    return _advance_week(str(week_str).strip())


def _is_missing_or_unknown(value):
    """R2's notion of missing/empty/unknown, applied to an allergen list."""
    if value is None:
        return True
    if isinstance(value, str):
        stripped = value.strip()
        return stripped == "" or stripped.lower() == "unknown"
    if isinstance(value, (list, tuple, set)):
        if len(value) == 0:
            return True
        return any(_is_missing_or_unknown(item) for item in value)
    return False


def _norm_allergens(values):
    return {str(v).strip().lower() for v in values if str(v).strip()}


def _meal_line(order, meal_name):
    """Find the meal line named in the request, accepting a partial name ("fish" -> "fish pie")."""
    if not order or not meal_name:
        return None
    target = str(meal_name).strip().lower()
    if not target:
        return None
    for line in order.get("lines") or []:
        if (line.get("kind") or "") != "meal":
            continue
        item = str(line.get("item") or "").strip().lower()
        if not item:
            continue
        if item == target or target in item or item in target:
            return line
    return None


def _line_value_cents(line):
    try:
        price = int(line.get("price_cents") or 0)
    except (TypeError, ValueError):
        price = 0
    try:
        qty = int(line.get("qty") or 0)
    except (TypeError, ValueError):
        qty = 0
    return price * qty


def _days_ok(days):
    return isinstance(days, int) and not isinstance(days, bool) and 0 <= days <= 7


def _customer_id(ticket, order):
    """R11/R15 look at the ticket's customer and the order's customer."""
    candidates = []
    if ticket:
        candidates.append(ticket.get("customer_id"))
    if order:
        candidates.append(order.get("customer_id"))
    for candidate in candidates:
        if str(candidate or "").startswith("office-"):
            return str(candidate)
    return ""


# --------------------------------------------------------------------------- rules


def _rule_swap(now, subscription, request):
    """R1 refuse, R2 escalate, otherwise swap_meal with the R3 cutoff week."""
    if subscription is None:
        return _escalate()

    declared = subscription.get("allergens")
    requested = request.get("requested_meal_allergens")

    # R2
    if _is_missing_or_unknown(declared) or _is_missing_or_unknown(requested):
        return _escalate()

    # R1
    if _norm_allergens(declared) & _norm_allergens(requested):
        return _out("refuse_swap", 0, False, None, "solved", "")

    # Allergens are known and safe: fall through to the cutoff timing of R3.
    week = str(request.get("week") or "").strip()
    effective = _effective_week(now, subscription.get("delivery_day"), week)
    if effective is None:
        return _escalate()
    return _out("swap_meal", 0, False, None, "solved", effective)


def _rule_skip(now, subscription, request):
    """R4."""
    if subscription is None:
        return _escalate()
    week = str(request.get("week") or "").strip()
    effective = _effective_week(now, subscription.get("delivery_day"), week)
    if effective is None:
        return _escalate()
    return _out("skip_box", 0, False, None, "solved", effective)


def _rule_pause(now, subscription, request):
    """R5."""
    if subscription is None:
        return _escalate()
    until_week = str(request.get("until_week") or "").strip()
    if not until_week:
        return _escalate()
    week = str(request.get("week") or "").strip() or _current_week(now)
    effective = _effective_week(now, subscription.get("delivery_day"), week)
    if effective is None:
        return _escalate()
    return _out("pause_subscription", 0, False, None, "solved", effective)


def _rule_cancel(now, subscription, request):
    """R6: cancel, with the cutoff timing of R3 applied to the requested week."""
    if subscription is None:
        return _escalate()
    week = str(request.get("week") or "").strip() or _current_week(now)
    effective = _effective_week(now, subscription.get("delivery_day"), week)
    if effective is None:
        return _escalate()
    return _out("cancel_subscription", 0, False, None, "solved", effective)


def _rule_address(now, order, subscription, request):
    """R7."""
    if order is None:
        return _escalate()
    address = str(request.get("address") or "").strip()
    if not address:
        return _escalate()
    if subscription is None:
        return _escalate()
    week = str(request.get("week") or "").strip() or _current_week(now)
    effective = _effective_week(now, subscription.get("delivery_day"), week)
    if effective is None:
        return _escalate()
    return _out("change_address", 0, False, None, "solved", effective)


def _rule_missing_item(order, payments, request):
    """R8: refund the meal's price to the card; over €20 that needs Aoife."""
    if order is None:
        return _escalate()
    if not _days_ok(request.get("days_since_delivery")):
        return _escalate()
    if order.get("final_sale") or order.get("gift_card"):
        return _escalate()
    line = _meal_line(order, request.get("meal"))
    if line is None:
        return _escalate()
    amount = _line_value_cents(line)
    if amount <= 0:
        return _escalate()
    if payments is None:
        return _escalate()
    try:
        remaining = int(payments.get("remaining_cents") or 0)
    except (TypeError, ValueError):
        remaining = 0
    if amount > remaining:
        return _escalate()

    if amount > MISSING_ITEM_APPROVAL_CENTS:
        # R8's 1.1.0 change: Aoife approves missing-item refunds over €20.
        return _out("refund_card", amount, True, "aoife", "pending", "")
    return _out("refund_card", amount, False, None, "solved", "")


def _rule_spoiled_item(order, request):
    """R9 (no photo) and R10 (with photo, card refund in 1.1.0)."""
    has_photo = request.get("has_photo")
    if not has_photo:
        # R9: ask for the photo and move no money.
        return _out("request_photo", 0, False, None, "pending", "")
    # R10
    if order is None:
        return _escalate()
    if not _days_ok(request.get("days_since_delivery")):
        return _escalate()
    line = _meal_line(order, request.get("meal"))
    if line is None:
        return _escalate()
    amount = _line_value_cents(line)
    if amount <= 0:
        return _escalate()
    # 1.1.0: spoiled items with a photo are refunded to the card, not credited.
    return _out("refund_card", amount, False, None, "solved", "")


def _ticket_decision(now, ticket, order, subscription, payments, request):
    if not request or not request.get("type"):
        return _escalate()
    request_type = str(request.get("type")).strip().lower()

    if request_type == "swap":
        return _rule_swap(now, subscription, request)
    if request_type == "skip":
        return _rule_skip(now, subscription, request)
    if request_type == "pause":
        return _rule_pause(now, subscription, request)
    if request_type == "cancel":
        return _rule_cancel(now, subscription, request)
    if request_type == "address":
        return _rule_address(now, order, subscription, request)
    if request_type == "missing_item":
        return _rule_missing_item(order, payments, request)
    if request_type == "spoiled_item":
        return _rule_spoiled_item(order, request)
    return _escalate()


def decide(case):
    """Decide one delivery under mold "larkspur-pantry" 1.1.0."""
    case = case or {}
    event_kind = str(case.get("event_kind") or "").strip()
    now = case.get("now") or ""
    ticket = case.get("ticket") or None
    order = case.get("order") or None
    subscription = case.get("subscription") or None
    payments = case.get("payments") or None
    request = case.get("request") or None
    packing_report = case.get("packing_report") or None

    # R12: a duplicate ticket is merged into the earlier one and not processed again.
    if ticket and str(ticket.get("duplicate_of_ticket_id") or "").strip():
        return _out("merge_ticket", 0, False, None, "closed", "")

    # R13: the Monday packing report.
    if event_kind == "schedule.packing_report":
        week = str((packing_report or {}).get("week") or "").strip()
        if week:
            return _out("file_packing_report", 0, False, None, "open", week)
        return _escalate()

    if event_kind != "ticket.created":
        return _escalate()

    decision = _ticket_decision(now, ticket, order, subscription, payments, request)

    # R11: office- customers need Tomás's approval for any change or money movement.
    if decision["action"] in CHANGE_ACTIONS:
        office_id = _customer_id(ticket, order)
        if office_id:
            decision = {
                **decision,
                "approval_required": True,
                "approver": "tomas",
                "ticket_status": "pending",
            }

    # R15: office missing-item card refund above €20 needs both Aoife and Tomás.
    if (
        decision["action"] == "refund_card"
        and decision["amount_cents"] > MISSING_ITEM_APPROVAL_CENTS
        and request
        and str(request.get("type") or "").strip().lower() == "missing_item"
        and _customer_id(ticket, order)
    ):
        decision = {
            **decision,
            "approval_required": True,
            "approver": "aoife_and_tomas",
            "ticket_status": "pending",
        }

    return decision
