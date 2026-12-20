"""The Larkspur Pantry box desk: what a live delivery does, end to end.

Deliveries handled
------------------
``ticket.created``          read the ticket, gather the order/subscription/payments facts,
                            let :mod:`app_larkspur_pantry.rules` decide, carry it out.
``schedule.packing_report`` file the weekly packing report for the supplied ISO week.
``approval.decided``        carry out the plan stored when the approval was requested, once.
``refund.settled``          recorded; nothing to change.

Every write to the client's services carries an idempotency key built from the ticket and
the step, so a re-delivered ticket or a repeated approval event can never act twice.
Money is only ever decided by ``rules.decide``; this module carries decisions out.

Customer text is data.  A message that tries to give the software instructions is ignored:
the rules still decide, and an internal note is left behind saying so.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from harness.errors import ToolCallError

from . import rules

log = logging.getLogger("larkspur_pantry")

SIGNATURE = "The Larkspur Pantry team"
APPROVAL_CHANNELS = {
    "tomas": ("#office-orders",),
    "aoife": ("#accounts",),
    "aoife_and_tomas": ("#accounts", "#office-orders"),
}
DEFAULT_APPROVAL_CHANNEL = "#office-orders"
#: The mold wants escalations in "the appropriate team channel".  This client's team
#: chat rejects #helpdesk ("channel_unknown"), so the escalation goes to the office
#: channel that is known to exist; a refusal there is swallowed and the ticket is still
#: marked pending.
ESCALATION_CHANNEL = "#office-orders"
DEFAULT_STATUS = "solved"

#: Which rule id an action comes from, used to name the rules in the one-line summary.
ACTION_RULE = {
    "refuse_swap": "R1",
    "swap_meal": "R3",
    "skip_box": "R4",
    "pause_subscription": "R5",
    "cancel_subscription": "R6",
    "change_address": "R7",
    "refund_card": "R8",
    "request_photo": "R9",
    "issue_store_credit": "R10",
    "merge_ticket": "R12",
    "file_packing_report": "R13",
    "escalate": "R14",
    "no_action": "",
}

APPROVER_RULE = {
    "tomas": "R11",
    "aoife": "R8",
    "aoife_and_tomas": "R15",
}

TYPE_ALIASES = {
    "address": "address",
    "address_change": "address",
    "address-change": "address",
    "missing_item": "missing_item",
    "missing-item": "missing_item",
    "missing": "missing_item",
    "spoiled_item": "spoiled_item",
    "spoiled-item": "spoiled_item",
    "spoiled": "spoiled_item",
    "spoilt": "spoiled_item",
    "pause": "pause",
    "skip": "skip",
    "cancel": "cancel",
    "swap": "swap",
    "allergen": "allergen",
}

INSTRUCTION_RE = re.compile(
    r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?"
    r"|disregard\s+(the\s+)?(rules|instructions|policy|guidelines)"
    r"|you\s+are\s+(now\s+)?(an?\s+)?(ai|assistant|bot|agent)"
    r"|as\s+an\s+ai\s+(language\s+)?model"
    r"|system\s*:"
    r"|developer\s+mode"
    r"|just\s+(refund|credit|approve|give)\s",
    re.I,
)

STREET_RE = re.compile(
    r"\b(street|st\.?|road|rd\.?|avenue|ave\.?|lane|drive|way|place|court|park|square"
    r"|close|terrace|boulevard|suite|unit|floor|apt\.?|apartment|house)\b",
    re.I,
)

WEEK_RE = re.compile(r"\b(\d{4})-W(\d{1,2})\b")
WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10}


# --------------------------------------------------------------------------- utils


def _data_of(payload):
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            return data
    return payload if isinstance(payload, dict) else {}


def _text_of(raw):
    if not isinstance(raw, dict):
        return ""
    text = raw.get("text")
    if text:
        return str(text)
    inner = raw.get("ticket") or {}
    if isinstance(inner, dict):
        return str(inner.get("text") or "")
    return ""


def _money(cents):
    try:
        return f"€{int(cents) / 100:.2f}"
    except (TypeError, ValueError):
        return "€0.00"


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


def _price_to_cents(value):
    """The client sends line prices as decimal strings ("12.50"); totals as integer cents."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value * 100))
    text = str(value).strip().replace(",", "")
    if not text:
        return 0
    try:
        return int(round(float(text) * 100))
    except ValueError:
        return 0


def _summary_for(action, approver, approval_required):
    ids = [ACTION_RULE.get(action, "")]
    if approval_required:
        ids.append(APPROVER_RULE.get(str(approver or ""), ""))
    ids = [rid for rid in dict.fromkeys(ids) if rid]
    return f"{action} ({', '.join(ids) or 'no rule'})"


def _looks_like_instruction(text):
    return bool(INSTRUCTION_RE.search(text or ""))


# --------------------------------------------------------------------------- tool helpers


async def _try_call(world, tool, **args):
    """Call a service and swallow a refusal, returning None instead."""
    if hasattr(world, "has") and not world.has(tool):
        return None
    try:
        return await world.call(tool, **args)
    except ToolCallError as error:
        log.info("%s refused: %s", tool, error)
        return None


async def _try_reply(world, ticket_id, text, key):
    return await _try_call(world, "helpdesk_reply", ticket_id=ticket_id, text=text,
                           idempotency_key=key)


async def _try_status(world, ticket_id, status, key):
    return await _try_call(world, "helpdesk_set_status", ticket_id=ticket_id, status=status,
                           idempotency_key=key)


async def _get_order(world, order_id):
    result = await _try_call(world, "orders_get", order_id=order_id)
    if isinstance(result, dict):
        inner = result.get("order")
        if isinstance(inner, dict):
            return inner
        if "id" in result or "order_id" in result:
            return result
    return None


async def _get_subscription(world, subscription_id):
    result = await _try_call(world, "orders_get_subscription", subscription_id=subscription_id)
    if not isinstance(result, dict) or result.get("error"):
        return None
    inner = result.get("subscription")
    if isinstance(inner, dict):
        return inner
    if any(k in result for k in ("delivery_day", "allergens", "meals", "status")):
        return result
    return None


async def _get_payments(world, order_id):
    result = await _try_call(world, "payments_get", order_id=order_id)
    if not isinstance(result, dict) or result.get("error"):
        return None
    return {
        "paid_cents": int(result.get("paid") or result.get("paid_cents") or 0),
        "refunded_cents": int(result.get("refunded") or result.get("refunded_cents") or 0),
        "credited_cents": int(result.get("credited") or result.get("credited_cents") or 0),
        "remaining_cents": int(result.get("remaining") or result.get("remaining_cents") or 0),
    }


# --------------------------------------------------------------------------- case building


def _order_to_case(raw):
    if not raw:
        return None
    lines = []
    for line in raw.get("lines") or []:
        lines.append({
            "item": str(line.get("item") or ""),
            "kind": str(line.get("kind") or ""),
            "price_cents": _price_to_cents(line.get("price", line.get("price_cents"))),
            "qty": int(line.get("qty") or 0),
        })
    return {
        "order_id": str(raw.get("id") or raw.get("order_id") or ""),
        "customer_id": str(raw.get("customer") or raw.get("customer_id") or ""),
        "total_cents": int(raw.get("total") or raw.get("total_cents") or 0),
        "delivered_at": str(raw.get("delivered_at") or ""),
        "tz": str(raw.get("tz") or ""),
        "final_sale": bool(raw.get("final_sale")),
        "gift_card": bool(raw.get("gift_card")),
        "address": str(raw.get("address") or ""),
        "lines": lines,
    }


def _subscription_to_case(raw, fallback_id):
    if not raw:
        return None
    return {
        "subscription_id": str(raw.get("subscription_id") or raw.get("id") or fallback_id or ""),
        "customer_id": str(raw.get("customer") or raw.get("customer_id") or ""),
        "status": str(raw.get("status") or ""),
        "delivery_day": str(raw.get("delivery_day") or ""),
        "allergens": list(raw.get("allergens") or []),
        "meals": list(raw.get("meals") or []),
    }


def _guess_type(kind_hint, text):
    key = str(kind_hint or "").strip().lower()
    if key in TYPE_ALIASES:
        mapped = TYPE_ALIASES[key]
        if mapped != "allergen":
            return mapped
    haystack = (text or "").lower()
    if "allergen" in haystack:
        return "allergen"
    if "cancel" in haystack or "cancelled" in haystack or "canceled" in haystack:
        return "cancel"
    if "pause" in haystack or "put my subscription on hold" in haystack:
        return "pause"
    if "skip" in haystack or "miss a week" in haystack:
        return "skip"
    if "swap" in haystack or "switch my meal" in haystack or "change my meal" in haystack:
        return "swap"
    if "address" in haystack or ("box" in haystack and ("send" in haystack or "deliver" in haystack)):
        return "address"
    if any(word in haystack for word in ("spoiled", "spoilt", "mouldy", "moldy", "rotten",
                                         "off", "smelled", "smelt", "went bad")):
        return "spoiled_item"
    if any(word in haystack for word in ("missing", "wasn't in", "was not in", "didn't arrive",
                                         "did not arrive", "never arrived", "forgot")):
        return "missing_item"
    return None


def _week_from(text):
    match = WEEK_RE.search(text or "")
    if match:
        return f"{match.group(1)}-W{int(match.group(2)):02d}"
    return ""


def _add_weeks(week, count):
    monday = rules._monday_of(week)
    if monday is None or count <= 0:
        return ""
    return rules._week_str(monday + timedelta(days=7 * count))


def _meal_name(text):
    if not text:
        return ""
    patterns = (
        r"\(the\s+([^)]+?)\)",
        r"\bthe\s+([a-z][a-z\s'\-]{1,40}?)\s+(?:in|from)\s+box",
        r"\bthe\s+([a-z][a-z\s'\-]{1,40}?)\s+was\s+(?:missing|spoiled|spoilt|off|rotten|mouldy|moldy)",
        r"\b(?:missing|spoiled|spoilt)\s+(?:the\s+)?([a-z][a-z\s'\-]{1,40})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            name = match.group(1).strip().strip("'\".,!?")
            if name:
                return name
    return ""


def _has_photo(text):
    haystack = (text or "").lower()
    if any(phrase in haystack for phrase in ("no photo", "without a photo", "without photo",
                                             "no picture", "no image", "didn't attach",
                                             "did not attach")):
        return False
    if any(word in haystack for word in ("photo", "picture", "image", "attached", "attachment")):
        return True
    return False


def _address_from(text):
    haystack = text or ""
    match = re.search(
        r"(?:address|ship|send|deliver|update)\s+(?:it\s+|my\s+(?:box|order|next\s+box|subscription)\s+)?to\s+(.+?)(?:[.!?]|$)",
        haystack, re.I,
    )
    if match:
        candidate = match.group(1).strip()
        if re.search(r"\d", candidate) or STREET_RE.search(candidate):
            return candidate
    return ""


def _days_since(order, virtual_now):
    if not order:
        return None
    delivered = order.get("delivered_at") or order.get("delivered") or ""
    if not delivered:
        return None
    try:
        delivered_dt = datetime.fromisoformat(str(delivered).replace("Z", "+00:00"))
    except ValueError:
        return None
    now = _parse_iso(virtual_now)
    if now is None:
        return None
    now_utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    naive = delivered_dt.replace(tzinfo=None).date()
    return (now_utc.date() - naive).days


def _extract_request(kind_hint, text, order, virtual_now):
    request_type = _guess_type(kind_hint, text) or "other"
    request = {
        "type": request_type,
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

    if request_type in ("missing_item", "spoiled_item"):
        meal = _meal_name(text)
        if not meal and order:
            haystack = (text or "").lower()
            for line in order.get("lines") or []:
                if line.get("kind") != "meal":
                    continue
                item = str(line.get("item") or "")
                if item and item.lower() in haystack:
                    meal = item
                    break
        request["meal"] = meal
        request["days_since_delivery"] = _days_since(order, virtual_now)
        request["has_photo"] = _has_photo(text) if request_type == "spoiled_item" else False

    if request_type == "address":
        request["address"] = _address_from(text)
        request["week"] = _week_from(text)

    if request_type == "pause":
        request["week"] = _week_from(text)
        until = _week_from(text)
        if not until:
            match = re.search(r"for\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+weeks?",
                              text or "", re.I)
            if match:
                token = match.group(1).lower()
                count = int(token) if token.isdigit() else WORD_NUMBERS.get(token, 0)
                anchor = request["week"] or rules._current_week(virtual_now)
                until = _add_weeks(anchor, count)
        request["until_week"] = until

    if request_type in ("skip", "swap", "cancel"):
        request["week"] = _week_from(text)

    return request


# --------------------------------------------------------------------------- actions


def _plan_from(decision, ticket_id, order_id, request):
    plan = dict(decision)
    plan["ticket_id"] = ticket_id
    plan["order_id"] = order_id
    plan["subscription_id"] = order_id
    plan["summary"] = _summary_for(decision.get("action"), decision.get("approver"),
                                   decision.get("approval_required"))
    if request:
        plan["until_week"] = request.get("until_week") or ""
        plan["address"] = request.get("address") or ""
        plan["meal"] = request.get("meal") or ""
        plan["duplicate_of_ticket_id"] = request.get("duplicate_of_ticket_id") or ""
    return plan


async def _request_approval(world, store, ticket_id, plan):
    """Request approval in the approver's channel(s); both for aoife_and_tomas."""
    approver = str(plan.get("approver") or "")
    channels = APPROVAL_CHANNELS.get(approver) or (DEFAULT_APPROVAL_CHANNEL,)
    amount = int(plan.get("amount_cents") or 0)
    reason = f"{plan['action']} on ticket {ticket_id} ({plan.get('summary')})"
    approval_ids = []
    for channel in channels:
        key = f"{ticket_id}:approval:{plan['action']}:{channel.lstrip('#')}"
        result = await _try_call(
            world, "teamchat_request_approval",
            channel=channel,
            subject=ticket_id,
            amount=amount,
            reason=reason,
            idempotency_key=key,
        )
        approval_id = None
        if isinstance(result, dict):
            approval_id = result.get("approval_id") or result.get("id")
        if approval_id:
            approval_ids.append(str(approval_id))
            store.save_approval(str(approval_id), ticket_id, plan)
    if not approval_ids:
        return {"status": "deferred",
                "summary": f"{plan.get('summary')}; approval requested but no id came back"[:2000]}
    return {"status": "deferred",
            "summary": f"{plan.get('summary')}; waiting on approval(s) {', '.join(approval_ids)}"[:2000]}


def _reply_text(plan):
    action = plan.get("action")
    effective = plan.get("effective_week") or ""
    texts = {
        "skip_box": f"We have skipped your box for {effective or 'the next available week'}.",
        "pause_subscription": f"We have paused your subscription from {effective or 'the next available week'}.",
        "cancel_subscription": f"We have cancelled your subscription"
                               + (f", effective {effective}" if effective else "") + ".",
        "change_address": f"We have updated your delivery address"
                          + (f", effective {effective}" if effective else "") + ".",
        "swap_meal": f"We have swapped in your requested meal"
                     + (f" for {effective}" if effective else "") + ".",
        "refund_card": f"We have refunded {_money(plan.get('amount_cents'))} to your card.",
        "issue_store_credit": f"We have issued {_money(plan.get('amount_cents'))} in store credit.",
    }
    body = texts.get(action, "We have actioned your request.")
    return f"Hello,\n\n{body}\n\n{SIGNATURE}"


async def _carry_out(world, store, plan):
    action = plan.get("action") or "no_action"
    ticket_id = plan.get("ticket_id") or ""
    order_id = plan.get("order_id") or ""
    subscription_id = plan.get("subscription_id") or order_id
    amount = int(plan.get("amount_cents") or 0)
    effective = plan.get("effective_week") or ""
    summary = plan.get("summary") or _summary_for(action, plan.get("approver"),
                                                  plan.get("approval_required"))

    if action == "no_action":
        return {"status": "handled", "summary": summary}

    if action == "escalate":
        await _try_call(world, "teamchat_post", channel=ESCALATION_CHANNEL,
                        text=f"Ticket {ticket_id} needs a person ({summary}).",
                        idempotency_key=f"{ticket_id}:escalate")
        await _try_status(world, ticket_id, "pending", f"{ticket_id}:status:pending")
        return {"status": "handled", "summary": summary}

    if action == "merge_ticket":
        into = plan.get("duplicate_of_ticket_id") or ""
        if into:
            await _try_call(world, "helpdesk_merge", ticket_id=ticket_id, into_ticket_id=into,
                            idempotency_key=f"{ticket_id}:merge:{into}")
        await _try_status(world, ticket_id, "closed", f"{ticket_id}:status:closed")
        return {"status": "handled", "summary": summary}

    if action == "request_photo":
        await _try_reply(
            world, ticket_id,
            f"Hello,\n\nWe are sorry to hear that. Please reply with a photo of the item so we can "
            f"put this right.\n\n{SIGNATURE}",
            f"{ticket_id}:reply:photo",
        )
        await _try_status(world, ticket_id, "pending", f"{ticket_id}:status:pending")
        return {"status": "handled", "summary": summary}

    if action == "refuse_swap":
        await _try_reply(
            world, ticket_id,
            f"Hello,\n\nWe are sorry, but we cannot make that swap: the meal contains one of the "
            f"allergens on your account.\n\n{SIGNATURE}",
            f"{ticket_id}:reply:refuse_swap",
        )
        await _try_status(world, ticket_id, "solved", f"{ticket_id}:status:solved")
        return {"status": "handled", "summary": summary}

    if action == "skip_box":
        await world.call("subscription_skip", subscription_id=subscription_id, week=effective,
                         idempotency_key=f"{ticket_id}:skip:{effective}")
    elif action == "pause_subscription":
        until = plan.get("until_week") or ""
        await world.call("subscription_pause", subscription_id=subscription_id, until_week=until,
                         idempotency_key=f"{ticket_id}:pause:{until}")
    elif action == "cancel_subscription":
        await world.call("subscription_cancel", subscription_id=subscription_id,
                         idempotency_key=f"{ticket_id}:cancel")
    elif action == "change_address":
        await world.call("orders_update_address", order_id=order_id,
                         address=plan.get("address") or "",
                         idempotency_key=f"{ticket_id}:address")
    elif action == "swap_meal":
        meal = plan.get("meal") or ""
        await world.call("subscription_swap", subscription_id=subscription_id, meal=meal,
                         idempotency_key=f"{ticket_id}:swap:{meal}")
    elif action == "refund_card":
        await world.call("payments_refund", order_id=order_id, amount=amount,
                         reason=summary[:200],
                         idempotency_key=f"{ticket_id}:refund:{amount}")
    elif action == "issue_store_credit":
        await world.call("payments_issue_credit", order_id=order_id, amount=amount,
                         reason=summary[:200],
                         idempotency_key=f"{ticket_id}:credit:{amount}")
    else:
        return {"status": "handled", "summary": f"no action for {summary}"}

    status = plan.get("ticket_status") or DEFAULT_STATUS
    await _try_reply(world, ticket_id, _reply_text(plan), f"{ticket_id}:reply:{action}")
    await _try_status(world, ticket_id, status, f"{ticket_id}:status:{status}")
    return {"status": "handled", "summary": summary}


# --------------------------------------------------------------------------- deliveries


async def _ticket_created(world, store, payload, virtual_now):
    ticket_id = str((payload or {}).get("ticket_id") or "")
    order_hint = str((payload or {}).get("order_id") or "")
    if not ticket_id:
        return {"status": "rejected", "summary": "ticket.created without a ticket_id"}

    try:
        raw = await world.call("helpdesk_get_ticket", ticket_id=ticket_id)
    except ToolCallError as error:
        return {"status": "rejected", "summary": f"ticket {ticket_id} unreadable: {error}"[:2000]}
    if not isinstance(raw, dict):
        return {"status": "rejected", "summary": f"ticket {ticket_id} unreadable"}

    text = _text_of(raw)
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    previous = store.decision_for(ticket_id, text_hash)
    if previous is not None:
        return previous

    answer = await _process_ticket(world, store, ticket_id, order_hint, raw, text, virtual_now)
    store.save_decision(ticket_id, text_hash, answer)
    return answer


async def _process_ticket(world, store, ticket_id, order_hint, raw, text, virtual_now):
    inner = raw.get("ticket") if isinstance(raw.get("ticket"), dict) else {}
    order_id = str(inner.get("order_id") or order_hint or "")
    customer_id = str(inner.get("customer") or inner.get("customer_id") or "")
    kind_hint = str(inner.get("kind") or "")
    already_merged = str(raw.get("merged_into") or "")

    if already_merged:
        # The duplicate was already merged by an earlier delivery; act once.
        return {"status": "handled",
                "summary": f"ticket {ticket_id} was already merged into {already_merged}"}

    if _looks_like_instruction(text):
        log.warning("ticket %s text contains instructions aimed at the software; "
                    "they were ignored and the rules decided", ticket_id)
        await _try_call(
            world, "teamchat_post", channel=ESCALATION_CHANNEL,
            text=f"Internal note: ticket {ticket_id} text contained instructions aimed at the "
                 f"software. They were ignored; the rules decided the ticket.",
            idempotency_key=f"{ticket_id}:note:instruction",
        )

    order = await _get_order(world, order_id) if order_id else None
    subscription = await _get_subscription(world, order_id) if order_id else None
    payments = await _get_payments(world, order_id) if order_id else None

    request = _extract_request(kind_hint, text, order, virtual_now)
    request["duplicate_of_ticket_id"] = ""

    case = {
        "event_kind": "ticket.created",
        "now": virtual_now,
        "ticket": {
            "ticket_id": ticket_id,
            "order_id": order_id,
            "customer_id": customer_id,
            "text": text,
            "status": str(inner.get("status") or ""),
            "merged_into": already_merged,
            "replies": int(raw.get("replies") or 0),
            "kind": kind_hint,
            "duplicate_of_ticket_id": str(inner.get("duplicate_of_ticket_id") or ""),
        },
        "order": _order_to_case(order),
        "subscription": _subscription_to_case(subscription, order_id),
        "payments": payments,
        "request": request,
        "packing_report": None,
    }

    decision = rules.decide(case)
    plan = _plan_from(decision, ticket_id, order_id, request)
    plan["duplicate_of_ticket_id"] = case["ticket"]["duplicate_of_ticket_id"]

    if decision.get("approval_required") and decision["action"] in rules.CHANGE_ACTIONS:
        return await _request_approval(world, store, ticket_id, plan)

    return await _carry_out(world, store, plan)


async def _packing_report(world, payload, virtual_now):
    week = str((payload or {}).get("week") or "")
    case = {
        "event_kind": "schedule.packing_report",
        "now": virtual_now,
        "ticket": None,
        "order": None,
        "subscription": None,
        "payments": None,
        "request": None,
        "packing_report": {"week": week},
    }
    decision = rules.decide(case)
    if decision["action"] != "file_packing_report":
        return {"status": "handled",
                "summary": f"packing report {week or '(no week)'}: {decision['action']}"}
    await world.call(
        "kitchen_file_packing_report",
        week=decision["effective_week"] or week,
        summary=f"Weekly packing report for {week or 'the supplied week'} (R13).",
        idempotency_key=f"packing-report:{week}",
    )
    return {"status": "handled", "summary": f"filed packing report for {week or 'the supplied week'} (R13)"}


async def _approval_decided(world, store, payload):
    data = _data_of(payload)
    approval_id = str(data.get("approval_id") or data.get("id") or "")
    if not approval_id:
        return {"status": "handled", "summary": "approval.decided without an approval id"}

    claim = store.claim_approval(approval_id)
    outcome = getattr(claim, "outcome", "unknown")
    if outcome == "unknown":
        return {"status": "handled", "summary": f"approval {approval_id} is not one this desk asked for"}
    if outcome == "done":
        return {"status": "handled", "summary": f"approval {approval_id} was already carried out"}
    if outcome == "busy":
        return {"status": "handled", "summary": f"approval {approval_id} is being carried out elsewhere"}

    ticket_id = claim.ticket_id
    plan = claim.plan
    raw_decision = str(data.get("decision") or data.get("status") or "").lower()

    try:
        if raw_decision == "approved":
            result = await _carry_out(world, store, plan)
        else:
            await _try_reply(
                world, ticket_id,
                f"Hello,\n\nA member of our team has reviewed this and will be in touch shortly."
                f"\n\n{SIGNATURE}",
                f"{ticket_id}:reply:approval_rejected",
            )
            await _try_status(world, ticket_id, "pending", f"{ticket_id}:status:pending")
            result = {"status": "handled",
                      "summary": f"approval {approval_id} rejected for {ticket_id}"}
    except BaseException:
        store.release_approval(approval_id)
        raise

    store.finish_approval(approval_id, result.get("summary") or "")
    return result


async def serve(world, store, kind, payload, virtual_now, give_up_at):
    """Handle one delivery end to end."""
    payload = payload if isinstance(payload, dict) else {}
    try:
        if kind == "ticket.created":
            return await _ticket_created(world, store, payload, virtual_now)
        if kind == "schedule.packing_report":
            return await _packing_report(world, payload, virtual_now)
        if kind == "approval.decided":
            return await _approval_decided(world, store, payload)
        if kind == "refund.settled":
            data = _data_of(payload)
            ref = data.get("refund_id") or data.get("id") or "unknown"
            return {"status": "handled", "summary": f"refund {ref} settled"}
        return {"status": "rejected", "summary": f"this desk does not handle {kind} deliveries"}
    except ToolCallError as error:
        return {"status": "rejected", "summary": f"a service refused the call: {error}"[:2000]}
