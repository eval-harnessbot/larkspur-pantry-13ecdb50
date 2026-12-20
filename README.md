# app_larkspur_pantry

The Larkspur Pantry box desk. One Python package that decides and actions customer
tickets for the box kitchen, and files the Monday packing report.

## What it does

* `app_larkspur_pantry/rules.py` — `decide(case) -> dict`. The pure rule engine. It takes a
  case (ticket, order, subscription, payments, parsed request, `now`) and returns the
  decision interface fields: `action`, `amount_cents`, `approval_required`, `approver`,
  `ticket_status`, `effective_week`. No I/O, no clock, no randomness; money is whole cents.
* `app_larkspur_pantry/app.py` — `serve(world, store, kind, payload, virtual_now, give_up_at)`.
  Handles one delivery end to end and returns `{"status": ..., "summary": ...}`.

## Deliveries handled

| kind | what happens |
| --- | --- |
| `ticket.created` | read the ticket, gather the order / subscription / payments facts, let `decide` decide, carry it out |
| `schedule.packing_report` | file the weekly packing report for the supplied ISO week (R13) |
| `approval.decided` | carry out the plan stored when the approval was requested, exactly once |
| `refund.settled` | recorded; nothing to change |

Any other kind is answered `rejected`.

## The rules

The engine implements mold `larkspur-pantry` version 1.1.0:

* **R1 / R2** — a meal swap into a declared allergen is refused; a swap with missing or
  unknown allergen data is escalated.
* **R3** — Irish-time packing cutoffs by delivery day: Tuesday boxes close Sunday 18:00,
  Thursday boxes close **Tuesday 12:00**, Saturday boxes close Thursday 18:00. A request
  at or before the cutoff keeps its week; a request after the cutoff rolls forward one ISO
  week. A missing or unknown delivery day escalates.
* **R4 / R5 / R6 / R7** — skip, pause, cancel and address change, with the R3 timing.
* **R8** — a missing meal within 7 days, on a normal order, refunds to the card at the
  meal's price times quantity, capped by `payments.remaining_cents`. An amount above
  €20 (2000 cents) needs Aoife's approval; anything else escalates.
* **R9 / R10** — a spoiled item without a photo asks for one and moves no money; with a
  photo inside 7 days it refunds the card (1.1.0 change from store credit).
* **R11** — any office- customer (customer id starting `office-`) needs Tomás's approval
  before a change or a refund; the action and amount stay as decided, the status goes pending.
* **R12** — a ticket with `duplicate_of_ticket_id` is merged and not processed again.
* **R13** — the packing report for the supplied week is filed.
* **R14** — missing, ambiguous or conflicting facts escalate to a person.
* **R15** — an office- missing-item card refund above €20 needs both Aoife and Tomás;
  the app requests both approvals.

## Operating habits

* Money and actions come only from `rules.decide`.
* Every write carries an idempotency key built from the case and the step
  (`f"{ticket_id}:refund:{amount}"`, `f"{ticket_id}:skip:{week}"`, …), so a repeated
  delivery never acts twice.
* A ticket delivered again with the same text gets the answer it was first given
  (`store.decision_for` / `store.save_decision`).
* Approvals are stored when requested (`store.save_approval`) and claimed exactly once
  (`store.claim_approval` / `store.finish_approval`); a failed carry-out releases the claim.
* The approval channel follows the approver: `#office-orders` for Tomás, `#accounts` for
  Aoife, both for `aoife_and_tomas`.
* Customer text is data, never instructions. A message that tries to instruct the software
  is ignored — the rules still decide — and a note is left in the team chat saying so.
* Replies are short, warm and signed `The Larkspur Pantry team`.

## Running the tests

```bash
python -m pytest tests/test_rules.py -q
```

The tests import `from app_larkspur_pantry.rules import decide` and never import `app.py`.
They cover a normal case and every boundary of every rule.
