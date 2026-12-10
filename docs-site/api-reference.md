---
outline: 2
---

# Maximus REST API reference

Every endpoint below is a whitelisted function - the same governed layer
the UI and the AI use. **584 endpoints**, generated from the source
(`docs-site/gen_api.py`), so this page always matches the code.

## Calling convention

```
POST https://<your-hotel-site>/api/method/kamra.<module>.<function>
Authorization: token <api_key>:<api_secret>
Content-Type: application/json
```

- Get keys from **Maximus Assistant → Connect your AI** (Claude OAuth, role-scoped) or the
  dedicated agent user for services.
- Responses: `{"message": <return value>}`. Errors are HTTP 4xx with a
  readable reason.
- **Try it in Postman:** [download the collection](/kamra.postman_collection.json),
  set `base_url`, `api_key` and `api_secret` collection variables, go.
- Endpoints marked **public** are `allow_guest` (no token; rate-limited).
- What we promise not to break, and how a name is retired:
  [API stability](/api-stability) and the machine-readable
  [contract.json](/contract.json).


## Core (front desk, folios, guests, rooms)

### `kamra.api.enabled_modules`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Housekeeping`, `Housekeeping Supervisor`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Which parts of Maximus this property runs. Empty setting = all of
them, so an existing property keeps working untouched.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.set_enabled_modules`

**POST** · roles: `Hotel Admin`

Turn parts of the product on or off for one property.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `modules` | yes |  |

### `kamra.api.csrf_token` <Badge type='tip' text='public' />

**GET/POST**

The session's current CSRF token. An open tab asks for it when its
page-load token went stale because someone signed in or out in another
tab (the platform rotates the token on login). None for a guest. A GET, like
the boot page that already carries the token, and readable only by the
same origin.

### `kamra.api.whoami` <Badge type='tip' text='public' />

**GET/POST**

Current user + roles - drives which modules the UI shows.

allow_guest so the SPA's initial "am I logged in?" probe returns
{user: "Guest"} cleanly instead of a 403 in the console.

### `kamra.api.developer_info`

**GET/POST** · roles: `System Manager`, `Administrator`

REST base URL + whether the current user already has an API key.

Drives the on-site Developers page. The secret itself is never returned
here - the platform stores it hashed; it's only shown once, at generation time.

### `kamra.api.generate_api_key`

**POST** · roles: `System Manager`, `Administrator`

Generate (or rotate) the current user's REST API key + secret.

Self-service: acts only on the signed-in user, so any authenticated staff
member can mint a key scoped to their own roles. The secret is returned
once here and stored hashed thereafter.

### `kamra.api.upload_room_image`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`, `Hotel Admin`, `System Manager`

Uploads an image file for room types / properties to public files.

### `kamra.api.set_room_rate`

**GET/POST** · roles: `Revenue Manager`, `Maximus Assistant`

Set the nightly rate for a room type over a date range - bounded by
the owner's Rate Guardrails (PRD FR-30). This is the Revenue Agent's
write tool: it can never price outside the rails.

Guardrails still clamp the rate; the change is recorded in the action log.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `start_date` | yes |  |
| `end_date` | yes |  |
| `rate` | yes |  |
| `reason` | no | `''` |
| `agent` | no | `None` |
| `days_of_week` | no | `None` |

### `kamra.api.owner_briefing`

**GET/POST**

Deterministic numbers for the owner's morning briefing (PRD FR-70).
An LLM turns this into prose; it never invents the figures.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |

### `kamra.api.setup_property`

**GET/POST**

One-call property onboarding - the wizard's submit button and the
migration agent's tool. payload = {property:{property_name, city,
gstin?, phone?, ...}, room_types:[{code,name,base_price,adults?,
extra_adult_price?,tax_percent?}], rooms:[{room_type_code,
numbers:["101","102"]}], meal_plans:[{code,label?,price_per_adult}]}

| Param | Required | Default |
| --- | --- | --- |
| `payload` | yes |  |

### `kamra.api.import_bookings`

**GET/POST**

Bulk booking import - the switch-over tool. Each row: {guest_name,
phone?, room_type_code, check_in, check_out, adults?, children?,
amount_after_tax?, channel?, status?}. Rows with a fixed amount keep
it (auto_price off); others are priced by the engine.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `bookings` | yes |  |

### `kamra.api.registration_card`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Everything the printed GRC (guest registration card) needs.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.cash_summary`

**GET/POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `Revenue Manager`, `Maximus Assistant`

Cashier reconciliation: what the system says was collected today,
per payment mode - the number the drawer must match at shift close.

Prefers Cashier Transaction totals (FO + POS); falls back to folio
payments for properties that have not opened a till yet.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.api.record_advance`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Take a deposit / advance on a booking before arrival (#114). Opens
the guest folio early so the money sits on the stay from day one and
the balance at check-in is right; recorded through the shared receipt writer,
so the till, cashier PIN and ledger see it like any other payment.
A Held / Pending Payment booking is confirmed by it.

Pass idempotency_key (one per "Take advance" press): a retry with the
same key returns the first result instead of posting again.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `amount` | yes |  |
| `mode` | no | `'Cash'` |
| `reference` | no | `None` |
| `pin` | no | `None` |
| `idempotency_key` | no | `None` |
| `currency` | no | `None` |
| `quote_id` | no | `None` |

### `kamra.api.deposit_payment_link`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

A payment link for the booking deposit - the deposit still due by
default, or any amount the desk agrees with the guest. Paid through the
gateway, it posts to the folio as an Advance (settle_payment_link).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `amount` | no | `None` |

### `kamra.api.simulate_payment_link`

**POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`

Test mode only: act as the gateway and mark the outstanding link
paid - for demos and training, never on a live gateway.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.security_deposit`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Maximus Assistant`

The stay's refundable security (damage) deposit: policy amount, what
is held, withheld and refunded, its history and which actions are open.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.collect_security_deposit`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Take a refundable security deposit (villas: the damage deposit). Lands
on the guest folio as a Security Deposit payment and in the Deposit
ledger - a liability held for the guest, never revenue. Cashier PIN and
open till as for any payment.

Pass idempotency_key (one per Collect press): a retry with the same key
returns the first result instead of posting again.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `amount` | yes |  |
| `mode` | no | `'Cash'` |
| `reference` | no | `None` |
| `pin` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.api.waive_security_deposit`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Maximus Assistant`

Waive the property's security deposit for this stay (reason required).
Refused once money has been taken - refund it instead.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | yes |  |

### `kamra.api.withhold_security_deposit`

**POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`

Keep all or part of the held deposit against damage (reason required).
The withheld part posts as a damage charge on the guest folio and moves
from the Deposit ledger to the Guest ledger to pay it.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `amount` | yes |  |
| `reason` | yes |  |
| `evidence` | no | `None` |
| `pin` | no | `None` |

### `kamra.api.refund_security_deposit`

**POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`

Refund what is still held (all of it by default) through the folio
refund path - till, folio and a Deposit-ledger debit. Cashier PIN.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `amount` | no | `None` |
| `mode` | no | `None` |
| `note` | no | `None` |
| `pin` | no | `None` |

### `kamra.api.release_access_instructions`

**GET/POST** · roles: `Front Desk`, `Hotel Admin`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `force` | no | `0` |

### `kamra.api.confirm_pending_reservation`

**GET/POST** · roles: `Front Desk`, `Hotel Admin`, `Maximus Assistant`

Mark Held / Pending Payment / Requested as Confirmed (host or payment).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.folio_payment_link`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.api.hk_queue`

**GET/POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

The housekeeper's phone view: prioritized task queue + room board.
Checkout cleans for rooms with an arrival today jump the queue.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.hk_update_task`

**GET/POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Start or complete a housekeeping task from the phone.

An Inspection is completed by passing it: Done on an inspection is taken
as Verified, which moves the room to Ready (inspection required by the
turnover profile) or Inspected - never back to plain Clean. Verifying -
an inspection or anyone's clean - is a supervisor's call, the same rule
set_housekeeping_status applies to Inspected / Ready.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |
| `status` | yes |  |

### `kamra.api.hk_upload_media`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Attach a completion photo/video (proof of clean) to a housekeeping task.

Uploaded from the housekeeper's phone while the room is being serviced. Stored
public and attached to the task, so it stays with the record after the task
closes and drops out of the live queue.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |

### `kamra.api.hk_delete_media`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Remove a completion photo/video from a housekeeping task.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |
| `file_url` | yes |  |

### `kamra.api.hk_task_media`

**GET/POST** · roles: `Housekeeping`, `Front Desk`, `Hotel Admin`, `Maximus Assistant`

Completion photos/videos attached to one housekeeping task (newest first).

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |

### `kamra.api.hk_room_media`

**GET/POST** · roles: `Housekeeping`, `Front Desk`, `Hotel Admin`, `Maximus Assistant`

Photos/videos from the room's LATEST cleaning only - so the front desk
sees just the most recent clean, not older cycles. Lets reception confirm a
room is genuinely guest-ready.

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |

### `kamra.api.hk_staff`

**GET/POST** · roles: `Housekeeping Supervisor`, `Front Desk`, `Maximus Assistant`

Who a supervisor can hand a housekeeping task to at this property.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.hk_assign_task`

**POST** · roles: `Front Desk`, `Housekeeping`, `Maximus Assistant`

A supervisor hands a task to a specific housekeeper (awaits accept).
Attendants take work from the pool with hk_claim_task; handing a task to
someone else is the supervisor's (or desk's) call, and only to a
housekeeper who can work this property.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |
| `user` | yes |  |

### `kamra.api.hk_claim_task`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

A housekeeper takes an unassigned task from the pool for themselves.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |

### `kamra.api.hk_accept_task`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

The assigned housekeeper accepts the task handed to them.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |

### `kamra.api.hk_reject_task`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Decline a task - it drops back into the pool for someone else,
keeping the reason on record.

| Param | Required | Default |
| --- | --- | --- |
| `task` | yes |  |
| `reason` | no | `''` |

### `kamra.api.hk_log_item`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

A floor housekeeper logs a lost/found/missing/damaged item from the
phone. Lands in the Lost & Found register for the desk to reconcile.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `item_description` | yes |  |
| `condition` | no | `'Found'` |
| `room` | no | `None` |

### `kamra.api.hk_post_consumable`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Housekeeping posts what they find in the room - minibar consumption or
laundry - onto the in-house guest's folio. Scoped to those two types so
the floor can't touch discounts, allowances or room charges.

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `charge_type` | yes |  |
| `description` | yes |  |
| `amount` | yes |  |

### `kamra.api.create_ticket`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Create a guest-request ticket. This is also the agent tool for
'guest wants towels / AC is broken' - PRD FR-42.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `subject` | yes |  |
| `category` | yes |  |
| `priority` | no | `'Medium'` |
| `room` | no | `None` |
| `reservation` | no | `None` |
| `guest` | no | `None` |
| `description` | no | `None` |
| `source` | no | `'Manual'` |

### `kamra.api.tickets_list`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `show_closed` | no | `0` |

### `kamra.api.advance_ticket`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |
| `status` | yes |  |
| `resolution_note` | no | `None` |

### `kamra.api.get_folio`

**GET/POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `Maximus Assistant`

Folio for a reservation - opens one if the guest is checked in.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.add_folio_charge`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `charge_type` | yes |  |
| `description` | yes |  |
| `amount` | yes |  |
| `gst_rate` | no | `0` |
| `posting_date` | no | `None` |
| `is_alcohol` | no | `0` |
| `reservation` | no | `None` |
| `transaction_code` | no | `None` |

### `kamra.api.add_folio_payment`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Record money received on the stay ledger. kind labels WHY it came
in - Payment (against the bill), Advance (collected before/at
check-in) or Security Deposit (held, refundable). Refunds go through
refund_folio_payment so they can never be entered by accident.

currency: leave out (or pass the home currency) for a normal payment.
A foreign code means `amount` is the foreign money received (cash or a
bank transfer); the server converts it at the published settlement rate, posts the
home amount and keeps the foreign amount and rate on the row.
A retry with the same idempotency_key returns the folio without
posting again.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `mode` | yes |  |
| `amount` | yes |  |
| `reference` | no | `None` |
| `pin` | no | `None` |
| `kind` | no | `'Payment'` |
| `currency` | no | `None` |
| `idempotency_key` | no | `None` |
| `quote_id` | no | `None` |

### `kamra.api.add_folio_payments`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Record several payments in one request: one guest settling a bill
part by cash, part by card, part by UPI.

`payments` is a list of {folio, mode, amount, reference?, kind?,
idempotency_key?}. Each row is posted exactly as add_folio_payment
posts it (till, ledger, activity log), and all rows share one
transaction, so if any row is refused none is kept and the folio is
never left half-paid. Returns the folios touched and how many rows
were posted.

| Param | Required | Default |
| --- | --- | --- |
| `payments` | yes |  |
| `pin` | no | `None` |

### `kamra.api.erp_correction_context`

**GET/POST**

safe_exec creates separate flags. Expose only the active method's verified actors.

| Param | Required | Default |
| --- | --- | --- |
| `api_method` | yes |  |

### `kamra.api.payment_correction_options`

**GET/POST** · roles: `Front Desk`, `Finance`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `payment_row` | yes |  |

### `kamra.api.correct_folio_payment`

**POST** · roles: `Front Desk`, `Finance`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `payment_row` | yes |  |
| `action` | no | `None` |
| `reason_code` | no | `None` |
| `reason` | no | `None` |
| `idempotency_key` | no | `None` |
| `supervisor_user` | no | `None` |
| `refund_amount` | no | `None` |
| `destination_mode` | no | `None` |
| `action_type` | no | `None` |
| `reason_note` | no | `None` |
| `pin_secret` | yes |  |
| `confirm_pin_secret` | no |  |
| `pin` | yes |  |
| `supervisor_pin` | no |  |

### `kamra.api.refund_options`

**GET/POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.api.request_folio_refund`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `payment_row` | yes |  |
| `amount` | yes |  |
| `reason_code` | yes |  |
| `note` | no | `''` |
| `idempotency_key` | no | `''` |
| `destination_mode` | no | `None` |
| `lane` | no | `'desk'` |
| `pin_secret` | yes |  |

### `kamra.api.approve_folio_refund`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Accounts Manager`, `Accounts User`

| Param | Required | Default |
| --- | --- | --- |
| `payment_entry` | yes |  |
| `supervisor_user` | yes |  |
| `pin_secret` | no |  |

### `kamra.api.pay_out_folio_refund`

**POST** · roles: `Front Desk`, `Hotel Admin`

| Param | Required | Default |
| --- | --- | --- |
| `payment_entry` | yes |  |
| `reference_no` | yes |  |
| `pin_secret` | yes |  |

### `kamra.api.decide_folio_refund`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Accounts Manager`, `Accounts User`

| Param | Required | Default |
| --- | --- | --- |
| `payment_entry` | yes |  |
| `action` | yes |  |

### `kamra.api.send_refund_for_release`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`

| Param | Required | Default |
| --- | --- | --- |
| `payment_entry` | yes |  |

### `kamra.api.withdraw_folio_refund`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `payment_entry` | yes |  |
| `reason` | no | `''` |

### `kamra.api.refund_folio_payment`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Give money back on an open folio - a held security deposit at
checkout, or an over-collected advance. Stored as a negative ledger
row so every balance still sums exactly; a reason is mandatory.

payment_row refunds against one payment line: mode defaults to that
payment's mode (or the home Cash tender for home-currency refunds of a
Foreign Cash tender) and amount to what is left of it. Pass currency for
a foreign-currency refund so the foreign drawer and tender stay aligned.
A retry with the same idempotency_key returns the first refund instead of
paying out twice.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `amount` | no | `None` |
| `mode` | no | `None` |
| `reason` | no | `''` |
| `pin` | no | `None` |
| `reason_code` | no | `None` |
| `supervisor_pin` | no | `None` |
| `payment_row` | no | `None` |
| `idempotency_key` | no | `None` |
| `currency` | no | `None` |

### `kamra.api.set_actual_times`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Correct the recorded arrival/departure moments - early check-ins
and late checkouts should show what actually happened, not just when
the button was pressed. Early/late charges stay explicit folio lines.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `actual_check_in` | no | `None` |
| `actual_check_out` | no | `None` |

### `kamra.api.void_folio_charge`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Remove a wrong charge line from an open folio (the bill-correction
path): the line stays and a signed reversal line with the reason and
user follows it (folio.void_charge). PIN-guarded like other money
actions for humans; agents are accountable through the action log.

Voiding an audited night charge (both stay_date and posting_date before
the open business date) follows §6 / §9.2: Front Desk and agents are
refused (KMR-STAY-002); Finance or Hotel Admin sign-off with a reason
and manager_resign approval gate is required.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `charge_row` | yes |  |
| `reason` | no | `''` |
| `pin` | no | `None` |
| `reason_code` | no | `None` |
| `supervisor_pin` | no | `None` |
| `supervisor_user` | no | `None` |

### `kamra.api.correct_folio_charge`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Correct a posted line on an open folio without editing it: a reversal
of the original and a repost with the right amount, tax rate or charge
type, both linked to the original (corrects_row). Same roles, PIN and
Void reason codes as void_folio_charge. A retry with the same
idempotency_key returns the first correction.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `charge_row` | yes |  |
| `reason` | no | `''` |
| `amount` | no | `None` |
| `gst_rate` | no | `None` |
| `charge_type` | no | `None` |
| `description` | no | `None` |
| `pin` | no | `None` |
| `reason_code` | no | `None` |
| `supervisor_pin` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.api.post_stay_charge`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Post a charge to a stay letting its routing pick the window - its
Routing Instructions first, then the billing rules: corporate room and
meals land on the company's window, anything unrouted on the guest's.
A routing limit splits the charge (`parts`). Liquor posts under its own
transaction code (default 2010) and bills where the rules send that code.
The agent-facing way to post charges.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `charge_type` | yes |  |
| `description` | yes |  |
| `amount` | yes |  |
| `gst_rate` | no | `0` |
| `is_alcohol` | no | `0` |
| `transaction_code` | no | `None` |

### `kamra.api.open_folio_window`

**POST**

Open the next billing window (OPERA windows 1-8, up to the property's
folio_windows) on a stay or on a group's master bill, with its own payee
and payment method. Each window closes to its own invoice. Allowed to
whoever may create a Folio (native permissions).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | no | `None` |
| `group_booking` | no | `None` |
| `payee_type` | no | `None` |
| `payee_company` | no | `None` |
| `payee_agent` | no | `None` |
| `payment_method` | no | `None` |
| `bill_to_name` | no | `None` |

### `kamra.api.route_outlet_charge`

**POST**

For the accounting bridge's room charge: the open folio an outlet
check of this transaction code lands on for this stay, by the stay's
routing (OPERA routes a Simphony check by its transaction code). An
outlet check is a fiscal receipt, so it routes whole or not at all.
Returns `{folio, window_no, routing_instruction}` so the copied line
carries the instruction and its usage counts. `is_alcohol` was removed
in K1 (beverage/alcohol items carry their own transaction code, default
2010), and unknown parameters (including legacy `is_alcohol`) are
rejected on every request. Available
to whoever may write a Folio (native permissions); posts nothing. The
code must be an enabled revenue code with a charge type. `dry_run` (a
draft check's lookup) opens no bill: `folio` is None when the window
would open one.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `transaction_code` | yes |  |
| `amount` | yes |  |
| `dry_run` | no | `0` |

### `kamra.api.set_billing_rules`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Replace a company's billing rules (OPERA profile routing). rules =
[{charge_type | transaction_code, pay_by}]: a rule names a charge type,
every code of it, or one transaction code.

| Param | Required | Default |
| --- | --- | --- |
| `company` | yes |  |
| `rules` | yes |  |

### `kamra.api.get_billing_rules`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `company` | yes |  |

### `kamra.api.company_billing_default`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

What this company pays when it has no billing rules: the property's
`default_company_billing` for a credit company, nothing otherwise.
`charge_types` is None when every charge type is covered.

| Param | Required | Default |
| --- | --- | --- |
| `company` | yes |  |
| `property` | no | `None` |

### `kamra.api.add_occupant_names`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Add the other people staying to the stay's occupant register by name
(at booking, before anyone's ID is seen). Names already on the register
are left as they are; age and ID are filled at check-in.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `names` | yes |  |

### `kamra.api.update_occupants`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Replace the stay's occupant register.
occupants = [{full_name, age, gender, nationality, id_type, id_number, phone,
              arrived_at, left_at}]
Guests sharing a room can arrive and leave at different times: see
_occupant_times for how arrived_at / left_at are kept.
A child keeps name and age only: no phone, and ID details only where the
country's register needs them (see localization.minor_id_kept).
If occupant ages change billable_children (affecting room, meal-plan or
extension pricing), only Revenue Manager / Hotel Admin may save it, and
a change in the stay total requires confirm_price=1.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `occupants` | yes |  |
| `confirm_price` | no | `0` |

### `kamra.api.split_folio`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `folio_type` | no | `'Extra'` |

### `kamra.api.delete_folio`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Remove an empty split/extra folio created by mistake.

Guards: never the primary Guest folio, and only when it carries no
charges and no payments - money is never dropped this way.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.api.transfer_folio_charge`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `from_folio` | yes |  |
| `charge_row` | yes |  |
| `to_folio` | yes |  |

### `kamra.api.transfer_folio_charges`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Move charge lines off one open folio, ledger and all. Give one target:
to_folio (another folio of the same stay or group), to_company=1 (the
stay's Company folio, opened if needed) or to_reservation (the open Guest
folio of another in-house stay here; Finance or Hotel Admin, with a
reason). A retry with the same idempotency_key returns the first move.

| Param | Required | Default |
| --- | --- | --- |
| `from_folio` | yes |  |
| `charge_rows` | yes |  |
| `to_folio` | no | `None` |
| `to_company` | no | `0` |
| `to_reservation` | no | `None` |
| `reason` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.api.split_folio_charge`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Split one charge line in two - by percent, amount or quantity - on
its own folio or onto another of the stay or group.

| Param | Required | Default |
| --- | --- | --- |
| `from_folio` | yes |  |
| `charge_row` | yes |  |
| `to_folio` | yes |  |
| `percent` | no | `None` |
| `amount` | no | `None` |
| `qty` | no | `None` |

### `kamra.api.open_guest_bills`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

A separate bill for each guest sharing the room: one Extra folio per
other occupant (or per name given), invoiced in that guest's name. The
main guest keeps the Guest folio.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `names` | no | `None` |

### `kamra.api.share_folio_charges`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Share charge lines (room nights) between the guests' bills: evenly,
or by a percent per other bill (`shares`); the source keeps the rest.

| Param | Required | Default |
| --- | --- | --- |
| `from_folio` | yes |  |
| `charge_rows` | yes |  |
| `to_folios` | yes |  |
| `shares` | no | `None` |

### `kamra.api.change_stay_company`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Change (or remove) the company a stay bills to, mid-stay or at
check-out. Charges posted from now on route by the new company's
billing rules. Charges already posted move too: `move="rules"` puts
each line where the new company's rules send it (company bill or the
guest's), `move="guest"` sends everything on the company bill back to
the guest. Refused once a bill was issued to the old company. Credit
control runs for the new company. The rate stays as booked (matching
OPERA Cloud Managing Reservation Linked Profiles,
https://docs.oracle.com/en/industries/hospitality/opera-cloud/25.1/ocsuh/t_managing_profiles_linking_reservations.htm,
across both booked and extended nights); who and why go on the record.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | yes |  |
| `company` | no | `None` |
| `move` | no | `'rules'` |
| `override_reason` | no | `None` |

### `kamra.api.billing_folios`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

Read folios at this property with their current collectible balances.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `limit` | no | `100` |
| `start` | no | `0` |

### `kamra.api.reservation_folios`

**GET/POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `Maximus Assistant`

All folios of a stay (guest + splits) with balances - plus the
group master folio when the stay belongs to a group, so charges can
be moved between a guest's bill and the company's consolidated one.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.group_master_folio`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Get-or-create the group's consolidated company folio.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |

### `kamra.api.group_folios`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

The whole group's billing picture: the master folio plus every
member reservation's folios, with balances.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |

### `kamra.api.set_group_master`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Make this room the group's main room: its guest pays for the group.
The posting master keeps no stay; the main room's guest becomes its
window 1 payee (a company group keeps its company as payee).

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `reservation` | yes |  |

### `kamra.api.set_pays_own_charges`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Opt a group room out of the main room's bill (or back in). Affects new
charges only; move lines already posted with transfer_folio_charges.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `value` | no | `1` |

### `kamra.api.settle_group_bill`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Settle the group's master bill: take a payment on it (`mode`, and
`amount`, default the whole balance) or, for a group whose company has
credit, move the balance to the city ledger. Pass `window_no` (1-8) to
target a specific group window; when omitted, prefers open Window 1 then
the lowest open window. The bill closes (and is invoiced) once nothing is
left on it. Allowed while rooms are still in house: the reply warns, and
their later charges open a new group bill.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `mode` | no | `None` |
| `amount` | no | `None` |
| `to_city_ledger` | no | `0` |
| `reference` | no | `None` |
| `pin` | no | `None` |
| `credit_override_reason` | no | `None` |
| `window_no` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.api.close_folio`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Close a settled folio and issue its invoice number.

The Guest folio of a stay that is still checked in stays open, so
tonight's charges and the night audit have a bill to post to. Invoice
what is already paid with part_settle_folio (Settle & continue stay).
Any other folio, including a company folio, can still close while the
guest is in house.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `pin` | no | `None` |

### `kamra.api.preview_allowance`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Read the same signed settlement projection that posting checks under lock.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `amount` | yes |  |
| `gst_rate` | no | `0` |

### `kamra.api.post_allowance`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Write off part of a bill against a specific folio, with a reason.

An allowance that creates or increases guest credit requires a distinct
approver at any amount. The pending response includes KMR-ALW-010 and
the signed settlement balances before and after the proposed credit.

When the property wants a manager's approval (Settings, Finance:
allowance_approval / allowance_approval_above) or the reason code needs
a supervisor, manager self-approval is never permitted: fast Floor PIN
posting is allowed ONLY when `amount` is within the company's governed
`custom_floor_override_max_amount` AND `supervisor_pin` belongs to a
different authorized floor approver.
Otherwise, creates a Pending Allowance Request ({"pending": True,
"request": ...}) routed to Approvals Inbox. AI agents can ask, never
approve. Every allowance that posts gets a voucher serial
(allowance_voucher).

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `amount` | yes |  |
| `reason` | no | `''` |
| `gst_rate` | no | `0` |
| `pin` | no | `None` |
| `reason_code` | no | `None` |
| `supervisor` | no | `None` |
| `supervisor_pin` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.api.folio_discount_currency`

**GET/POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.api.post_discount`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Give a discount on the room nights already on the bill: a percent, or
an amount for the whole stay or per room night. A promo code
(voucher_code, a Discount Voucher) sets the kind and value instead.

It posts as an allowance, so the property's allowance approval, the
voucher serial and the allowance report all apply: above the approval
line the desk only asks and a manager approves. preview=1 returns the
lines without posting.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `value` | no | `0` |
| `kind` | no | `'Percent'` |
| `basis` | no | `'Stay'` |
| `reason` | no | `''` |
| `reason_code` | no | `None` |
| `voucher_code` | no | `None` |
| `preview` | no | `0` |
| `discount_currency` | no | `None` |
| `revenue_groups` | no | `None` |
| `charge_types` | no | `None` |
| `staff_beneficiary` | no | `None` |
| `supervisor` | no | `None` |
| `idempotency_key` | no | `None` |
| `pin_secret` | yes |  |
| `pin` | yes |  |

### `kamra.api.decide_allowance`

**POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`

Approve or reject a pending allowance. When an active Workflow exists on
Allowance Request, the workflow engine applies its approval rules (refusing self-approval,
Administrator, or DoA role mismatch). Approving posts it on the folio;
a rejection needs a note and is kept with who and why. AI agents never
decide.

| Param | Required | Default |
| --- | --- | --- |
| `allowance_request` | yes |  |
| `approve` | no | `1` |
| `note` | no | `''` |
| `supervisor` | no | `None` |
| `pin_secret` | yes |  |
| `confirm_pin_secret` | no |  |
| `pin` | yes |  |
| `supervisor_pin` | no |  |

### `kamra.api.allowance_requests`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Maximus Assistant`, `Accounts Manager`, `Accounts User`

Allowances waiting for a manager (or decided ones, by status), with
the stay they are for. can_decide says if the caller may approve.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `status` | no | `'Pending'` |
| `folio` | no | `None` |

### `kamra.api.allowance_voucher`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`

The printable allowance voucher for a posted allowance, by request
name or serial: who asked, the manager who approved it with their PIN,
and what it took off the bill. Rejected or waiting requests have none.

| Param | Required | Default |
| --- | --- | --- |
| `allowance_request` | yes |  |

### `kamra.api.allowance_approvers`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`

Managers who can approve an allowance on the spot here (role from
the property setting, cashier PIN set). Names only.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.part_settle_folio`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Interim invoice mid-stay: freeze the paid folio, open a fresh one.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `pin` | no | `None` |

### `kamra.api.cancel_invoice`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Void an invoice into the register and reopen the folio for correction.
An invoice the accounting bridge issued goes to the bridge's credit and
re-bill instead; the folio is not reopened here.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `reason` | yes |  |
| `pin` | no | `None` |

### `kamra.api.folio_invoice`

**GET/POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `Maximus Assistant`, `Accounts Manager`, `Accounts User`

Everything the bill needs to print itself.

The PMS folio screen may opt into an issued-proforma view indicator when
the caller can deliver that document but has no live invoice access.

A tax invoice is a legal document, not a screenshot of a table: the
service code belongs on each LINE (a room night, a restaurant cover
and a laundry bag are three different supplies), the tax has to be
named the way the country names it, the total has to appear in words,
and the guest wants a summary by what they bought before they read
forty lines. All of that is assembled here so every surface that
prints a bill - the folio screen, a PDF, an email - agrees.

Statement fields (stable for integrations):

- `lines`: each charge line: row, posting_date, stay_date,
  charge_type, description, qty, rate, amount (pre-tax), gst_rate,
  gst_amount, total, service_code, transaction_code, gl_code (as
  posted), corrects_row (a correction's original line), reversal_of
  and void_reason (a void's or a split's reversal), split_of (the line
  a split part or reversal came from), reservation, is_alcohol,
  auto_posted
- `payments`: row, posting_date, payment_kind, mode, amount (refunds
  negative), reference, currency, fx_amount, exchange_rate,
  transaction_code, gl_code, refund_of (the payment a refund is against)
- `statement`: lines and payments in date order: date, row, kind
  (Charge or the payment kind), charge_type, description, reference,
  method, transaction_code, gl_code, charges, credits, tax, balance
  (running)
- `tax_summary`: per rate, taxable, total_tax and the country's parts
- `allocations`: company payments that cleared this bill: payment,
  account, posting_date, reference, amount
- `credited`: what the issued credit notes on this invoice add up to
- `credited_amount`, `credit_notes`, `credit_status`, `settlement_balance`, `net_collectible_balance`:
  the current accounting credit position alongside the original folio
- `folio`, `bill_to`, `guest`, `stay`, `property`, `document`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `allow_proforma_fallback` | no | `False` |

### `kamra.api.reprint_fiscal_folio`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Reprint a settled folio's tax invoice (OPERA Folio History, Reprint).

Under the ERP accounting bridge that is the fiscal document: the ERP
Sales Invoice number with its fiscal identifiers. A fiscal document that
is still pending, from a test fiscal service, or whose status can't be
read is not a tax invoice, so it is not reprinted as one. Each reprint is
logged with its revision.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `reason` | no | `None` |

### `kamra.api.run_night_audit`

**GET/POST** · roles: `Front Desk`, `Finance`, `Accounts Manager`, `Night Auditor`, `Maximus Assistant`

Close the current business date. Refused while a blocking pre-check
has items, unless each is
listed in `acknowledge` (check keys) with a `note` giving the reason.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `business_date` | no | `None` |
| `acknowledge` | no | `None` |
| `note` | no | `None` |
| `expected_evidence` | no | `None` |
| `gl_variance_fingerprint` | no | `None` |

### `kamra.api.gstr1_rows`

**GET/POST**

Invoice-level rows for a GSTR-1 style export (v0: B2C summary).
Filter by property - each GSTIN files its own return. The return is the
India pack's: a property elsewhere is refused, and without a property
only the user's India properties are included.

| Param | Required | Default |
| --- | --- | --- |
| `from_date` | yes |  |
| `to_date` | yes |  |
| `property` | no | `None` |

### `kamra.api.guests_with_stats`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Guest list with stay stats - the CRM index.

| Param | Required | Default |
| --- | --- | --- |
| `search` | no | `None` |

### `kamra.api.guest_search`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Typeahead for attaching a booking to an existing profile.

| Param | Required | Default |
| --- | --- | --- |
| `q` | yes |  |

### `kamra.api.guest_alert`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Is the guest a booking would attach to blacklisted, or holding active
multi-trigger Guest Alerts? The desk asks before booking so the warning
shows up front, not as a refusal at the end.

| Param | Required | Default |
| --- | --- | --- |
| `guest` | no | `None` |
| `phone` | no | `None` |
| `property` | no | `None` |
| `reservation` | no | `None` |
| `trigger_area` | no | `'Reservation'` |

### `kamra.api.set_guest_blacklist`

**POST**

Blacklist a guest, or lift it. Hotel Admin only; a reason is required
either way and lands in the activity log with the before/after.

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |
| `blacklisted` | yes |  |
| `reason` | yes |  |

### `kamra.api.merge_guests`

**GET/POST**

Merge a duplicate profile into the surviving one: every linked
document is repointed, missing contact fields are copied over, and
the duplicate is deleted. Money is untouched - folios keep their
lines and totals.

| Param | Required | Default |
| --- | --- | --- |
| `source` | yes |  |
| `target` | yes |  |

### `kamra.api.anonymize_guest`

**GET/POST**

Permanently anonymize a guest under the right to erasure (DPDP s.12).
Stays and bills remain available for accounting.

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |

### `kamra.api.guest_journey`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

One guest's full story: profile, stats, chronological timeline.
This is the CRM detail view - and the context an AI concierge loads
before speaking to a returning guest.

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |

### `kamra.api.my_properties`

**GET/POST**

List the properties the current user can access under their User Permissions.

### `kamra.api.front_desk_snapshot`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Maximus Assistant`, `Finance`, `Revenue Manager`

Everything the front desk needs for one day, in one call.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |
| `date` | no | `None` |

### `kamra.api.find_reservations`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`, `Finance`, `Revenue Manager`

Search reservations by guest name, room number, or reference - optionally
filtered by status. The way to resolve a room number or a name to an actual
reservation before acting on it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `query` | no | `None` |
| `status` | no | `None` |
| `limit` | no | `20` |

### `kamra.api.find_invoices`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Maximus Assistant`

Resolve an invoice number (or partial) to its folio and stay, so the
command palette can jump straight from 'INV-KDP-26-00042' to the bill.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `query` | no | `None` |
| `limit` | no | `8` |

### `kamra.api.stay_instructions`

**GET/POST** · roles: `Front Desk`, `Housekeeping`, `Housekeeping Supervisor`, `Night Auditor`, `Finance`, `F&B Manager`, `Maximus Assistant`

The special instructions / dated traces on a stay (a VIP amenity, a 6am
wake-up, a no-feather pillow) - each for one department, Scheduled / Open /
Overdue until someone marks it Done.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.add_stay_instruction`

**POST** · roles: `Front Desk`, `Housekeeping Supervisor`, `Night Auditor`, `Finance`, `F&B Manager`, `Maximus Assistant`

Add an instruction / dated trace to a stay for one department. Written
as its own child row so it never re-saves (and re-validates) the whole booking.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `department` | yes |  |
| `instruction` | yes |  |
| `trace_date` | no | `None` |
| `trace_time` | no | `None` |

### `kamra.api.set_stay_instruction_status`

**POST** · roles: `Front Desk`, `Housekeeping`, `Housekeeping Supervisor`, `Night Auditor`, `Finance`, `F&B Manager`, `Maximus Assistant`

Mark one instruction / trace Done (stamping who and when and closing any
linked ToDo), or reopen it.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `row` | yes |  |
| `status` | yes |  |
| `note` | no | `None` |

### `kamra.api.reservation_detail`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Maximus Assistant`, `Finance`, `Revenue Manager`

Everything about one booking in a single call - stay, money, guest,
booker and the actions currently available. Powers the reservation drawer.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.upload_id_document`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Capture the guest's ID at the counter, when they never uploaded one.

Same storage as the guest path, different gate: there the token proves
ownership, here @require_roles does. This exists so that "never block
check-in" has somewhere to go - the desk flags a missing document, then
fixes it in the same breath instead of turning the guest away.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `data` | yes |  |

### `kamra.api.id_document_image`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

The ID scan as a data URL, for the desk to eyeball.

Why not just point an &lt;img> at the /private/files/ URL: the platform would
authorise that through File.has_permission -> the Reservation's own
doctype permissions. On a site whose Custom DocPerm rows omit Front Desk
(as ours do - any custom perm on a doctype REPLACES all its standard
perms), that check says no, and the desk gets a broken image while a
Hotel Admin sees it. Maximus's authorization has always lived on the
endpoint rather than the doctype (see authz.py), so the image is served
the same way as everything else here: one gate, one rule, works for
every role the app actually grants.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.verify_precheckin`

**POST** · roles: `Front Desk`, `Maximus Assistant`

The desk has held the document against the human and agrees.

This is the write that finally makes precheckin_status="Verified" real -
the enum has existed since pre-arrival check-in shipped and no code path
ever set it. precheckin_submit already refuses to touch a Verified
booking, so the guest is locked out of rewriting a checked card the
moment this lands; that guard was clearly written for this.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.checkin_context`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Maximus Assistant`

Everything the check-in flow needs in one round trip: how complete
the guest's registration is, the assigned room - or the allocator's
suggestion plus every room the desk may hand over instead.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.check_in`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Maximus Assistant`

Check the guest in: the last step of the guided check-in.

Hard gate: a room must be assigned (or passed here), the arrival date
must be on or before the property's open business date (KMR-CHK-002),
and under Require ready the room must be ready or approved by a
supervisor with their PIN and a reason (KMR-CHK-001 / KMR-CHK-003).
Soft-required steps (ID, deposit, registration card, …) may still be
open  -  the desk is warned and finishes them later.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `room` | no | `None` |
| `waive_early_checkin_reason` | no | `None` |
| `supervisor_user` | no | `None` |
| `dirty_room_reason` | no | `None` |
| `dirty_room_supervisor_user` | no | `None` |
| `pin_secret` | no |  |
| `dirty_room_pin_secret` | yes |  |
| `dirty_room_supervisor_pin` | yes |  |

### `kamra.api.walk_in`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Walk-in in one step: book, register the ID, check into the chosen
room and take the money - the counter flow that used to be four screens.

defer_check_in=1 books, assigns the room and takes the money (as an
advance) but leaves the stay Confirmed, so the desk finishes it in the
guided check-in. Without it, check_in runs now (room is enough; other
soft-required steps stay as backfill). The walk-in records the steps it
does itself (room, who pays, the ID when given).

It is the same writers chained (create_booking → check_in →
add_folio_payment), inside one request, so it is all-or-nothing: a
refused PIN or a room that just sold rolls the booking back too.
Before 06:00 property time, yesterday is the arrival date if it is still
open. Otherwise arrival is on the property's current calendar date.

An OTA guest who books and arrives the same day is a walk-in booked
via that site: booked_via / ota_ref / ota_total / ota_commission_pct
work as in create_booking (the stay's source is then OTA). night_prices
books nights at the desk's own prices, and discount_type /
discount_value / discount_reason / night_discounts give the desk's
discount (supervisor_user + supervisor_pin above the desk's limit), as in
create_booking - priced before the money is taken.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `room` | yes |  |
| `check_out_date` | yes |  |
| `guest_name` | yes |  |
| `phone` | no | `None` |
| `guest` | no | `None` |
| `adults` | no | `2` |
| `children` | no | `0` |
| `meal_plan` | no | `None` |
| `voucher_code` | no | `None` |
| `company` | no | `None` |
| `id_type` | no | `None` |
| `rate_plan` | no | `None` |
| `id_number` | no | `None` |
| `nationality` | no | `None` |
| `payment_mode` | no | `None` |
| `payment_amount` | no | `0` |
| `payment_reference` | no | `None` |
| `pin` | no | `None` |
| `idempotency_key` | no | `None` |
| `check_in_time` | no | `None` |
| `check_out_time` | no | `None` |
| `blacklist_override_reason` | no | `None` |
| `credit_override_reason` | no | `None` |
| `defer_check_in` | no | `0` |
| `booked_via` | no | `None` |
| `ota_ref` | no | `None` |
| `ota_total` | no | `0` |
| `ota_commission_pct` | no | `None` |
| `currency` | no | `None` |
| `quote_id` | no | `None` |
| `night_prices` | no | `None` |
| `extra_beds` | no | `0` |
| `discount_type` | no | `None` |
| `discount_value` | no | `0` |
| `discount_currency` | no | `None` |
| `discount_reason` | no | `None` |
| `night_discounts` | no | `None` |
| `fixed_rate` | no | `0` |
| `supervisor_pin` | no | `None` |
| `supervisor_user` | no | `None` |
| `discount_note` | no | `None` |
| `comp_supervisor_user` | no | `None` |
| `comp_supervisor_pin` | no | `None` |
| `travel_agent` | no | `None` |
| `restriction_override_reason` | no | `None` |
| `restriction_supervisor_user` | no | `None` |
| `restriction_supervisor_pin` | no | `None` |
| `restriction_override_violations` | no | `None` |
| `staff_beneficiary` | no | `None` |
| `check_in_date` | no | `None` |
| `fixed_rate_amount` | no | `None` |
| `fixed_rate_currency` | no | `None` |
| `fixed_rate_basis` | no | `None` |
| `fixed_rate_reason_code` | no | `None` |
| `fixed_rate_note` | no | `None` |
| `salutation` | no | `None` |
| `dirty_room_reason` | no | `None` |
| `dirty_room_supervisor_user` | no | `None` |
| `dirty_room_supervisor_pin` | no | `None` |

### `kamra.api.upload_occupant_id`

**POST** · roles: `Front Desk`, `Maximus Assistant`

ID document (kind "id") or face photo (kind "photo") for one
occupant on the stay register. Same security pipeline as every ID
image: decoded, re-encoded through PIL (the sanitisation boundary),
stored private, attached to the reservation so checkout retention
rules find it. Checkout discards the ID, never the photo.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `row` | yes |  |
| `image` | yes |  |
| `kind` | no | `'id'` |

### `kamra.api.upload_guest_document`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Replace the private document shown on the registration card. A card
can display a stay-specific scan or fall back to the guest profile.

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |
| `kind` | yes |  |
| `image` | yes |  |
| `reservation` | no | `None` |

### `kamra.api.cancellation_preview`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

What cancelling right now would cost - shown before confirming.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.cancel_reservation`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Cancel a booking, applying the property's cancellation policy:
free outside the window, else the configured fee lands on the folio.
Issues a cancellation number the guest can hold on to. Pass
waive_fee=1 to cancel graciously (logged).

The cancellation is recorded in the action log.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | no | `'Guest request'` |
| `note` | no | `None` |
| `waive_fee` | no | `0` |
| `agent` | no | `None` |
| `issue_credit_note` | no | `0` |

### `kamra.api.walk_reservation`

**POST** · roles: `Front Desk`, `Hotel Admin`

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `relocated_property` | yes |  |
| `reason` | yes |  |
| `cost` | no | `'0'` |
| `recovery_reference` | no | `''` |
| `confirm_protected` | no | `0` |

### `kamra.api.cancellation_letter`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Everything the printable cancellation confirmation needs.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.checkout_context`

**GET/POST** · roles: `Front Desk`, `Finance`, `Night Auditor`, `Maximus Assistant`

Everything the guided check-out needs in one round trip, without
changing anything: each folio with its lines and invoice, as it will
stand once check-out posts the remaining nights (worked out inside a
savepoint that is always rolled back), bills not on the folio yet (open
restaurant orders, laundry), a late check-out, what the guest owes
(`collect`) or is owed (`refunds`: a held security deposit first, through
its own refund path), what moves to the city ledger and its credit
check, whether a cashier PIN and an open till are needed, every refusal
check-out would give (`blockers`, each tied to its step) and the
property's check-out SOP. The amounts shown here are the amounts
checked when the guest leaves.
Safe to call again and again: opening the sheet writes nothing.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `capability_contract` | no | `0` |

### `kamra.api.reverse_check_in`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Undo a check-in made by mistake (wrong guest, wrong room), on the
arrival's business date and before anything is posted, open or paid.
The stay goes back to Confirmed (arrival) with its room; the room is
released and marked Dirty so housekeeping inspects it before it is sold
again. From there the desk checks the guest in again or cancels the
booking. An agent acts for a Front Desk, Finance or Hotel Admin user,
never passes a cashier PIN and is refused where the property requires
one; the user it acts for is the logged actor.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | yes |  |
| `pin` | no | `None` |

### `kamra.api.reinstate_checkout`

**POST** · roles: `Front Desk`, `Finance`

Undo a checkout made by mistake, the same business day: before the
night audit runs. Each bill closed at checkout has its invoice
cancelled the auditable way (the number goes to the Cancelled Invoice
register; where the country needs it, a credit note is issued), a
company bill comes back off the company's account, and the guest is
in house again in the same room. Refused once the night audit has run,
when someone else is in the room, or when the company has paid.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | yes |  |
| `pin` | no | `None` |

### `kamra.api.check_out`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Maximus Assistant`

Check a guest out. What the company pays moves to the city ledger,
after the property's credit control: a warning comes back in
`credit_warnings`; a block refuses (CREDIT_BLOCKED) unless Finance or a
Hotel Admin passes `credit_override_reason` (logged). Agents can't
override.

Leaving before the booked date: pass `early_reason` and the stay is
first shortened to today with the property's early-departure charge
(early_departure, below). Without it, a property whose charge is not
"All Nights" refuses, so unused nights are never billed by accident;
under "All Nights" every booked night is billed as before.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `credit_override_reason` | no | `None` |
| `early_reason` | no | `None` |
| `early_fee` | no | `None` |
| `alert_override_reason` | no | `None` |
| `pin` | no | `None` |
| `confirm_reversal` | no | `None` |

### `kamra.api.early_departure`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

A guest in house is leaving before the booked date: shorten the stay
to today through the amend path (availability, channel manager, unused
advance-billed night reversals and price follow), post the property's
early-departure charge for the unused nights (None / One Night / All
Nights) and log the reason. Then settle and check out as usual. `fee`
other than the property's policy needs Finance or a Hotel Admin.
checkout_context shows the plan (`early_departure`) before anything
changes.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | yes |  |
| `fee` | no | `None` |
| `pin` | no | `None` |
| `confirm_reversal` | no | `None` |

### `kamra.api.set_housekeeping_status`

**POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Change a room's housekeeping status - role, property and DocPerm
checked (#99): an attendant can mark Clean / Dirty / Pickup, only a
supervisor can pass a room or take it out of service / out of order,
nobody can touch a room of a property they aren't assigned to, and
removing Write on Room in the role permissions actually removes the ability.

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `status` | yes |  |
| `reason` | no | `None` |
| `until_date` | no | `None` |

### `kamra.api.room_board`

**GET/POST** · roles: `Housekeeping`, `Front Desk`, `Maximus Assistant`

Every room at a glance for the housekeeping supervisor: status,
occupancy, who is in it, and its open task - the board the desk has,
inside the Housekeeping module (#99).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.availability_calendar`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Per room-type, per date: rooms available and the 2-adult quoted default-plan rate.
Powers the calendar view and, later, the agent's availability tool.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `start_date` | no | `None` |
| `days` | no | `14` |

### `kamra.api.tape_chart`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Rooms × dates grid with reservation bars - the front desk's home.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `start_date` | no | `None` |
| `days` | no | `14` |

### `kamra.api.send_precheckin_link`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Rotate and send the guest's self check-in link. Sends
over a connected channel when there is one; otherwise returns the link for
the desk to share. Marks when it went out so the arrivals board can show it;
a link nobody was sent is not marked.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `channel` | no | `'WhatsApp'` |

### `kamra.api.set_stay_times`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Set the planned arrival (ETA) and departure (ETD) times for any stay.
These drive the hotel-position view on the tape chart: back-to-back
rooms conflict when the incoming guest lands before the outgoing one
leaves, and the day's arrival flow is planned around them.

On a day-use stay the times also re-price an hourly or block rate plan
(same write path as booking  -  Reservation.save → apply_pricing).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `eta` | no | `None` |
| `etd` | no | `None` |

### `kamra.api.set_day_use_times`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Set planned check-in/out times for a day-use booking (drives the hourly
tape view).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `from_time` | yes |  |
| `to_time` | yes |  |

### `kamra.api.position_briefing`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

The GM / front-desk position briefing - what Maximus Assistant reads out
at the morning meeting: today's occupancy against the overbooking
ceiling, arrivals with ETAs, departures with ETDs and balances,
back-to-back conflicts, the demand tier pricing is applying, and a
7-day outlook.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |

### `kamra.api.hurdle_rates`

**GET/POST**

The demand tiers: at each occupancy threshold, the premium applied
and the minimum sell rate enforced. A row with a room type applies to
that type only and beats the property-wide row at the same threshold.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.save_hurdle_rate`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `occupancy_from` | yes |  |
| `premium_pct` | no | `0` |
| `min_rate` | no | `0` |
| `room_type` | no | `None` |
| `name` | no | `None` |

### `kamra.api.delete_hurdle_rate`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.api.tape_chart_hourly`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Single-day, rooms x hours. Day-use bookings sit at their planned times;
an overnight stay covering this day shows as a full-width occupied band.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |

### `kamra.api.venue_calendar`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Venues × dates with their bookings - the banquet/function diary. Shows
each venue's schedule so you can see availability and spot conflicts.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `start_date` | no | `None` |
| `days` | no | `14` |

### `kamra.api.move_room`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Move into a ready room using the booked rate or a server-priced rate.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `new_room` | yes |  |
| `upgrade_type` | no | `'None'` |
| `reason` | no | `None` |
| `confirm_price` | no | `0` |
| `supervisor_user` | no | `None` |
| `swap_reservation` | no | `None` |
| `pin_secret` | no |  |

### `kamra.api.move_reservation`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Room move / upgrade - mid-stay or before arrival. Overlap guard re-runs.
One writer for the tape chart, the reservation drawer and the GRC (#113).

The new room may be a DIFFERENT room type (e.g. Standard -> Suite): the
reservation's room type follows the room it moves into, so upgrades and
downgrades are allowed. If the booking auto-prices, the new type's rate
is quoted and locked - shown first by room_move_preview, and refused
unless confirm_price=1 when it changes the bill. A same-type move keeps
the locked nightly rates; a manually-priced booking keeps its amount.

rate_mode: "destination" (the new type's rate, above), "source" (keep
what the guest pays now) or "custom" (agreed_rate per night; Revenue
Manager / admins only). A discounted stay re-priced for its new room type
takes the discount rules again (supervisor_user + pin_secret sign it
off when it needs one).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `new_room` | yes |  |
| `reason` | no | `None` |
| `confirm_price` | no | `0` |
| `rate_mode` | no | `'destination'` |
| `agreed_rate` | no | `None` |
| `supervisor_user` | no | `None` |
| `upgrade_type` | no | `None` |
| `pin_secret` | no |  |

### `kamra.api.rate_override_preview`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

What an agreed nightly rate would do to this stay before the desk
confirms it: the new nightly rates and total, the cut against what the
guest pays now, the property's limit for the front desk and whether a
supervisor has to sign it off. Nothing is written.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `agreed_rate` | yes |  |
| `override_currency` | no | `None` |
| `charged_nights` | no | `None` |

### `kamra.api.set_agreed_rate`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Agree a different nightly rate for one stay, in place: the guest keeps
their room, only this stay's nightly rates change (locked as usual, so
the folio and check-out bill it). The rate card - room type, season,
tariff - is never touched. Nights already charged follow the property's
rate-change policy.

reason_code is a Rate Change reason (RATE-PROMO, RATE-MGR, ...).
Revenue Manager / Hotel Admin set any positive rate. The front desk may
raise within desk_rate_raise_limit_pct, or above it with a distinct Revenue Manager / Hotel Admin PIN,
and lower it by up to rate_override_limit_pct (Finance settings);
a bigger cut, or a reason code that requires a supervisor, is signed
off by a Hotel Admin or Finance user with their PIN (supervisor + pin).
An AI agent may only apply a cut within the front desk's limit, for a
signed-in Front Desk / Revenue Manager / Hotel Admin; anything that
needs a supervisor (and any supervisor + pin it passes) is refused, for
a manager to approve on the hotel screen.
Call rate_override_preview first and pass confirm_price=1. Posting a
charged-night difference also requires the preview's expected_modified or
a stable idempotency_key for this submission.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `agreed_rate` | yes |  |
| `reason_code` | yes |  |
| `reason` | no | `''` |
| `confirm_price` | no | `0` |
| `supervisor` | no | `None` |
| `override_currency` | no | `None` |
| `charged_nights` | no | `None` |
| `supervisor_user` | no | `None` |
| `expected_modified` | no | `None` |
| `idempotency_key` | no | `None` |
| `pin_secret` | yes |  |
| `pin` | yes |  |
| `supervisor_pin` | no |  |

### `kamra.api.discount_preview`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

What a discount would do to this stay before the desk confirms it
(Stay Details / Daily Details): base, discount and net per night and in
total, the effective %, the front desk's limit and whether a supervisor
signs it off. Nothing is written.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `discount_type` | no | `None` |
| `discount_value` | no | `0` |
| `reason_code` | no | `None` |
| `night_discounts` | no | `None` |
| `fixed_rate` | no | `0` |
| `discount_currency` | no | `None` |

### `kamra.api.set_reservation_discount`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Give (or change, or clear) a confirmed or in-house stay's discount: a
% OR an amount off each night still to come, or Daily Details nights of
their own (night_discounts). The base rate, the agreed rate and the
contract snapshot stay as booked; each night locks its base, discount
and net and the folio bills the net. Nights already on the folio keep
what they hold (a folio allowance covers those). The rules are
discount_governance's; a supervisor signs off with supervisor_user +
supervisor_pin. Call discount_preview first; confirm_price=0 refuses a
change in the total until it is confirmed. discount_note is the desk's
optional free text beside the reason code; it goes on the audit row.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `discount_type` | no | `None` |
| `discount_value` | no | `0` |
| `reason_code` | no | `None` |
| `night_discounts` | no | `None` |
| `fixed_rate` | no | `0` |
| `supervisor_pin` | no | `None` |
| `supervisor_user` | no | `None` |
| `confirm_price` | no | `1` |
| `discount_note` | no | `None` |
| `discount_currency` | no | `None` |

### `kamra.api.reservation_changes`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`, `Finance`, `Revenue Manager`

The reservation's Changes Log, newest first: every save the platform
recorded on it (its Version rows: the fields in CHANGE_LOG_FIELDS and
each night's rate, before and after) and every governed action (the
audit rows: who, why, each night before and after, and who signed it
off). Read only.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.room_move_preview`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

What a move would do to the bill before the desk confirms it: a
same-type swap keeps the price (and the locked nightly rates); an
upgrade / downgrade on an auto-priced booking is re-quoted at the new
type's rate by the pricing engine, and move_reservation then needs
confirm_price=1.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `new_room` | yes |  |
| `rate_mode` | no | `'destination'` |
| `agreed_rate` | no | `None` |
| `upgrade_type` | no | `None` |

### `kamra.api.movable_rooms`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Every room the booking could move into - across ALL room types, so the
front desk can upgrade (Standard -> Suite) as well as swap same-type. Each
room is flagged free/occupied for the dates and carries its type name; the
booking's current type is listed first.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `check_in_date` | no | `None` |
| `check_out_date` | no | `None` |

### `kamra.api.amend_stay_preview`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

What new dates (or a new party: adults, children) would do to the
bill, before anything changes: the current and new totals and the new
nightly rates, priced by the engine from today's rules. amend_stay needs
confirm_price=1 when the total changes. For a stay in house,
`charged_nights` says what the property's rate-change policy does to
nights already on the folio: kept at their charged rate (kept_difference
is what the desk may give back as an allowance) or credited
(credit_total, posted by Maximus). A discounted stay also gets the
discount rules the amendment will run (discount_governance,
needs_supervisor and who can sign it off: supervisors). A new rate_plan
gets comp_governance: a Complimentary or House Use plan's sign-off.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `adults` | no | `None` |
| `children` | no | `None` |
| `rate_plan` | no | `None` |

### `kamra.api.amend_stay`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Extend / shorten a stay; the overlap guard validates the new window.

An auto-priced stay is re-quoted for its new dates and its nightly
rates re-locked. That changes what the guest pays, so call
amend_stay_preview first, show the new price, and pass confirm_price=1;
without it a change in the total is refused. A manually-priced stay
keeps its amount. Nights already charged are never re-priced in place:
the property's rate-change policy keeps them or credits them
(Reservation.hold_charged_nights).

If advance-billed nights fall outside the new dates, amend_stay_preview
returns `billed_nights` with the exact credit and confirmation `token`;
pass `confirm_reversal` (that token, plus `pin` where the property
requires a cashier PIN) so those unused nights are reversed atomically
with the date change.

A discounted stay's new nights take its discount and the discount rules
again (discount_governance): a cut over the desk's limit or under the
rate floor is signed off with supervisor_user + supervisor_pin.

adults / children change the party the same way (the governed party
change): the room is re-priced for it - unless the stay holds a fixed
rate, which keeps its room rate (OPERA) - and the discount rules run
again, with the same sign-off.

rate_plan moves the stay to another plan (OPERA Stay Details), re-priced
the same way. A Complimentary or House Use plan is signed off with
supervisor_user + supervisor_pin when that manager can approve it, else
with comp_supervisor_user + comp_supervisor_pin (comp_rate_governance).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `confirm_price` | no | `0` |
| `supervisor_user` | no | `None` |
| `supervisor_pin` | no | `None` |
| `adults` | no | `None` |
| `children` | no | `None` |
| `rate_plan` | no | `None` |
| `comp_supervisor_user` | no | `None` |
| `comp_supervisor_pin` | no | `None` |
| `restriction_override_reason` | no | `None` |
| `restriction_supervisor_user` | no | `None` |
| `restriction_supervisor_pin` | no | `None` |
| `restriction_override_violations` | no | `None` |
| `staff_beneficiary` | no | `None` |
| `confirm_reversal` | no | `None` |
| `pin` | no | `None` |
| `reversal_supervisor_user` | no | `None` |
| `reversal_supervisor_pin` | no | `None` |
| `reversal_reason` | no | `None` |

### `kamra.api.correct_charged_nights`

**POST** · roles: `Finance`, `Hotel Admin`

Correct the rate of nights already charged, for a hotel that fixed a
wrong tariff: each charged night whose rate differs from today's quote
is reversed and posted again at that rate (both lines dated the business
date, the night named in the description, each taxed at its own rate);
nights still to come take the rate directly. Posted lines are never
edited. Only when the property's rate-change policy is Correct
back-dated rates; needs a reason and, when policy requires it, the PIN of the
Finance / Hotel Admin approver (supervisor, default the caller). On a
discounted stay the re-quote takes the discount rules again, and that
approver signs them off too - a person other than the caller (an
over-limit cut by a Finance user, any night at no charge). dry_run=1
lists the nights without changing anything. Not an agent tool.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | no | `None` |
| `pin` | no | `None` |
| `supervisor` | no | `None` |
| `dry_run` | no | `0` |

### `kamra.api.set_late_arrival`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Flag (or unflag) a confirmed arrival as arriving late, optionally with
the ETA the guest gave. With the property's late-arrival protection on,
the night audit holds a flagged arrival as Due In instead of marking it
a no-show; the next audit decides.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `late_arrival` | no | `1` |
| `eta` | no | `None` |

### `kamra.api.booking_options`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Everything the booking form needs to render its dropdowns.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.get_quote`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Price a stay. With a company and no rate plan, the company's
negotiated plan applies - the same plan create_booking stores.
check_in_time / check_out_time price an hourly or block day-use plan.

night_prices ([{date, price}], a Revenue Manager / Hotel Admin only)
prices those nights at the typed figure - tax included when the
property's rates include tax - and the rest at the rate card. A voucher,
rate plan, long-stay discount or holiday package with typed nights is
refused.

discount_type / discount_value / discount_reason / night_discounts
price the desk's discount the way create_booking will, and
discount_governance says what booking it takes (the effective %, the
front desk's limit, whether a supervisor signs it off). A quote never
checks a PIN: supervisor_user / supervisor_pin are accepted so a booking
screen can send one payload, and ignored.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `adults` | no | `2` |
| `children` | no | `0` |
| `meal_plan` | no | `None` |
| `rate_plan` | no | `None` |
| `voucher_code` | no | `None` |
| `over_capacity_charge` | no | `0` |
| `pets` | no | `0` |
| `company` | no | `None` |
| `check_in_time` | no | `None` |
| `check_out_time` | no | `None` |
| `night_prices` | no | `None` |
| `extra_beds` | no | `0` |
| `discount_type` | no | `None` |
| `discount_value` | no | `0` |
| `discount_currency` | no | `None` |
| `discount_reason` | no | `None` |
| `night_discounts` | no | `None` |
| `fixed_rate` | no | `0` |
| `supervisor_pin` | no | `None` |
| `supervisor_user` | no | `None` |
| `travel_agent` | no | `None` |
| `group_booking` | no | `None` |
| `reservation` | no | `None` |
| `staff_beneficiary` | no | `None` |
| `fixed_rate_amount` | no | `None` |
| `fixed_rate_currency` | no | `None` |
| `fixed_rate_basis` | no | `None` |
| `fixed_rate_reason_code` | no | `None` |

### `kamra.api.create_booking`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

One-call booking: attach to an existing guest profile when given,
else reuse a profile whose phone and full name both match (a
blacklisted phone always resolves to its profile) / create one.
Optional auto room assignment,
voucher applied, price computed by the engine.

waitlist=1 parks the stay with no room and status Waitlist - for dates
that are sold out or restricted; promote it later when a room frees.

status / idempotency_key / hold_expires_on support Instant public booking
(ADR-006 / ADR-007). Desk callers leave them unset → Confirmed.

Day use: check_out_date == check_in_date books a same-day stay, priced
by the quote engine (one billable date). check_in_time / check_out_time
(HH:MM) are its slot - they place it on the hourly tape and tell
housekeeping when the room turns; on an overnight stay they are the
ETA / ETD.

A stay billed to a company on credit runs the property's credit check
for its amount. The response includes any warning in `credit_warning`;
a block refuses (CREDIT_BLOCKED) unless Finance or a Hotel Admin passes
`credit_override_reason`, which is logged. Agents can't override.

night_prices ([{date, price}]) books those nights at the figure the desk
agreed (tax included when the property's rates include tax) and the rest
at the rate card; the booking is then priced by hand (auto_price off),
each typed night is locked in night_rates and logged. Only a Revenue
Manager or Hotel Admin may; a voucher, rate plan, company plan, OTA
total or group block rate with typed nights is refused.

discount_type (Percent / Amount) + discount_value + discount_reason give
the stay a desk discount off each night's room rate, on any rate plan
that allows one (discount_eligible) - night_discounts sets Daily Details
nights of their own. The rules are discount_governance's (the desk's
limit; supervisor_user + supervisor_pin above it; fixed_rate is a Revenue
Manager's / Hotel Admin's override of a plan that is not discountable).
discount_note is the desk's optional free text beside the reason; it goes
on the discount's audit row. Leaving them out books exactly as before.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `guest_name` | yes |  |
| `phone` | no | `None` |
| `adults` | no | `2` |
| `children` | no | `0` |
| `meal_plan` | no | `None` |
| `rate_plan` | no | `None` |
| `voucher_code` | no | `None` |
| `booking_type` | no | `'Individual'` |
| `company` | no | `None` |
| `group_booking` | no | `None` |
| `source` | no | `'Manual'` |
| `assign_room` | no | `1` |
| `travel_agent` | no | `None` |
| `booked_by_name` | no | `None` |
| `booked_by_phone` | no | `None` |
| `booker_relation` | no | `None` |
| `contact_preference` | no | `None` |
| `guest` | no | `None` |
| `waitlist` | no | `0` |
| `addons` | no | `None` |
| `guest_category` | no | `None` |
| `stay_details` | no | `None` |
| `instructions` | no | `None` |
| `room` | no | `None` |
| `status` | no | `None` |
| `idempotency_key` | no | `None` |
| `hold_expires_on` | no | `None` |
| `over_capacity_reason` | no | `None` |
| `over_capacity_guests` | no | `0` |
| `over_capacity_charge` | no | `0` |
| `check_in_time` | no | `None` |
| `check_out_time` | no | `None` |
| `blacklist_override_reason` | no | `None` |
| `pets` | no | `0` |
| `credit_override_reason` | no | `None` |
| `booked_via` | no | `None` |
| `ota_ref` | no | `None` |
| `ota_total` | no | `0` |
| `ota_commission_pct` | no | `None` |
| `marketing_consent` | no | `0` |
| `market_segment` | no | `None` |
| `night_prices` | no | `None` |
| `discount_type` | no | `None` |
| `discount_value` | no | `0` |
| `discount_currency` | no | `None` |
| `discount_reason` | no | `None` |
| `night_discounts` | no | `None` |
| `fixed_rate` | no | `0` |
| `supervisor_pin` | no | `None` |
| `supervisor_user` | no | `None` |
| `discount_note` | no | `None` |
| `comp_supervisor_user` | no | `None` |
| `comp_supervisor_pin` | no | `None` |
| `sellable_unit` | no | `None` |
| `restriction_override_reason` | no | `None` |
| `restriction_supervisor_user` | no | `None` |
| `restriction_supervisor_pin` | no | `None` |
| `restriction_override_violations` | no | `None` |
| `staff_beneficiary` | no | `None` |
| `fixed_rate_amount` | no | `None` |
| `fixed_rate_currency` | no | `None` |
| `fixed_rate_basis` | no | `None` |
| `fixed_rate_reason_code` | no | `None` |
| `fixed_rate_note` | no | `None` |
| `salutation` | no | `None` |

### `kamra.api.waitlist`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`, `Revenue Manager`

All waitlisted stays for the property, by arrival date.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.promote_waitlist`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Promote a waitlisted stay to Confirmed when a room is free for its
dates. Assigns the first free room; the overlap guard validates it.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.waitlist_ready`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Waitlisted stays that CAN now be accommodated - a room is free for
their dates. This is the signal the voice/WhatsApp agent watches so it
can proactively reach the guest the moment a room opens.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.create_group_booking`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Create a Group Booking plus one reservation per requested room.
`rooms` = [{"room_type": &lt;name>, "count": 2, "room": &lt;optional>,
"guest_name": &lt;optional>, "night_prices": &lt;optional>}, ...] (JSON string
ok). A row's `night_prices` ([{date, price}], as in create_booking) price
that row's rooms night by night; every row keeps its own. A room can
override the group rate plan, fixed-rate reason and note. A fixed rate uses
only its own room’s supervisor and PIN.
Reservations default to Confirmed. Held reservations use an Open group header
when every room is held.

`master_index` picks the main room (the index of the room as expanded
by count, default the first): its guest pays what `master_pays` covers
(a key of folio.COMPANY_BILLING_DEFAULTS, default "Room only") for every
room on one group bill. If that room could not be booked, the next one
made is the main room. Pass neither to keep a plain group.

Booked via an OTA (see create_booking): every room carries the site and
the one OTA reference, and the sold total (`ota_total`, tax included) is
split across the rooms in proportion to their rate-card prices, each
room locked to its share.

A Complimentary or House Use plan is signed off once for every room:
comp_supervisor_user + comp_supervisor_pin (create_booking).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `group_name` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `rooms` | yes |  |
| `guest_name` | yes |  |
| `phone` | no | `None` |
| `company` | no | `None` |
| `meal_plan` | no | `None` |
| `rate_plan` | no | `None` |
| `booked_via` | no | `None` |
| `ota_ref` | no | `None` |
| `ota_total` | no | `0` |
| `ota_commission_pct` | no | `None` |
| `group_type` | no | `None` |
| `booking_type` | no | `None` |
| `master_index` | no | `None` |
| `master_pays` | no | `None` |
| `comp_supervisor_user` | no | `None` |
| `comp_supervisor_pin` | no | `None` |
| `travel_agent` | no | `None` |
| `fixed_rate_reason_code` | no | `None` |
| `fixed_rate_note` | no | `None` |
| `salutation` | no | `None` |
| `supervisor_pin` | no | `None` |
| `supervisor` | no | `None` |
| `status` | no | `None` |
| `discount_type` | no | `None` |
| `discount_value` | no | `None` |
| `discount_reason` | no | `None` |
| `discount_currency` | no | `None` |
| `discount_note` | no | `None` |
| `night_discounts` | no | `None` |

### `kamra.api.rooming_list_template`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Hotel Admin`

An Excel rooming list for the group booking screen to paste or
upload: Name, Phone, Room type (a dropdown of this property's room
types) and Other guests, with a sheet explaining how to fill it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.create_group_with_rooming_list`

**POST** · roles: `Front Desk`, `Maximus Assistant`

The desk's group flow: group -> room blocks -> rooming list ->
reservations. A Confirmed group holds `blocks` ([{room_type,
rooms_blocked, block_rate, nightly_counts}]) off sale - nightly_counts
({"YYYY-MM-DD": rooms}) when the number differs night to night, and
block_rate the negotiated rate its rooms are billed. Each `guests` row
({room_type, guest_name, phone, others, check_in_date, check_out_date})
is booked now against that hold, on the group's dates or its own nights
inside them. Blocked rooms with no guest stay held until the cutoff.

`master_index` is the guests row whose room pays `master_pays` for the
group (omit both, or pass `company`, for a company-paid group).
`quotation_only` saves an Open group (a proposal): nothing is held or
booked until the block is confirmed. Everything is checked before the
group is made, so a refusal leaves nothing behind.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `group_name` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `blocks` | yes |  |
| `guests` | no | `None` |
| `phone` | no | `None` |
| `company` | no | `None` |
| `group_type` | no | `None` |
| `cutoff_date` | no | `None` |
| `master_index` | no | `None` |
| `master_pays` | no | `None` |
| `attrition_pct` | no | `0` |
| `deposit_due` | no | `0` |
| `quotation_only` | no | `0` |
| `rate_plan` | no | `None` |
| `comp_supervisor_user` | no | `None` |
| `comp_supervisor_pin` | no | `None` |

### `kamra.api.inventory_availability`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`, `Revenue Manager`, `Hotel Admin`

Sellable Unit availability (ADR-003). Prefer this over ad-hoc room SQL.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `room_type` | no | `None` |
| `siu` | no | `None` |
| `include_reasons` | no | `0` |

### `kamra.api.available_rooms`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Rooms of a type with no overlapping live reservation - the same
logic the double-booking guard enforces, exposed as a query. Confirmed
group blocks hold their unsold rooms out of general sale; pass the
group to book against its own block.

A stay may start on another's departure date, so a room whose guest
departs today is "free" for a booking. Pass ready_now=1 when the guest
is being put in the room now (check-in, walk-in, allocation for today):
a room whose occupant is still Checked In is then left out until they
check out - the same rule Reservation.validate_room_vacant enforces.

Pass for_assignment=1 (implied by ready_now=1) when picking a specific
physical room to assign: Out of Service rooms are excluded from room
assignment while remaining in room-type sellable capacity (for_assignment=0).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `group_booking` | no | `None` |
| `ready_now` | no | `0` |
| `for_assignment` | no | `0` |

### `kamra.api.room_blocks`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Rooms held out of sale (house use, VIP, maintenance).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `active_only` | no | `1` |

### `kamra.api.create_room_block`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Hold a room out of sale for a date range. Refused if the room is
already booked in that window (move the guest first).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room` | yes |  |
| `from_date` | yes |  |
| `to_date` | yes |  |
| `reason` | no | `'House Use'` |
| `note` | no | `None` |

### `kamra.api.release_room_block`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Free a held room before its end date (the room returns to sale).

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.api.cashier_pin_status`

**GET/POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `Revenue Manager`, `Housekeeping`, `F&B Manager`

Does this property demand a PIN on money actions, and does the
signed-in user have one set yet? Includes unlock / lockout state.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |

### `kamra.api.my_pin_status`

**GET/POST**

Approval PIN enrollment and lock status for the signed-in user.

### `kamra.api.set_cashier_pin`

**POST**

Enroll or rotate an approval PIN using a password or a floor PIN step-up proof.

HTTP callers send `pin_secret` and an optional `current_password` in the POST body.

| Param | Required | Default |
| --- | --- | --- |
| `pin_secret` | yes |  |
| `current_password` | yes |  |

### `kamra.api.reset_cashier_pin`

**POST** · roles: `Hotel Admin`

Admin reset: wipe the user's PIN and force re-enrollment.

| Param | Required | Default |
| --- | --- | --- |
| `user` | yes |  |
| `property` | no | `None` |

### `kamra.api.verify_cashier_pin`

**POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `Revenue Manager`, `Housekeeping`, `F&B Manager`

Validate the PIN and open a 15-minute sliding unlock window.

HTTP callers send `property` and `pin_secret` in the POST body.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |
| `pin_secret` | yes |  |

### `kamra.api.group_price_preview`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

The price of a block before it is booked (New group booking).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `blocks` | yes |  |
| `company` | no | `None` |
| `rate_plan` | no | `None` |

### `kamra.api.group_quotation`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Hotel Admin`, `Maximus Assistant`

The group's quotation / proforma: the hotel, the group, its rooms per
type and night with the rate and tax, the total, the deposit asked and
the terms (cutoff, allowed shortfall, who pays). Nothing is posted.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |

### `kamra.api.booking_quotation`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Hotel Admin`

One booking's quotation / proforma: the hotel, the stay, each night's
booked rate, the totals and deposit, and the cancellation terms. The
same layout as group_quotation. Nothing is posted.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.email_booking_quotation`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Hotel Admin`

Email the booking's quotation to the booker, as a PDF, through
the site's email service: a Communication logged on the Reservation and sent
by the site's outgoing account. It goes to the address on record only
(the guest profile's email); no other recipient, cc or bcc can be given.
The mail is queued (status "Queued"); the email queue delivers it.
Refuses with QUOTE_NO_EMAIL_ACCOUNT, QUOTE_NO_RECIPIENT_EMAIL,
QUOTE_BOOKING_CLOSED, or QUOTE_RECENTLY_SENT when the same version of
the quotation went out less than a minute ago.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.api.latest_folio_proforma`

**GET/POST**

Open the most recent issued guest document without exposing the live ledger.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.api.download_proforma_pdf`

**GET/POST**

| Param | Required | Default |
| --- | --- | --- |
| `proforma` | yes |  |

### `kamra.api.email_proforma`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `proforma` | yes |  |

### `kamra.api.group_detail`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Everything Group Rooms Control needs: the block, per-type pickup,
the rooming list, the tied event and the master folio.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |

### `kamra.api.set_rooming_names`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Name the rooms of a group from the rooming list.
`names` = [{"reservation": ..., "guest_name": ..., "phone": ...}, ...].
Each named room gets its own guest profile (an existing one when the
phone matches) and its open guest folio follows. Rows left blank or
unchanged are skipped.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `names` | yes |  |

### `kamra.api.group_assign_rooms`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Give every confirmed room of the group that has no room number a
free room of its type (the picked ones, or all).

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `reservations` | no | `None` |

### `kamra.api.group_cancel`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Cancel the group's confirmed rooms (the picked ones, or all), each
under the cancellation policy. A full cancellation also closes an empty
group. A room that has stayed keeps the group open.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `reservations` | no | `None` |
| `reason` | no | `'Guest request'` |
| `waive_fee` | no | `0` |

### `kamra.api.group_amend_preview`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Read-only preview of moving a group's rooms to new dates: per-room
billed nights to credit, blocks, confirmation tokens, and group totals.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `reservations` | no | `None` |

### `kamra.api.group_amend_dates`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Move the group's rooms (the picked ones, or all) to new dates. Each
stay is re-quoted as amend_stay does, so pass confirm_price=1 once the
desk has accepted that prices may change. When rooms have advance-billed
nights outside the new dates, call group_amend_preview first and pass
`reversal_tokens` ({reservation: token}). A guest on their own nights
keeps them relative to the group's arrival, inside the new dates.

When every room moved, the group moves too: its rooms per night shift
with it, and the rooms it still holds must be free on the new dates, or
the whole change is refused.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `reservations` | no | `None` |
| `confirm_price` | no | `0` |
| `reversal_tokens` | no | `None` |
| `pin` | no | `None` |
| `reversal_supervisor_user` | no | `None` |
| `reversal_supervisor_pin` | no | `None` |
| `reversal_reason` | no | `None` |

### `kamra.api.group_check_in`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Check in a group's arrivals in one go. Rooms still unassigned get
the same suggestion the tape chart makes; then each stay goes through
check_in, the same call as a single check-in. One stay that cannot go
in (no free room) does not stop the rest. IDs, deposits and the
registration card stay open per room to finish later, as with any
check-in. `reservations` limits it to some of the group.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `reservations` | no | `None` |

### `kamra.api.save_group_blocks`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

Set the room block (list of {room_type, rooms_blocked, block_rate,
nightly_counts}) and optionally the cutoff/status, allowed shortfall %
and deposit due. Confirmed blocks hold inventory. A row sent without
nightly_counts keeps its rooms per night while its Rooms Blocked is
unchanged; a new Rooms Blocked makes every night that number.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `blocks` | yes |  |
| `cutoff_date` | no | `None` |
| `status` | no | `None` |
| `attrition_pct` | no | `None` |
| `deposit_due` | no | `None` |

### `kamra.api.pickup_group_room`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Name a guest into the block: creates a reservation on the group's
dates against its held inventory. Every call books a room (a block is
several identical rooms for one party); pass idempotency_key to make a
retry safe. A company block whose negotiated plan needs a comp sign-off
takes comp_supervisor_user + comp_supervisor_pin.

| Param | Required | Default |
| --- | --- | --- |
| `group_booking` | yes |  |
| `room_type` | yes |  |
| `guest_name` | yes |  |
| `phone` | no | `None` |
| `adults` | no | `2` |
| `children` | no | `0` |
| `idempotency_key` | no | `None` |
| `rate_plan` | no | `None` |
| `comp_supervisor_user` | no | `None` |
| `comp_supervisor_pin` | no | `None` |

### `kamra.api.create_group_block`

**POST** · roles: `Front Desk`, `Revenue Manager`, `Maximus Assistant`

One call drafts the whole piece of MICE business: the group, its room
block, and (optionally) the banquet event - the agent wedge: an inquiry
agent turns "30 rooms + a 200-pax wedding on Dec 12" into a proposal.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `group_name` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `blocks` | yes |  |
| `company` | no | `None` |
| `cutoff_date` | no | `None` |
| `venue` | no | `None` |
| `event_type` | no | `None` |
| `event_date` | no | `None` |
| `attendees` | no | `0` |
| `customer_phone` | no | `None` |
| `notes` | no | `None` |
| `rate_plan` | no | `None` |

### `kamra.api.my_connector_credentials`

**POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Housekeeping`

Personal MCP credentials for connecting Claude (or any MCP client)
AS YOURSELF. The key acts with exactly your roles - the platform enforces the
same gates as the UI, so a front-desk connection can do front-desk
things and nothing more. Regenerating invalidates the old secret.

Platform-wide / service keys stay on the Developers page (IT admin).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.linked_records`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Housekeeping`, `Night Auditor`

The connective tissue: for any record, everything it's attached to -
guest, reservation(s), folio(s), company, group, event - so every screen
can offer one-tap paths to billing and editing. One endpoint, all types.

| Param | Required | Default |
| --- | --- | --- |
| `doctype` | yes |  |
| `name` | yes |  |

### `kamra.api.property_locale`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Finance`, `Accounts Manager`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `F&B Manager`

Currency, number locale and tax vocabulary for this property, from its
localization pack. Drives the frontend's money formatting and tax dropdowns
so no screen hardcodes a particular currency symbol or tax rate. `integrations` says which country
integrations (gateways, tax return, ID checks) this property has.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |

### `kamra.api.verify_tax_id`

**POST** · roles: `Front Desk`, `Finance`

Check a buyer's tax ID before the invoice goes out, where the
property's country pack offers it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `tax_id` | yes |  |
| `business_name` | no | `''` |

### `kamra.api.verify_guest_id`

**POST** · roles: `Front Desk`

Read the guest's ID document on file into the profile, where the
property's country pack offers it. consent: the desk confirms the guest
was told.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `guest` | yes |  |
| `id_type` | yes |  |
| `consent` | no | `0` |
| `reservation` | no | `None` |

### `kamra.api.zatca_settings`

**GET/POST** · roles: `Finance`

The property's ZATCA (Saudi e-invoicing) settings, created from the
property on first use, plus what is still missing for a valid invoice
and where the invoice chain stands.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.zatca_invoice_xml`

**GET/POST** · roles: `Finance`

The UBL XML behind an issued invoice or credit note - for the
accountant, an auditor or a ZATCA query.

| Param | Required | Default |
| --- | --- | --- |
| `invoice_number` | yes |  |
| `property` | yes |  |
| `document_type` | no | `'Invoice'` |

### `kamra.api.localization_countries`

**GET/POST**

Countries with a dedicated tax & invoicing pack, with the currency,
time zone and tax vocabulary picking one sets up. Read-only reference
data for the setup wizard and Settings.

### `kamra.api.pending_deposit_refunds`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Returns a list of checked-out reservations with pending security deposit refunds
for NEFT processing (e.g. Tuesday/Saturday payout batches).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.api.settlement_difference_preview`

**GET/POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.api.clear_settlement_difference`

**POST** · roles: `Front Desk`, `Hotel Admin`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `idempotency_key` | yes |  |
| `expected_modified` | no | `None` |
| `pin` | no | `None` |


## Share reservations (shared rooms, separate guest folios)

### `kamra.shares.create_share_reservation`

**POST** · roles: `Front Desk`

Book an additional guest into the same room with their own dates and bill.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `guest` | no | `None` |
| `check_in_date` | no | `None` |
| `check_out_date` | no | `None` |
| `custom_rate` | no | `None` |
| `guest_name` | no | `None` |

### `kamra.shares.combine_into_share`

**POST** · roles: `Front Desk`

Put an existing same-category arrival in the share, keeping its folio.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `other_reservation` | yes |  |
| `custom_rate` | no | `None` |

### `kamra.shares.break_share`

**POST** · roles: `Front Desk`

Detach a sharer and assign a separate room of the same type.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `new_room` | yes |  |

### `kamra.shares.update_share_rate_mode`

**POST** · roles: `Front Desk`

Set the group's room rate mode for unposted nights.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `mode` | yes |  |
| `custom_rates` | no | `None` |


## Request to Book (accept / decline)

### `kamra.booking_requests.booking_requests`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Pending Request-to-Book stays (status Requested), oldest first, each
with whether it can be accepted right now. Requests hold no inventory
until accepted - rooms_free is live availability, not a reservation.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.booking_requests.accept_booking_request`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Accept a Request-to-Book stay: confirm it and take the inventory,
assigning a free room of its type (or `room`). Every booking rule runs
again - double-booking guard, villa &lt;-> room lockout, category capacity,
group-block holds - so a request whose dates sold in the meantime is
refused with the reason; decline it instead.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `room` | no | `None` |

### `kamra.booking_requests.decline_booking_request`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Decline a Request-to-Book stay with a reason (required). The stay is
cancelled with no cancellation fee - a request was never confirmed - and
any room it pointed at is freed. The guest is told by WhatsApp / email
when the property has them set up; otherwise the decline is just logged.
An OTA request must also be declined on the OTA's side.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | yes |  |


## Restaurant POS & kitchen

### `kamra.pos.outlets`

**GET/POST**

Open outlets, each with `auto_kot` already resolved against the F&B
setting, so the till never has to know where the answer came from.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.pos.pos_menu`

**GET/POST**

The digital menu for an outlet: available items grouped by category.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |

### `kamra.pos.in_house_rooms`

**GET/POST**

Rooms with a checked-in guest, for the till's room picker: only these
can take a room charge. "101 · Guest Name". `room_charges_allowed` is the
check-in's decision; a blocked room is shown but cannot be charged.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.pos.charge_to_room`

**POST**

Point a running bill (a dine-in table, say) at an in-house guest's
room, so Deliver posts it to their folio through the same controller
path as room service - routing and billing rules included.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `room` | yes |  |

### `kamra.pos.move_room_bill`

**POST**

A bill charged to the wrong room: move it to the right one, the same
business day it was posted. The charge leaves the first guest's folio
(ledger reversed) and lands on the right guest's, by the same routing
and billing rules as room service (liquor like any other line). Later
than that day it is a correction for Finance (allowance, then repost).

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `room` | yes |  |
| `reason` | yes |  |
| `pin` | no | `None` |

### `kamra.pos.create_order`

**POST**

Captain takes an order. A room (room service, or a dine-in guest
charging to their room) must have a checked-in stay: it is resolved now
so the bill posts to that folio on delivery. A room with nobody in house
is refused - take it as a walk-in bill instead. Takeaway and delivery
carry the customer's details instead of a table/room. `guest` ties the
bill to a guest profile (a walk-in found or added with find_customer or
attach_customer); a room bill takes the in-house guest by itself.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `items` | yes |  |
| `property` | no | `None` |
| `room` | no | `None` |
| `reservation` | no | `None` |
| `table_no` | no | `None` |
| `source` | no | `'Manual'` |
| `notes` | no | `None` |
| `order_type` | no | `None` |
| `guests` | no | `None` |
| `customer_name` | no | `None` |
| `customer_phone` | no | `None` |
| `delivery_address` | no | `None` |
| `allergy_note` | no | `None` |
| `guest` | no | `None` |
| `waiter` | no | `None` |

### `kamra.pos.open_orders`

**GET/POST**

Every running tab at an outlet - the tables/rooms being served right
now, so a captain can juggle several at once. A bill nobody has sent to
the kitchen carries its age in minutes and turns `stale` after the F&B
setting's limit, so a forgotten order is sent or cancelled.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |

### `kamra.pos.table_map`

**GET/POST**

The table view a captain starts from: every table at the outlet with
its live state - vacant, running (open bill), fired (KOT in the kitchen)
or ready (everything prepared, awaiting service/settle). A table holds
any number of bills (separate parties, split bills); the tile carries
them all and shows the most urgent state.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |

### `kamra.pos.reserve_table`

**POST**

Reserve a table - it shows as Reserved on the map from an hour
before the time until it's seated, cancelled or marked a no-show.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `table_no` | yes |  |
| `guest_name` | yes |  |
| `reserved_at` | yes |  |
| `phone` | no | `None` |
| `party_size` | no | `None` |
| `notes` | no | `None` |

### `kamra.pos.set_reservation`

**POST**

Seat / cancel / no-show a table reservation.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `status` | yes |  |

### `kamra.pos.mark_table_clean`

**POST**

Housekeeping done - the table goes back to vacant on the map.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `table_no` | yes |  |

### `kamra.pos.recent_orders`

**GET/POST**

The outlet's latest bills, newest first - open or settled - so a
captain can jump back to a running bill or reprint a settled one.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `limit` | no | `8` |

### `kamra.pos.split_order`

**POST**

Split a bill: move the chosen lines to a new bill on the same table
(or a named one) - separate bills for two parties sharing a table, or
one party paying separately. Fired lines keep their kitchen status, and
the two bills conserve the original total.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_rows` | yes |  |
| `table_no` | no | `None` |

### `kamra.pos.order_detail`

**GET/POST**

One order's full contents - to load a running tab back into the till,
or to look at a closed one from the orders list. `kitchen_lines` counts
the live lines the kitchen already has: while it is zero the captain can
cancel the bill alone; after that a supervisor approves.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |

### `kamra.pos.add_items`

**POST**

Add rounds to a running tab - new lines are priced from the menu and
start as New (a later fire_kot sends them to the kitchen).

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `items` | yes |  |

### `kamra.pos.confirm_order`

**POST**

Captain confirmation for a Placed order that has no captain yet
(legacy guest QR). Sets the captain and moves Placed -> Confirmed.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |

### `kamra.pos.apply_discount`

**POST**

The guest-discount popup - a captain grants a discount with a reason.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `amount` | yes |  |
| `reason` | no | `''` |

### `kamra.pos.fire_kot`

**POST**

Send the order to the kitchen: new lines become Fired and show on the
kitchen display. Stamps the KOT number (a daily sequence per outlet) and
returns just-fired lines so the till can print the thermal KOT ticket.

Pass a course to send only that course and hold the rest - the table
orders once, the kitchen cooks the mains when the starters are cleared.
Each line is stamped with the moment it was fired: that, not when the
captain opened the tab, is when the cook's clock starts.

With auto KOT on (the F&B setting, or the outlet's override) this also
accepts the ticket, so the kitchen does not press Start, and the
response tells the till to print.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `course` | no | `None` |

### `kamra.pos.send_order`

**POST**

A captain's new bill straight to the kitchen, in one call: what
create_order, apply_discount, confirm_order and fire_kot do one after
another, in one request and one transaction. The till waits for one
round trip instead of four, and the kitchen gets a single update.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `items` | yes |  |
| `property` | no | `None` |
| `room` | no | `None` |
| `reservation` | no | `None` |
| `table_no` | no | `None` |
| `notes` | no | `None` |
| `order_type` | no | `None` |
| `guests` | no | `None` |
| `customer_name` | no | `None` |
| `customer_phone` | no | `None` |
| `delivery_address` | no | `None` |
| `allergy_note` | no | `None` |
| `discount` | no | `0` |
| `discount_reason` | no | `''` |
| `guest` | no | `None` |
| `waiter` | no | `None` |

### `kamra.pos.send_round`

**POST**

Another round on a running bill, straight to the kitchen: add_items
and fire_kot in one call and one save.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `items` | yes |  |

### `kamra.pos.kitchen_queue`

**GET/POST**

The kitchen display: fired orders the kitchen still has work on. Scope
to one outlet (each restaurant's own kitchen) and/or one station.

Each line carries a `state` the screen renders directly:
  cooking   - fired, still to make
  held      - a later course, or a round added to a running tab; the
              kitchen can see it coming but must not start it
  cancelled - voided after the KOT fired; the chef may be cooking it right
              now, so it stays on the ticket (loudly) until acknowledged
  done      - already prepared; kept for context and to allow a recall

A ticket is on the board while it has cooking, held or cancelled lines.
Done lines ride along but never hold a ticket open, so "all ready" still
clears it.

`fired_at` per line is what the display ages against - a table that sat an
hour over drinks must not hand the kitchen a ticket that is already red.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | no | `None` |
| `station` | no | `None` |

### `kamra.pos.mark_prepared`

**POST**

Kitchen marks one line (or every cooking line) prepared. Voided lines
are never swept up by "all ready" - that food is cancelled, not cooked.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_row` | no | `None` |

### `kamra.pos.accept_ticket`

**POST**

The kitchen takes the ticket on. Until a ticket is accepted the floor
has no evidence anyone has seen it - a KOT can print to an empty pass.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |

### `kamra.pos.recall_prepared`

**POST**

Undo a mark-prepared: the line goes back to Fired and reappears on the
display. A mis-tap on a greasy touchscreen must not be one-way.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_row` | no | `None` |

### `kamra.pos.mark_picked_up`

**POST**

A waiter takes food from the pass: one prepared line, or every
prepared line still waiting there. Stamps picked_up_at; kot_status stays
Prepared so nothing that reads it changes.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_row` | no | `None` |

### `kamra.pos.set_waiter`

**POST**

Name who serves this bill (a steward may have no login). Blank
clears it, and the bill shows the captain instead.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `waiter` | no | `''` |

### `kamra.pos.waiters`

**GET/POST**

Till suggestions: the outlet's active staff list first, then other
names typed as waiter here in the last 60 days, most used first.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |

### `kamra.pos.outlet_waiters`

**GET/POST**

The outlet's waiter list (active and not), and whether this user
may change it.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |

### `kamra.pos.save_outlet_waiter`

**POST**

Add a name to the outlet's waiter list, or set it active / inactive.
A name already on the list (any case) is updated, never doubled.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `waiter_name` | yes |  |
| `active` | no | `1` |

### `kamra.pos.acknowledge_void`

**POST**

The chef has seen that a fired line was cancelled and can stop cooking
it; drop it from the display. The void itself stays on the order.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_row` | yes |  |

### `kamra.pos.deliver_order`

**POST**

Order served - moves to Delivered, which posts it to the room folio
(controller) when there's a linked stay.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |

### `kamra.pos.pay_order`

**POST**

Settle a bill at the outlet (walk-ins, takeaway - or a guest who'd
rather pay now than post to the room). Records the payment mode and
closes the order without touching any folio. Posts into the open
cashier session so FO + POS cash reconcile together.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `mode` | yes |  |
| `pin` | no | `None` |

### `kamra.pos.change_payment_mode`

**POST**

Correct the tender on a bill that was settled with the wrong mode (Card
pressed for Cash). The till keeps its history: a reversing entry for the
old mode and a new entry for the right one, same till session, with a
comment on the bill. Only while that till is still open - once it is
counted and closed, the day's cash is final and a manager must correct it
from the till screens.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `mode` | yes |  |
| `reason` | no | `''` |
| `pin` | no | `None` |

### `kamra.pos.mark_nc`

**POST**

Mark a bill NC (no charge / complimentary). Needs who authorized it
(captain, chef, GM, management…) and takes a free-text reference (the
occasion, the complaint ticket, the promise made). The items still fire
to the kitchen and print on the KOT - the bill just closes at zero and
never touches a folio. `undo=1` lifts it.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `authorized_by` | yes |  |
| `note` | no | `''` |
| `undo` | no | `0` |

### `kamra.pos.cancel_order`

**POST**

Cancel an open bill with a reason. Nothing sent to the kitchen yet: the
captain (or an agent) cancels alone. Items already sent: every live line
is voided rather than deleted, the kitchen gets a VOID slip and sees the
ticket as cancelled, and a supervisor approves (`supervisor` +
`supervisor_pin`, or a supervisor's own session). Paid, posted or
already cancelled bills are refused. Who, why and who approved are kept
on the bill and in the activity log; the table is freed.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `reason` | no | `''` |
| `reason_code` | no | `None` |
| `supervisor` | no | `None` |
| `supervisor_pin` | no | `None` |

### `kamra.pos.void_item`

**POST**

Void one line with a reason. The line stays on the order (struck
through, amount zero) so the KOT-vs-bill audit holds up. A line the
kitchen already has needs a supervisor's approval (see cancel_order) and
prints a VOID slip; a line never sent is simpler to remove_item.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_row` | yes |  |
| `reason` | no | `''` |
| `reason_code` | no | `None` |
| `supervisor` | no | `None` |
| `supervisor_pin` | no | `None` |

### `kamra.pos.remove_item`

**POST**

Take a line off a bill before it goes to the kitchen: a mis-tap or a
change of mind. No reason and no approval, because nothing was cooked.
A line the kitchen has is refused (void it instead), and so is the last
line (cancel the bill instead).

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `item_row` | yes |  |

### `kamra.pos.void_approvers`

**GET/POST**

Who can approve a void at this outlet's till: enabled Hotel Admin,
Finance and F&B Manager users with access to the property and a cashier PIN set. Names
only.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |

### `kamra.pos.orders_list`

**GET/POST**

The outlet's bills for a day, or a range of up to a year, newest
first: open (not sent to the kitchen), sent, paid, posted to a room, NC,
closed or cancelled, with the table, who it was for, the amount and the
time. `q` searches the bill and KOT number, table, room, customer name
and phone, and the in-house guest's name. `state` keeps one state,
`order_type` one kind of order and `mode` one way of paying (Cash, Card,
the country's instant modes, Room). Pages come back `limit` at a time from `offset`; `total`,
`has_more`, `counts` and `totals` always cover every bill the filters
match, not only the page, so nothing is hidden by paging.
Looking at today also brings in bills still open from earlier days
(`carried`), so a forgotten order cannot hide. Only this outlet's bills.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `date` | no | `None` |
| `to_date` | no | `None` |
| `q` | no | `None` |
| `state` | no | `None` |
| `limit` | no | `200` |
| `offset` | no | `0` |
| `order_type` | no | `None` |
| `mode` | no | `None` |

### `kamra.pos.orders_export`

**GET/POST**

The outlet's bill history as CSV for a day or up to a year: every
bill with its state, payment mode, amount, discount, who it was for and
who cancelled it. Same search and state filters as the orders list;
`mode` keeps one payment mode (Cash, Card, ...) or Room. A phone number is masked
except to a supervisor, as on the till. Returns {filename, csv, rows}.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `date` | no | `None` |
| `to_date` | no | `None` |
| `q` | no | `None` |
| `state` | no | `None` |
| `mode` | no | `None` |
| `order_type` | no | `None` |

### `kamra.pos.find_customer`

**GET/POST**

Find a guest profile for a bill by phone (4+ digits) or name (3+
letters): the same guest records the front desk uses. Each match says
how often they ate at this outlet and whether they are in house now.
Phones show their last digits only.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `q` | yes |  |

### `kamra.pos.attach_customer`

**POST**

Say who a walk-in bill is for: an existing guest profile (`guest`),
or a name and phone. A phone that matches a profile reuses it; otherwise
a lightweight guest profile is added (name and phone only), the same
record the front desk uses. Without `order` it only finds or adds the
profile, for a bill the till is about to create. `clear=1` takes the
customer off the bill. A room bill is always for its in-house guest.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `order` | no | `None` |
| `guest` | no | `None` |
| `customer_name` | no | `None` |
| `phone` | no | `None` |
| `clear` | no | `0` |

### `kamra.pos.guest_panel`

**GET/POST**

Who a bill is for, without leaving the till. For a room bill: the
in-house guest, room, stay dates and whether the stay can take room
charges (the check-in's decision, which posting also enforces). For a
walk-in: the attached guest profile. Either way: VIP, the guest's notes
(preferences, allergies), the bill's allergy note, and their past bills
at this outlet. Pass `order`, or `guest` / `room` for a bill not created
yet.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `order` | no | `None` |
| `guest` | no | `None` |
| `room` | no | `None` |

### `kamra.pos.bill_data`

**GET/POST**

Everything the thermal bill print needs: outlet and property names,
live lines, the discount, and the CGST/SGST split at the outlet's rate.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |

### `kamra.pos.outlet_dashboard`

**GET/POST**

One shift at a glance: what the outlet sold, what's still open, the
exceptions that need a manager's eye (NC, voids, cancellations), and how
fast the kitchen is turning tickets. Defaults to today.

| Param | Required | Default |
| --- | --- | --- |
| `outlet` | yes |  |
| `date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.pos.speed_check`

**GET/POST** · roles: `Hotel Admin`, `Finance`

Why does the POS feel slow here? Times what a till and a kitchen
display ask for on every refresh and reports the server's set-up, so
support can tell our code from the hosting in a minute. Read-only.

With echo=1 it also sends a realtime ping to the caller; the browser
times how long it takes to arrive, which proves live updates work.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | no | `None` |
| `echo` | no | `0` |


## Setup checklist (finish setting up a property)

### `kamra.onboarding.setup_checklist`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Maximus Assistant`

What is set up and what is still to do, for the Finish setup screen.
Only items that matter for the modules this property runs.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |


## Rates (rate calendar, what moves a rate)

> These explain a price; they never set one. The quote is the only source of a charge.

### `kamra.rates.room_type_tariffs`

**GET/POST**

Read the published tariff panel for a room type the caller can read.

| Param | Required | Default |
| --- | --- | --- |
| `room_type` | yes |  |

### `kamra.rates.room_types_summary`

**GET/POST**

Effective selling rate (default plan, 2 adults), room inventory count, and
whether any active plan actually prices from the card rate.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.rates.list_contract_tariffs`

**GET/POST**

Read the property's tariff directory if the integration is installed.

The optional filters pass through to the integration. The Rate Plans
behind its price lists - currency, exchange-rate lock, base plan and
rounding - are this app's own records and are added here.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `price_list` | no | `None` |
| `customer` | no | `None` |
| `as_of_date` | no | `None` |

### `kamra.rates.propose_contract_tariff`

**POST** · roles: `Revenue Manager`, `Hotel Admin`

Propose a new version; the integration owns effective-date validation.

For a `room_type` and `occupancy_tier`, use its binding or link a selling
item in the same request. A blank item code creates one if permitted.

With `customer` the version is that customer's own price (SAP PR02
A305). An integration that answers without that customer ignored it
and drafted the public rate: the request is refused, so its draft rolls
back with it, rather than publishing a corporate rate to everyone.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `price_list` | yes |  |
| `item_code` | yes |  |
| `price_list_rate` | yes |  |
| `valid_from` | yes |  |
| `valid_upto` | no | `None` |
| `customer` | no | `None` |
| `room_type` | no | `None` |
| `occupancy_tier` | no | `None` |

### `kamra.rates.approve_contract_tariff`

**POST** · roles: `Hotel Admin`

Release an eligible draft through the integration's approval workflow.

| Param | Required | Default |
| --- | --- | --- |
| `item_price` | yes |  |

### `kamra.rates.discard_contract_tariff`

**POST** · roles: `Hotel Admin`

Discard a draft through the same property-scoped integration.

| Param | Required | Default |
| --- | --- | --- |
| `item_price` | yes |  |
| `reason` | no | `None` |

### `kamra.rates.bulk_propose_contract_tariffs`

**POST**

Propose many new versions at once (create with reference): each entry
is {price_list, item_code, price_list_rate, valid_from, valid_upto,
customer}. Every entry is checked before anything is sent; the versions
are Drafts for approval, and the integration owns effective-date rules.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `entries` | yes |  |

### `kamra.rates.bulk_approve_contract_tariffs`

**POST** · roles: `Hotel Admin`

Release many drafts at once; the maker of a draft still cannot release it.

| Param | Required | Default |
| --- | --- | --- |
| `item_prices` | yes |  |

### `kamra.rates.bulk_discard_contract_tariffs`

**POST** · roles: `Hotel Admin`

Discard many drafts at once through the same property-scoped integration.

| Param | Required | Default |
| --- | --- | --- |
| `item_prices` | yes |  |
| `reason` | no | `None` |

### `kamra.rates.export_contract_tariffs_csv`

**GET/POST**

The tariff directory as spreadsheet rows for offline editing: one row
per current, scheduled or in-review version (or an empty-rate row for an
item with none), for what the screen shows - one price list, one
customer's own tariffs (or PUBLIC_TARIFFS for the public ones only) and
the effective date being viewed.

The cells are raw values (numbers, ISO dates, text as stored). The
screen writes the file with frontend/src/lib/csv.ts, which quotes each
cell and neutralises a cell that would run as a spreadsheet formula;
the import's _unguard reads that guard back. Nothing here is a file.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `price_list` | no | `None` |
| `customer` | no | `None` |
| `as_of_date` | no | `None` |

### `kamra.rates.import_contract_tariffs_rows`

**POST**

Spreadsheet import: every new row becomes a Draft version for
approval - nothing is released here. A row needs a price list of this
property, its currency, an item on that list, a rate of zero or more and
an Effective from date. Rows without a rate are skipped and rows that
repeat an existing version are left alone; with any bad row nothing is
created and every problem is listed by spreadsheet row.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `rows` | yes |  |

### `kamra.rates.rate_calendar`

**GET/POST**

Every room type's rate for each of the next `days` dates, with what
moved it. A room type's own days are read with the same functions the
quote uses; nothing here sets a price.

With a rate plan, or a customer's negotiated plan (OPERA Rate Query, SAP
pricing analysis), each cell is that plan's real quote for the night.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `from_date` | no | `None` |
| `days` | no | `14` |
| `adults` | no | `2` |
| `children` | no | `0` |
| `rate_plan` | no | `None` |
| `company` | no | `None` |

### `kamra.rates.rate_options`

**GET/POST**

For the booking dialog: this stay night by night (BAR, season,
demand), the whole stay under each active rate plan against the plain
rate, and what the voucher would do. Each total is a real quote.

With the booking's `company` each plan is priced at that company's own
tariff (OPERA Rate Query with a Company, SAP PR02 A305), and
`company_plan` names its negotiated plan, which prices the stay when no
plan is picked - as get_quote does. Each plan says how it fixes its
exchange rate and which plan it derives from; a contract plan's nights
show each night's own rate.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `adults` | no | `2` |
| `children` | no | `0` |
| `meal_plan` | no | `None` |
| `voucher_code` | no | `None` |
| `rate_plan` | no | `None` |
| `extra_beds` | no | `0` |
| `company` | no | `None` |
| `travel_agent` | no | `None` |


## Service tickets (assign, resolve, timeline)

### `kamra.tickets.tickets_search`

**GET/POST**

Tickets for a property with the filters a supervisor needs.

view: open (default), mine, unassigned, overdue, resolved, all. Old
tickets are never hidden: 'all' and 'resolved' go back as far as the
data does, and older_than_days narrows to the ones still open past that.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `view` | no | `'open'` |
| `category` | no | `None` |
| `priority` | no | `None` |
| `q` | no | `None` |
| `assignee` | no | `None` |
| `older_than_days` | no | `0` |
| `limit` | no | `200` |

### `kamra.tickets.ticket_detail`

**GET/POST**

One ticket in full: its fields, SLA, and the timeline.

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |

### `kamra.tickets.ticket_assignees`

**GET/POST**

Staff a ticket can be handed to.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.tickets.assign_ticket`

**POST**

Hand a ticket to someone, or clear the assignee (user empty).

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |
| `user` | no | `None` |
| `note` | no | `None` |

### `kamra.tickets.claim_ticket`

**POST**

Take a ticket yourself.

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |

### `kamra.tickets.start_ticket`

**POST**

Begin work: moves it to In Progress and, if nobody has it, gives it to you.

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |

### `kamra.tickets.add_ticket_note`

**POST**

A comment on the timeline (what was tried, who was called).

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |
| `note` | yes |  |

### `kamra.tickets.resolve_ticket`

**POST**

Mark a ticket solved, recording who did it and what was done.

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |
| `resolution_note` | no | `None` |
| `close` | no | `0` |

### `kamra.tickets.reopen_ticket`

**POST**

A solved ticket that came back. Needs a reason; it is kept in the timeline.

| Param | Required | Default |
| --- | --- | --- |
| `ticket` | yes |  |
| `reason` | yes |  |


## Notification bell (what each department should know)

> Each person sees only the modules their roles open; their own actions are left out.

### `kamra.notifications.bell`

**GET/POST**

What this person hasn't opened yet, newest first, and how many. An
opened notification leaves the list (open_one); "Mark all read" clears
everything up to now (mark_read).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `limit` | no | `40` |

### `kamra.notifications.open_one`

**POST**

This person opened one notification: it leaves their list only.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `notification` | yes |  |

### `kamra.notifications.mark_read`

**POST**

Everything up to now counts as read for this person.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |


## ID scanner (passport strip, Aadhaar QR)

> Read only: turns what a scanner or camera read into guest fields. Nothing is saved.

### `kamra.id_scan.read_id_scan`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Turn what an ID scanner (or a camera reading a QR) sent into guest
fields: name, ID type and number, date of birth, age, gender,
nationality, expiry, and an address where the ID carries one. Read
only: nothing is saved until the desk saves the guest.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `text` | yes |  |


## Guest documents (photo, ID and address proof images)

> Stored privately and served as data URLs to the desk. A property on Verify & Discard keeps no ID images.

### `kamra.guest_documents.save_guest_file`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Keep a photo, ID image or address proof on the profile, replacing the
previous one. A property on Verify & Discard keeps no ID images, so only
the photo is accepted there (the check-in ID step verifies and discards).

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |
| `kind` | yes |  |
| `data` | yes |  |

### `kamra.guest_documents.guest_file`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

One of the profile's images as a data URL.

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |
| `kind` | yes |  |

### `kamra.guest_documents.remove_guest_file`

**POST** · roles: `Front Desk`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `guest` | yes |  |
| `kind` | yes |  |


## Kitchen printers (routing, print stations, print queue)

### `kamra.printing.print_bill`

**POST**

Send a bill to the station set up to print bills. No bill printer
configured: nothing is queued and the till prints from its own device,
exactly as before.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `terminal` | no | `None` |

### `kamra.printing.claim_jobs`

**POST**

A print station asks for its printer's work. Hands over every queued
job (and any claimed one nobody confirmed within a minute) and marks
them Printing. The station prints them and calls ack_jobs.

| Param | Required | Default |
| --- | --- | --- |
| `printer` | yes |  |

### `kamra.printing.ack_jobs`

**POST**

The station's answer. Printed jobs are done; failed ones move to the
printer's fallback, or stay Failed for a reprint.

| Param | Required | Default |
| --- | --- | --- |
| `printer` | yes |  |
| `printed` | no | `None` |
| `failed` | no | `None` |
| `error` | no | `None` |

### `kamra.printing.printers`

**GET/POST**

Every printer with its routes and whether it's online - for the
F&B Printers screen and for a kitchen screen choosing what to print for.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.printing.save_printer`

**POST**

Add or change a printer and its routes. Logged to the Activity log.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `printer` | yes |  |
| `name` | no | `None` |

### `kamra.printing.delete_printer`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.printing.test_print`

**POST**

Queue a test page on one printer.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.printing.reprint`

**POST**

Print a job again - on its own printer or another one.

| Param | Required | Default |
| --- | --- | --- |
| `job` | yes |  |
| `printer` | no | `None` |

### `kamra.printing.order_print_status`

**GET/POST**

Where an order's tickets went and whether they printed - for the till.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |


## Laundry (housekeeping)

### `kamra.laundry.laundry_rates`

**GET/POST** · roles: `Finance`

The property's laundry price list (the card the attendant quotes
from). Grouped by item for the pickers.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.laundry.save_laundry_rate`

**POST**

Add or edit one line of the rate card.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `item_name` | yes |  |
| `service_type` | yes |  |
| `rate` | yes |  |
| `express_rate` | no | `None` |
| `name` | no | `None` |
| `disabled` | no | `0` |

### `kamra.laundry.delete_laundry_rate`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.laundry.import_laundry_rates`

**POST**

Bulk-load or bulk-update the rate card from a CSV - the same file
the Export button produces (item, service, rate, express rate).
Upserts by (item, service): existing rows update, new rows are
created, nothing is deleted. Headers are matched tolerantly.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |

### `kamra.laundry.request_pickup`

**POST**

Log that a guest wants laundry picked up - it lands on the floor
team's queue. Items are counted at the door, not here. A House order
(staff uniforms / hotel linen) needs no room or guest and is never billed.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room` | no | `None` |
| `notes` | no | `None` |
| `express` | no | `0` |
| `order_type` | no | `'Guest'` |
| `house_label` | no | `None` |

### `kamra.laundry.collect_laundry`

**POST**

The attendant counts the bag with the guest. Prices come from the
rate card (express uses the express column, or 1.5x). Pass `order` to
fulfil a pickup request, or omit it to log a walk-up collection. A House
walk-up (uniforms / linen) needs no room or guest and is never billed.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room` | no | `None` |
| `items` | no | `None` |
| `order` | no | `None` |
| `express` | no | `None` |
| `notes` | no | `None` |
| `order_type` | no | `'Guest'` |
| `house_label` | no | `None` |
| `complimentary` | no | `0` |

### `kamra.laundry.laundry_status`

**POST**

Move the bag along: Collected -> In Process -> Ready.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `status` | yes |  |

### `kamra.laundry.return_items`

**POST**

Tick items back in as they return from the laundry. rows =
{child_row_name: returned_qty} - counts, not deltas.

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `rows` | yes |  |

### `kamra.laundry.deliver_laundry`

**POST**

Hand the bag back and bill the stay. If pieces are still pending, a
shortage note is required - the discrepancy is recorded, never silent.
Posting rides the governed agent path (HK can only bill laundry).

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `shortage_note` | no | `None` |

### `kamra.laundry.cancel_laundry`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `order` | yes |  |
| `reason` | yes |  |

### `kamra.laundry.laundry_board`

**GET/POST** · roles: `Finance`

Everything the floor and the desk need at a glance: open bags by
status with piece counts and what's still pending, plus the last few
delivered ones for reprints/queries.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.laundry.laundry_revenue`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Maximus Assistant`

Delivered-laundry revenue over the last N days, with a per-service
breakdown. Only billed guest orders count as revenue; House and
complimentary bags are counted as volume but earn nothing.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `days` | no | `30` |


## Banquets (functions, quotations, event orders)

### `kamra.banquet.banquet_catalogue`

**GET/POST**

What the property sells: the menu packages (with their courses) and
the service list. This is the picker behind every line item.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.banquet.save_banquet_menu`

**POST**

Add or edit one menu package. Courses replace wholesale - the grid
the user is looking at is the truth.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `menu_name` | yes |  |
| `rate_per_pax` | yes |  |
| `courses` | no | `None` |
| `name` | no | `None` |

### `kamra.banquet.delete_banquet_menu`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.banquet.save_service_item`

**POST**

Add or edit one service - a projector, an LED wall, a DJ, a podium,
a stage, a decor package, bar service. `chargeable = 0` marks the ones
the hotel throws in as standard; they still appear on the event order
and the pack list.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `item_name` | yes |  |
| `category` | yes |  |
| `rate` | no | `0` |
| `uom` | no | `'Per Event'` |
| `name` | no | `None` |

### `kamra.banquet.delete_service_item`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.banquet.create_enquiry`

**POST**

Open a function sheet from an enquiry. The hall's rack rental goes on
as the first line (that's the number the conversation starts from), and
a follow-up lands in the diary so the enquiry doesn't go quiet.

session is how the hall is sold (Morning / Afternoon / Evening / Full
Day): a named session sets the clock itself, so times sent alongside it
are ignored. Custom Hours, or no session with times, keeps the times.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `venue` | yes |  |
| `event_date` | yes |  |
| `customer_name` | yes |  |
| `event_type` | no | `'Wedding'` |
| `attendees` | no | `0` |
| `customer_phone` | no | `None` |
| `customer_email` | no | `None` |
| `company` | no | `None` |
| `end_date` | no | `None` |
| `start_time` | no | `None` |
| `end_time` | no | `None` |
| `source` | no | `'Phone'` |
| `requirements` | no | `None` |
| `follow_up_days` | no | `None` |
| `with_venue_line` | no | `1` |
| `sales_owner` | no | `None` |
| `session` | no | `None` |

### `kamra.banquet.function_sheet`

**GET/POST**

One function, everything about it - the sheet the banquet screen
renders and Maximus Assistant reads.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.update_function`

**POST**

Edit the sheet's own fields (not its tables - those have their own
calls, because each one means something different).

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `fields` | yes |  |

### `kamra.banquet.linkable_groups`

**GET/POST**

Group bookings this function could ride: same property, not
cancelled, staying within a month either side of the event.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.link_group`

**POST**

Tie a function to a group booking so its bill can ride the group's
master folio (post_to_folio), or untie it (group_booking empty).

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `group_booking` | no | `None` |

### `kamra.banquet.set_status`

**POST**

Move the function along its pipeline. Confirming takes the hall -
the controller refuses a clash with another confirmed function.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `status` | yes |  |
| `reason` | no | `None` |
| `tentative_until` | no | `None` |

### `kamra.banquet.add_menu`

**POST**

Put a menu package on the function. Left alone the quantity follows
the pax rule (guaranteed, or actual if more turned up) and the price is
the package's own plate price - pass `rate` when it's been negotiated.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `menu` | yes |  |
| `qty` | no | `None` |
| `rate` | no | `None` |
| `chargeable` | no | `1` |
| `notes` | no | `None` |

### `kamra.banquet.add_service`

**POST**

Put a service on the function - projector, LED wall, DJ, podium,
stage, decor, laptop, bar. The catalogue decides whether it's chargeable
by default; pass `chargeable` to override for this function.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `service_item` | yes |  |
| `qty` | no | `None` |
| `rate` | no | `None` |
| `chargeable` | no | `None` |
| `notes` | no | `None` |

### `kamra.banquet.save_items`

**POST**

Replace the line grid wholesale - what the user is looking at is the
truth. Rows keep their catalogue links so the event order can still
print a menu's courses.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `items` | yes |  |

### `kamra.banquet.remove_item`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `row` | yes |  |

### `kamra.banquet.negotiate`

**POST**

The price moves. `rows` is {line_row_name: new_rate} - or pass
`venue_rental` to move just the hall - and `discount_amount` is the
headline reduction on the whole quote.

Every move is snapshotted with what the quote was worth before and
after, so the fourth revision of a wedding quote can be explained.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `rows` | no | `None` |
| `discount_amount` | no | `None` |
| `note` | no | `None` |
| `venue_rental` | no | `None` |

### `kamra.banquet.save_open_items`

**POST**

What is still unsettled while the price is being agreed - the
sangeet stage, whether the bar is on consumption, who pays for the
extra generator. Each carries what agreeing it would do to the price.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `rows` | yes |  |

### `kamra.banquet.set_payment_terms`

**POST** · roles: `Finance`

The schedule the customer signs up to. A term stated as a percentage
follows the quote as it moves; one stated as an amount is a number both
sides agreed and stays put.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `terms` | yes |  |
| `note` | no | `None` |

### `kamra.banquet.default_payment_terms`

**POST** · roles: `Finance`

The usual three-milestone schedule, dated off this function: an
advance to hold the hall, a second call before the date, the rest on
completion. Editable afterwards like any other term. Unset arguments
come from Settings -> Banquets & Groups.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `advance_percent` | no | `None` |
| `interim_percent` | no | `None` |
| `interim_days_before` | no | `None` |

### `kamra.banquet.record_receipt`

**POST** · roles: `Finance`

Money in against the function. Pass `settle_term` to tick off the
payment-term row it pays, so the schedule and the ledger agree.

Under the ERP accounting bridge the money is taken on the function's
event folio at the business date (`_receipt_on_folio`).

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `amount` | yes |  |
| `mode` | no | `'Bank Transfer'` |
| `kind` | no | `'Advance'` |
| `reference` | no | `None` |
| `receipt_date` | no | `None` |
| `settle_term` | no | `None` |
| `pin` | no | `None` |

### `kamra.banquet.assign_green_room`

**POST**

Hold a changing room for the wedding party. The controller puts a
Room Block on it so it genuinely leaves the sellable inventory; pass
`complimentary=0` (with a rate) to bill it as an Accommodation line.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `room` | no | `None` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |
| `complimentary` | no | `1` |
| `rate` | no | `0` |

### `kamra.banquet.venue_availability`

**GET/POST**

Which halls are free for these dates and hours. A confirmed function
takes the hall; a tentative one is shown as a soft hold you can still
sell over. Halls too small for the pax are flagged, not hidden.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `event_date` | yes |  |
| `end_date` | no | `None` |
| `start_time` | no | `None` |
| `end_time` | no | `None` |
| `pax` | no | `0` |
| `exclude` | no | `None` |

### `kamra.banquet.banquet_calendar`

**GET/POST**

The function diary - halls down the side, days across the top, every
function in its cell with what it's worth and what's still owed.
Multi-day functions appear on each of their days.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `start_date` | no | `None` |
| `days` | no | `31` |
| `status` | no | `None` |

### `kamra.banquet.banquet_pipeline`

**GET/POST** · roles: `Hotel Admin`

The sales view: where the business is by month and by status, what
converted, what died and why. Dated on the event, not the enquiry -
a banquet team's month is the month the function happens.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `from_date` | no | `None` |
| `to_date` | no | `None` |
| `months` | no | `6` |

### `kamra.banquet.banquet_reminders`

**GET/POST**

Everything across the property that needs chasing - the banquet
team's morning list.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `days` | no | `30` |

### `kamra.banquet.banquet_document`

**GET/POST**

The paper. One shape for every document so the front end can print
them all the same way:

  quote      what it costs, line by line, with the terms
  contract   the quote plus the terms, the policy and signature blocks
  beo        the banquet event order - the running sheet for the day
  pack_list  what physically has to reach the hall, and by when
  invoice    the bill, against what's already been received

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `kind` | no | `'quote'` |

### `kamra.banquet.generate_quote`

**POST**

Stamp a quotation. Bumps the version, dates it, and snapshots what
it was worth - so 'the price we sent on the 3rd' is answerable.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `valid_days` | no | `15` |
| `note` | no | `None` |

### `kamra.banquet.generate_beo`

**POST**

Issue the banquet event order - the sheet the banquet, kitchen and
AV teams run the day from. Only a confirmed function gets one; the
teams shouldn't be preparing for business that isn't sold.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.generate_invoice`

**POST** · roles: `Finance`

Raise the tax invoice for a function.

The number is assigned once and never moves - re-printing an invoice
must give the same document, because the customer's books and ours
have to agree on what it was called.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.post_to_folio`

**POST** · roles: `Front Desk`

Push the chargeable lines (and F&B service charge) onto a bill. A
function tied to a group rides the group's master folio; otherwise a
standalone function posts to its event folio (under the bridge) or an
explicitly passed folio. Liquor posts with the rest: the bill chosen is
the one that pays the function.

Under the ERP accounting bridge, line tax is zero because the accounting system's tax
templates calculate tax on the Sales Invoice (KMR-TAX-001).

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `folio` | no | `None` |

### `kamra.banquet.settle_event_folio`

**POST** · roles: `Front Desk`, `Finance`

Settle and close a standalone event folio (OPERA event direct-bill /
city ledger settlement or final cash/tender settlement).

When `to_city_ledger=1`, routes the open balance to the function's
Corporate Account City Ledger Account and closes the folio in the same
request so the accounting system issues the Sales Invoice to the company's ERP Customer
with the unpaid balance in native AR.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `to_city_ledger` | no | `0` |
| `mode` | no | `None` |
| `amount` | no | `None` |
| `reference` | no | `None` |
| `pin` | no | `None` |
| `credit_override_reason` | no | `None` |

### `kamra.banquet.close_out`

**POST** · roles: `Finance`

Hand the hall back. The last ritual of a function, and the one that
usually happens on a WhatsApp message and a scrap of paper: walk the
room, count the actual covers, note what got broken, take that off the
deposit and give the rest back.

Doing it here means the deduction has a reason attached, the refund is
a real ledger line, and the function closes in one motion instead of
three people remembering to do three things.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `damage_amount` | no | `0` |
| `damage_note` | no | `None` |
| `refund_deposit` | no | `1` |
| `refund_mode` | no | `'Bank Transfer'` |
| `pax_actual` | no | `None` |

### `kamra.banquet.reopen_function`

**POST**

Reopen a closed (Completed) function so its sheet can be corrected.
It goes back to Confirmed; receipts, refunds and the damage line stay
as they were, and closing it again re-counts covers only. Needs a
reason, and lands on the activity log.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `reason` | yes |  |

### `kamra.banquet.receipt_document`

**POST** · roles: `Finance`

One receipt, as a document the customer can keep. Every advance a
banquet office takes needs a piece of paper against it - this is that
piece of paper.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `receipt` | yes |  |

### `kamra.banquet.menu_card`

**GET/POST**

The menu the customer signs off - what will actually be served,
course by course, with nothing about money on it. The kitchen and the
customer read the same sheet, which is the whole point.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.month_availability`

**GET/POST**

Every hall × every session, across a whole month.

The question a banquet office is actually asked - "do you have the
14th of December?" - is about a hall and a session, not a range of
hours. This is the grid that answers it in one look: halls down the
side split by session, days across the top, and what's in each cell.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `month` | no | `None` |

### `kamra.banquet.banquet_register`

**GET/POST** · roles: `Hotel Admin`

The listings a banquet office runs the week on - the same five books
every hall has kept on paper forever, dated and totalled:

  functions   every booking in the window, with pax, rate and value
  quotations  what was quoted, and whether it converted
  enquiries   what came in, and what happened to it
  receipts    the cash book: every payment, by mode
  sales       revenue by hall, event type and month

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `register` | no | `'functions'` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.banquet.dish_library`

**GET/POST**

Every dish the banquet kitchen can produce, with what it costs to
make. This is the picker behind menu building and the spine of margin.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `course_type` | no | `None` |

### `kamra.banquet.save_dish`

**POST**

Add or edit a dish. The recipe is what makes it cost something -
without one the dish is free, and so is the margin it reports.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `dish_name` | yes |  |
| `recipe` | no | `None` |
| `name` | no | `None` |

### `kamra.banquet.delete_dish`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.banquet.recost_dishes`

**POST**

Ingredient prices moved - re-cost every dish. Run it after a delivery
or a price revision, so quotes stop being priced off last season's
onions.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.banquet.menu_cost`

**GET/POST**

What one plate of this menu costs to make, and what it earns.

Costs the DEFAULT selection - one dish per choice where the course
offers a choice, everything where it doesn't - so a menu can be judged
before anyone has booked it.

| Param | Required | Default |
| --- | --- | --- |
| `menu` | yes |  |
| `pax` | no | `0` |

### `kamra.banquet.menu_choices`

**GET/POST**

The course-by-course picker for one menu on one function: what the
course offers, how many the guest may take, and what's chosen so far.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `menu` | yes |  |

### `kamra.banquet.compose_menu`

**POST**

Record what the customer actually chose - "one soup of these two, the
paneer not the mushroom".

The dish NAME is stored alongside the link on purpose: renaming a dish
next season must not rewrite a menu card the customer already signed.
Any supplement the choice carries goes on as its own line, because an
upgrade is a price change and should be visible as one.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `menu` | yes |  |
| `picks` | yes |  |

### `kamra.banquet.kitchen_indent`

**GET/POST** · roles: `Housekeeping`

What the kitchen has to buy and pull for this function.

The artifact that has always sat between the event order and the store
room, written by hand: chosen dishes x portions x guaranteed pax,
exploded through the recipes into ingredient quantities, checked against
what's actually on the shelf.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.issue_indent`

**POST** · roles: `Housekeeping`

Pull the indent off the shelf. Writes real stock movements through
the same single writer the restaurant uses, so the store room reflects
a banquet the way it reflects a table.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `outlet` | yes |  |
| `rows` | no | `None` |

### `kamra.banquet.record_consumption`

**POST**

What was actually served, against what was quoted.

The quote said 300 plates; 318 people ate and the bar went through
another two cases. Until this is recorded the bill is a forecast -
rows = {line_row_name: actual_qty}.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `rows` | no | `None` |
| `pax_actual` | no | `None` |

### `kamra.banquet.add_supplementary`

**POST**

Something ordered on the night that wasn't on the quote - another
round at the bar, twenty extra plates, a second cake. It bills on top
and is marked so the final bill can show it apart from what was
agreed.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `item_name` | yes |  |
| `qty` | yes |  |
| `rate` | yes |  |
| `item_type` | no | `'Food & Beverage'` |
| `uom` | no | `'Unit'` |
| `cost_rate` | no | `0` |
| `is_alcohol` | no | `0` |
| `notes` | no | `None` |
| `transaction_code` | no | `None` |

### `kamra.banquet.function_economics`

**GET/POST**

The P&L of one function: what it sold, what it cost, what the input
credit is worth, and what's left - plus where the quote and the night
disagreed.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |

### `kamra.banquet.link_customer`

**POST**

Tie the function to a real guest record instead of a name in a box.

Without this a banquet customer is a string: no history, no notes, no
'they complained about the AC last time'. With it, the banquet office
sees the same person the front desk does.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `guest` | no | `None` |

### `kamra.banquet.customer_profile`

**GET/POST**

Everything the banquet office should know before picking up the
phone: what this client has run with us, what they spent, what they
usually book, and what's still owed.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `guest` | no | `None` |
| `phone` | no | `None` |

### `kamra.banquet.quote_advisor`

**GET/POST** · roles: `Finance`

Would this function make money at the price we're about to send?

Margin after the event is an autopsy. The number that changes a
decision is the one on screen while the discount is still being typed
- so this answers, for the price as it stands: what's left, how much
more could be given away before it stops being worth doing, and where
the cost actually sits.

`at_discount` prices a what-if without touching the quote.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `at_discount` | no | `None` |

### `kamra.banquet.offer_amenities`

**POST**

Put the hall's chargeable extras on the function.

A hall's air-conditioning and generator come with it; its extra mics,
its valet parking and its second generator do not. Those live on the
venue, and this is how they reach a quote - either priced onto it, or
parked as open items when the customer hasn't decided yet, which is
where most of them actually sit while a wedding is being agreed.

| Param | Required | Default |
| --- | --- | --- |
| `function` | yes |  |
| `amenities` | no | `None` |
| `as_open_items` | no | `0` |

### `kamra.banquet.venue_detail`

**GET/POST**

One hall in full: what it holds, what it comes with, what it costs
to open, and which other spaces it shares its floor with.

| Param | Required | Default |
| --- | --- | --- |
| `venue` | yes |  |


## Migration (CSV import)

### `kamra.migrate.preview_import`

**POST**

Dry run: how the file's columns map, which date convention was
detected, and every row that would be skipped - nothing is written.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |
| `preset` | no | `'auto'` |

### `kamra.migrate.run_import`

**POST**

Import the file (see _run_import). Migrated stays are not new
business, so they never reach outbound webhook subscribers.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |
| `preset` | no | `'auto'` |


## Go-live data (companies, opening balances, reconciliation)

### `kamra.golive.csv_template`

**GET/POST** · roles: `Finance`, `Hotel Admin`

The header row of one of Maximus's go-live CSV templates.

| Param | Required | Default |
| --- | --- | --- |
| `kind` | yes |  |

### `kamra.golive.preview_companies`

**POST** · roles: `Finance`

Dry run of the companies file: column mapping, which companies are
new and which already exist (they are updated, never duplicated).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |

### `kamra.golive.run_companies`

**POST** · roles: `Finance`

Create or update each company (an upsert, so a re-run changes
nothing) and, for a company on credit, its city ledger account at this
property with the credit limit.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |

### `kamra.golive.preview_opening`

**POST** · roles: `Finance`

Dry run of the opening-balance file: what each row matched, totals
per category, what is already posted (a re-run skips it) and every row
that can't be posted. Nothing is written.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |

### `kamra.golive.run_opening`

**POST** · roles: `Finance`

Post the opening balances. Each item is posted once: a re-run of the
same file finds it in Maximus and skips it (and says so). Company bills
go in before company credits, so a credit settles the oldest bill.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |

### `kamra.golive.reconcile`

**POST** · roles: `Finance`

Counts and totals in each go-live file against what is now in Maximus,
per category. `ready` is true only when every category matches and no
row of any file was left out - the gate before the hotel goes live.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `opening_csv` | no | `None` |
| `companies_csv` | no | `None` |
| `bookings_csv` | no | `None` |

### `kamra.golive.preview_rooms`

**POST** · roles: `Hotel Admin`

Dry run of the rooms file: which rooms are new, which already exist
(their type, floor and notes are updated, never duplicated).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |

### `kamra.golive.run_rooms`

**POST** · roles: `Hotel Admin`

Create the file's rooms and update the ones that exist. Rows with a
problem are skipped and listed; the rest go in.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |


## Inventory & recipes

### `kamra.inventory.ingredients`

**GET/POST**

The ingredient master - the picker behind the recipe editor.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `active_only` | no | `1` |

### `kamra.inventory.menu_recipe`

**GET/POST**

One dish's recipe, with each line's unit and what the dish's own outlet
has on hand right now - so the editor can say "you have 0.4 kg left".

| Param | Required | Default |
| --- | --- | --- |
| `menu_item` | yes |  |

### `kamra.inventory.recipe_overview`

**GET/POST**

Every dish and whether it has a recipe yet. Dishes without one are not
a problem to be nagged about - most menus will only ever cost their big
movers - but you cannot decide that without seeing the list.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.inventory.save_recipe`

**POST** · roles: `Finance`, `F&B Manager`, `Hotel Admin`

Replace a dish's recipe wholesale. An empty list is valid and means
"this dish never touches inventory" - the optional in the requirement.

| Param | Required | Default |
| --- | --- | --- |
| `menu_item` | yes |  |
| `rows` | yes |  |

### `kamra.inventory.save_ingredient`

**POST**

Create or update one ingredient.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `ingredient_name` | yes |  |
| `uom` | yes |  |
| `category` | no | `None` |
| `cost_per_unit` | no | `0` |
| `gst_rate` | no | `None` |
| `is_active` | no | `1` |
| `name` | no | `None` |

### `kamra.inventory.delete_ingredient`

**POST**

Refuse if it is on a recipe or has history - deleting it would orphan a
recipe or punch a hole in the ledger. Deactivate instead.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.inventory.receive_stock`

**POST**

Goods in. rows = [{ingredient, qty, cost_per_unit?}]. One batch_id ties
the delivery together, which is why this needs no Stock Receipt doctype:
a receipt is just its ledger rows plus a supplier and an invoice number.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | yes |  |
| `rows` | yes |  |
| `supplier` | no | `None` |
| `invoice_no` | no | `None` |

### `kamra.inventory.adjust_stock`

**POST**

The stock take, and the escape hatch for everything this module cannot
know. rows = [{ingredient, counted_qty}] - COUNTS, not deltas, exactly
like laundry's return_items: a human reports what is physically on the
shelf and the system works out its own error.

The note is required on purpose. A write-off with no reason is precisely
the silence this module exists to remove - the same call laundry's
shortage guard makes when it refuses to deliver a short bag unexplained.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | yes |  |
| `rows` | yes |  |
| `note` | yes |  |

### `kamra.inventory.record_wastage`

**POST**

Stock destroyed OUTSIDE a sale: a crate of tomatoes rots, a bottle
breaks. No POS line exists, so only a real ledger row can say it happened.

Note what this is NOT for: food that was cooked and then voided. That
already left the shelf at fire and already has its Consumed row - writing
a Wastage row too would deduct it twice. Use wastage_report() for those.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | yes |  |
| `ingredient` | yes |  |
| `qty` | yes |  |
| `reason_note` | yes |  |

### `kamra.inventory.stock_list`

**GET/POST**

Everything this outlet holds. Stock is per outlet, so there is no such
thing as a merged total across outlets and this never offers one.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | yes |  |
| `status` | no | `None` |

### `kamra.inventory.ingredient_ledger`

**GET/POST**

Where did my paneer go? Newest first, each row carrying the balance it
produced, so the history explains the number on the shelf.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | yes |  |
| `ingredient` | yes |  |
| `limit` | no | `50` |

### `kamra.inventory.low_stock`

**GET/POST**

Everything at or under par, out, or negative - and, for each, the
dishes that use it. That last part is what makes the flag actionable:
"Paneer is out" means nothing until you know it takes Paneer Tikka with
it. We flag and offer; a human decides. Nothing is ever auto-86'd.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | no | `None` |

### `kamra.inventory.wastage_report`

**GET/POST**

Food that was cooked and then binned: lines voided after they fired.

Derived, deliberately. The stock already left at the fire and the Consumed
row is the truth - a second Wastage row would deduct it twice, and a
compensating pair would churn the ledger without changing a balance. This
only asks which of those consumptions turned out to be waste, and what
they cost. reason="Wastage" in the ledger stays reserved for stock
destroyed outside a sale, so SUM(qty_change) always equals reality.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | no | `None` |
| `days` | no | `30` |

### `kamra.inventory.set_menu_availability`

**POST** · roles: `Finance`, `F&B Manager`, `Hotel Admin`

86 a dish, or put it back. This is the ONLY thing that ever pulls an
item off the menu for stock reasons, and a human has to press it.

Nothing auto-86s on a zero balance, deliberately: the count is the least
trustworthy number in the building (see this module's docstring), and a
stale one would silently hide a dish the kitchen can actually cook. The
screen flags what is out and offers the button; the decision stays with
someone who can walk over and look at the shelf.

| Param | Required | Default |
| --- | --- | --- |
| `menu_item` | yes |  |
| `available` | yes |  |

### `kamra.inventory.set_par_level`

**POST**

Where LOW starts for this ingredient at this outlet. Zero = no par.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `outlet` | yes |  |
| `ingredient` | yes |  |
| `par_level` | yes |  |


## Menu bulk import

### `kamra.menu_import.preview_menu_import`

**POST**

Retired. This endpoint raises ValidationError. Manage menus in the point of sale.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |
| `outlet` | no | `None` |

### `kamra.menu_import.run_menu_import`

**POST**

Retired. This endpoint raises ValidationError. Manage menus in the point of sale.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `csv_text` | yes |  |
| `outlet` | no | `None` |
| `update_existing` | no | `1` |

### `kamra.menu_import.menu_template`

**GET/POST**

Retired. This endpoint raises ValidationError. Manage menus in the point of sale.


## Guest ID documents


## Central reservations (chain)

### `kamra.crs.crs_search`

**GET/POST** · roles: `Front Desk`, `Revenue Manager`, `Hotel Admin`, `Maximus Assistant`

Find a room across the chain: for every property the user can access,
the room types with space for these dates and their all-in rate.

| Param | Required | Default |
| --- | --- | --- |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `adults` | no | `2` |
| `children` | no | `0` |

### `kamra.crs.quote_itinerary`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

Price a multi-property trip before booking it: each leg priced by
get_quote (the same engine create_booking uses), rooms free per leg,
and the combined total. legs: [{property, room_type, check_in_date,
check_out_date, adults?, children?, meal_plan?, rate_plan?}].

| Param | Required | Default |
| --- | --- | --- |
| `legs` | yes |  |
| `adults` | no | `2` |
| `children` | no | `0` |
| `company` | no | `None` |

### `kamra.crs.create_itinerary`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Book a trip across properties in one go: one reservation per leg
(each a normal booking at its own property, with its own folio) under
one itinerary reference. All legs book or none do. Quote first with
quote_itinerary. Take one advance for the trip with record_trip_advance,
or per leg with record_advance.

| Param | Required | Default |
| --- | --- | --- |
| `legs` | yes |  |
| `guest_name` | no | `None` |
| `phone` | no | `None` |
| `guest` | no | `None` |
| `adults` | no | `2` |
| `children` | no | `0` |
| `company` | no | `None` |
| `travel_agent` | no | `None` |
| `booked_by_name` | no | `None` |
| `booked_by_phone` | no | `None` |
| `notes` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.crs.add_itinerary_leg`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Add one more stay to an existing trip. It can't overlap a live leg.

| Param | Required | Default |
| --- | --- | --- |
| `itinerary` | yes |  |
| `property` | yes |  |
| `room_type` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `adults` | no | `2` |
| `children` | no | `0` |
| `meal_plan` | no | `None` |
| `rate_plan` | no | `None` |

### `kamra.crs.get_itinerary`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

A trip with its legs in date order: each leg's property, dates,
status, price, advance paid and deposit still due, plus the combined
total (live legs) - what the combined confirmation prints.

| Param | Required | Default |
| --- | --- | --- |
| `itinerary` | yes |  |

### `kamra.crs.list_itineraries`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Recent trips the user can work with (every leg at a property they
may access), newest first, with their legs and status.

| Param | Required | Default |
| --- | --- | --- |
| `search` | no | `None` |
| `limit` | no | `50` |

### `kamra.crs.cancel_itinerary_preview`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`

What cancelling the whole trip would cost now: each leg's own
cancellation_preview (its property's policy) and the total fee. Legs
already checked in or finished can't be cancelled and are listed apart.

| Param | Required | Default |
| --- | --- | --- |
| `itinerary` | yes |  |

### `kamra.crs.cancel_itinerary`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Cancel every confirmed leg of a trip, each through cancel_reservation
so its own property's policy and fee apply (waive_fee=1 waives them all,
logged per leg). All legs cancel or none do. To cancel one leg, call
cancel_reservation on it.

| Param | Required | Default |
| --- | --- | --- |
| `itinerary` | yes |  |
| `reason` | no | `'Guest request'` |
| `note` | no | `None` |
| `waive_fee` | no | `0` |

### `kamra.crs.trip_advance_preview`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

How one advance for the whole trip would be split across its legs,
before taking it: each leg's advance % and amount still due, and its
share. Without an amount, the trip's advance still due. Show this to
the guest or staff, then call record_trip_advance with the same amount.

| Param | Required | Default |
| --- | --- | --- |
| `itinerary` | yes |  |
| `amount` | no | `None` |

### `kamra.crs.record_trip_advance`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Take one advance for the whole trip. The payment is split as
trip_advance_preview shows and each share is recorded through
record_advance on its leg, so every hotel's folio, till and books get
their own part (refunds and cancellation then follow that leg's own
policy). All shares post or none do. A retry with the same
idempotency_key returns the trip without posting again.

| Param | Required | Default |
| --- | --- | --- |
| `itinerary` | yes |  |
| `amount` | yes |  |
| `mode` | no | `'Cash'` |
| `reference` | no | `None` |
| `pin` | no | `None` |
| `idempotency_key` | no | `None` |


## Dashboards

### `kamra.dashboards.property_dashboard`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Night Auditor`, `Hotel Admin`, `Maximus Assistant`

Everything one hotel's dashboard needs, by department. The year on
year comparison is heavy, so only the Dashboard screen asks for it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |
| `with_comparison` | no | `0` |
| `from_date` | no | `None` |

### `kamra.dashboards.portfolio_dashboard`

**GET/POST** · roles: `Finance`, `Revenue Manager`, `Hotel Admin`, `Maximus Assistant`

The chain's central view: headline metrics rolled up across every
property the signed-in user may access, plus a per-property table.

| Param | Required | Default |
| --- | --- | --- |
| `date` | no | `None` |
| `from_date` | no | `None` |
| `period` | no | `None` |

### `kamra.dashboards.owner_snapshot`

**GET/POST** · roles: `Finance`, `Revenue Manager`, `Night Auditor`, `Maximus Assistant`

The owner's phone view of one hotel: the flash for a day (or
from_date..date), what guests and companies still owe (as of now), and
the last few night audits. Read only; the same figures as the flash and
the ledgers. `period` (today, yesterday, month) counts from the
property's business date, never the phone's clock.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |
| `from_date` | no | `None` |
| `period` | no | `None` |


## Reports

### `kamra.reports.void_allowance_report`

**GET/POST** · roles: `Finance`, `Hotel Admin`

Audit trail of every void, allowance (with the manager who approved
it, when one had to) and invoice cancellation on a property, plus
allowances a manager rejected: who reversed what, when, and why. The compliance answer to
"show me every write-off" - read straight from the action log, so it
cannot drift from what actually happened.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `from_date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.reports.manager_flash`

**GET/POST** · roles: `Finance`, `Revenue Manager`, `Night Auditor`, `Maximus Assistant`

The daily flash: performance for the requested date, month to date,
movement, collections by mode, and the 7-day outlook. With from_date,
the day figures, trend, movement and collections cover from_date..date.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |
| `from_date` | no | `None` |

### `kamra.reports.budget_vs_actual`

**GET/POST** · roles: `Finance`, `Revenue Manager`, `Maximus Assistant`

Monthly target vs actual: room revenue, occupancy %, ADR, RevPAR - with
variance. period is 'YYYY-MM' (defaults to the current month).

"Actual" is posted money: Room charges on folios, dated inside the month.
A room night reaches a folio when End of Day (night audit) posts it, so a
stay in-house tonight counts once its night is audited - not before.
Occupancy and RevPAR divide by the room nights elapsed so far (to the
business date), not the whole month, so a month-to-date figure compares
with a monthly occupancy target. `on_books_nights` / `unposted_nights`
say how many sold nights in the same window are still waiting for End
of Day, so a zero is explained rather than mysterious.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `period` | no | `None` |

### `kamra.reports.save_budget`

**POST** · roles: `Revenue Manager`, `Hotel Admin`, `Finance`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `period` | yes |  |
| `room_revenue_target` | no | `0` |
| `occupancy_target` | no | `0` |
| `adr_target` | no | `0` |
| `revpar_target` | no | `0` |

### `kamra.reports.contribution`

**GET/POST** · roles: `Finance`, `Revenue Manager`, `Maximus Assistant`

Who brings the business: revenue + room nights + share + the
commission paid for it (travel agent or OTA), grouped by booking source,
company, travel agent or OTA channel.
by = source | company | travel_agent | channel.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `from_date` | yes |  |
| `to_date` | yes |  |
| `by` | no | `'source'` |

### `kamra.reports.sla_report`

**GET/POST** · roles: `Front Desk`, `Hotel Admin`, `Maximus Assistant`

Operations SLA health from Service Tickets over a window: overall
resolution and breach rates, a breakdown by category and by priority,
and the currently-overdue queue aged by how long it's past its due time.

Time-to-resolve is measured creation -> resolved_on; a ticket counts as
breached if it was resolved after due_by, or is still open past due_by.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `from_date` | yes |  |
| `to_date` | yes |  |


## Night audit report (day, MTD, YTD)

> Read only. Food and beverage come from the restaurant bills; the year starts where the country pack says.

### `kamra.audit_report.night_audit_report`

**GET/POST** · roles: `Finance`, `Revenue Manager`, `Night Auditor`, `Maximus Assistant`

The night audit report for a business date (default: the last one
closed): rooms, food and beverage separately, each outlet, banquets,
meal plans and minibar, other income, for the day, month to date and
year to date, plus each ledger's balance brought and carried forward.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `date` | no | `None` |


## Custom reports (builder, save, email)

> Whitelisted datasets only - no Desk Query Reports or free SQL. Staff can save report definitions in Finance → Reports.

### `kamra.custom_reports.list_report_datasets`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Whitelisted datasets the current user may run on this property.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.custom_reports.list_report_packs`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Department packs with the sections this user may run here.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.custom_reports.run_report_pack`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Run a department pack (id from list_report_packs) for a date range.
format=json (sections of rows) or html (one printable page).
compare=1 (default) adds this-vs-previous totals on each section.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `pack` | yes |  |
| `from_date` | no | `None` |
| `to_date` | no | `None` |
| `format` | no | `'json'` |
| `lang` | no | `'en'` |
| `compare` | no | `1` |

### `kamra.custom_reports.list_custom_reports`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Saved reports visible to this user on the property.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.custom_reports.get_custom_report`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Full saved definition for the builder.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |
| `property` | no | `None` |

### `kamra.custom_reports.save_custom_report`

**POST** · roles: `Finance`, `Hotel Admin`, `System Manager`, `Front Desk`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Create or update a saved custom report definition. lang (en, es, ar)
is the language its scheduled emails go out in.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `title` | yes |  |
| `dataset` | yes |  |
| `columns` | no | `None` |
| `filters` | no | `None` |
| `group_by` | no | `None` |
| `sort` | no | `None` |
| `is_shared` | no | `0` |
| `schedule_frequency` | no | `'Off'` |
| `schedule_time` | no | `'07:00'` |
| `schedule_weekday` | no | `'Mon'` |
| `recipients` | no | `''` |
| `name` | no | `None` |
| `lang` | no | `None` |

### `kamra.custom_reports.delete_custom_report`

**POST** · roles: `Finance`, `Hotel Admin`, `System Manager`, `Front Desk`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Delete a saved report the user can edit.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |
| `property` | no | `None` |

### `kamra.custom_reports.run_custom_report`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Run a saved report or an ad-hoc definition. format=json|csv|html.
compare=1 adds this-vs-previous totals for number columns.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `dataset` | no | `None` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |
| `columns` | no | `None` |
| `filters` | no | `None` |
| `group_by` | no | `None` |
| `sort` | no | `None` |
| `name` | no | `None` |
| `format` | no | `'json'` |
| `lang` | no | `'en'` |
| `compare` | no | `0` |

### `kamra.custom_reports.email_custom_report`

**POST** · roles: `Finance`, `Hotel Admin`, `System Manager`, `Front Desk`, `Revenue Manager`, `Housekeeping`, `Maximus Assistant`, `Night Auditor`, `F&B Manager`

Run a report and email it (CSV or HTML attachment).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `recipients` | yes |  |
| `name` | no | `None` |
| `dataset` | no | `None` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |
| `columns` | no | `None` |
| `filters` | no | `None` |
| `group_by` | no | `None` |
| `sort` | no | `None` |
| `lang` | no | `'en'` |
| `attach_format` | no | `'csv'` |


## Ledgers (trial balance, city ledger / AR, FX desk)

### `kamra.ledger.ledger_balances`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

Four-ledger trial balance for a property (optionally as-of a date).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `business_date` | no | `None` |

### `kamra.ledger.ledger_detail`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

The drill-down under a ledger card: every folio with a balance in that
ledger as of the date (guest, booking, status, company), biggest first.
For AR the company the bill is billed to comes with it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `ledger` | yes |  |
| `business_date` | no | `None` |
| `limit` | no | `2000` |

### `kamra.ledger.journal_by_transaction_code`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

Ledger postings summed by transaction code: for one business date, or
from_date to to_date (both inclusive) when a range is given.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `business_date` | no | `None` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.ledger.financial_activity`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `business_date` | no | `None` |
| `user` | no | `None` |

### `kamra.ledger.city_ledger_transfer`

**POST** · roles: `Finance`, `Front Desk`, `Maximus Assistant`

Move a folio's unpaid balance to the company's city ledger. Runs the
property's credit control: over the credit limit or with overdue bills
it warns, or refuses (CREDIT_BLOCKED) unless Finance or a Hotel Admin
passes `credit_override_reason`. Agents can't override.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `company` | no | `None` |
| `pin` | no | `None` |
| `credit_override_reason` | no | `None` |

### `kamra.ledger.city_ledger_settle`

**POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

Record a company's payment against its city ledger account and clear
the AR it pays. By default it pays the oldest open bills first;
`allocations` ([{folio, amount}]) names the folios instead. Any excess
stays on the account as unapplied credit and settles the company's next
bill. `received_on` is the date the money arrived (the business date
when left out, never later).

An AI agent's payment is not posted: it waits as a Company Payment
Request ({"pending": True, ...}) until Finance confirms it with a PIN
(decide_city_ledger_payment). With the property's "PIN on company
payments" setting on, a desk payment asks for the user's PIN too.

Pass idempotency_key (one per "Record payment" press): a retry with the
same key returns the first result and posts nothing. Two payments on
one account at once run one after the other, so they never both clear
the same bill.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `amount` | yes |  |
| `mode` | no | `'Bank Transfer'` |
| `reference` | no | `None` |
| `allocations` | no | `None` |
| `idempotency_key` | no | `None` |
| `received_on` | no | `None` |
| `pin` | no | `None` |

### `kamra.ledger.decide_city_ledger_payment`

**POST** · roles: `Finance`, `Hotel Admin`

Confirm or reject a company payment an agent recorded. Confirming
needs the Finance user's own PIN every time and posts exactly what was
proposed: the amount, mode, reference, received date and the bills it
clears. If one of those bills was paid since, it is refused; reject it
and record the payment again. A rejection needs a note. AI agents never
decide.

| Param | Required | Default |
| --- | --- | --- |
| `request` | yes |  |
| `approve` | no | `1` |
| `note` | no | `''` |
| `pin` | no | `None` |

### `kamra.ledger.reverse_city_ledger_payment`

**POST** · roles: `Finance`, `Hotel Admin`

Undo a company payment: a bounced cheque, or money put on the wrong
account. Posts the opposite AR leg for every bill the payment cleared
(those bills are owed again, with their old due dates), takes back any
credit it left unapplied, and logs the reason. A payment is reversed
once; AI agents can't reverse.

| Param | Required | Default |
| --- | --- | --- |
| `payment` | yes |  |
| `reason` | no | `None` |
| `reason_code` | no | `None` |
| `pin` | no | `None` |

### `kamra.ledger.set_city_ledger_dispute`

**POST** · roles: `Finance`, `Hotel Admin`

Mark a company bill as disputed (or clear it). A disputed bill gets no
payment reminders and does not count towards the overdue credit block;
it stays on the account, in aging and on statements, flagged.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `folio` | yes |  |
| `disputed` | no | `1` |
| `note` | no | `None` |

### `kamra.ledger.city_ledger_aging`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Front Desk`, `Night Auditor`, `Maximus Assistant`

Every company's AR at the property, aged by due date (not_due,
d1_30, d31_60, d61_90, d90p and their sum `overdue`). The invoice-age
keys (current, b30, b60, b90, b90p) are kept for older callers.

While the ERP keeps the receivables these are its Customer receivables
(a Payment Entry there is seen), never this app's City Ledger Entry rows.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.ledger.city_ledger_history`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Front Desk`, `Maximus Assistant`

Everything that ever moved on one company's account, oldest first, with
the running balance: each bill (and the guest it was for), credit note,
adjustment and payment (with the bills it cleared).

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |

### `kamra.ledger.city_ledger_account`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Front Desk`, `Maximus Assistant`

One company's city ledger: balance, aging, each open bill (oldest
first) and recent payments - what the payment screen needs.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |

### `kamra.ledger.advance_bill_preview`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Pure read-only preview of an advance bill: exact nights, estimated amount, and target folios.

Uses the exact same night selector (_advance_bill_nights) as force_advance_bill.
Never opens a folio, posts charges, takes write locks, rolls back a savepoint, or emits webhooks.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `nights` | no | `'tonight'` |

### `kamra.ledger.force_advance_bill`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Post future room (+ meal) charges ahead of night audit.

nights: 'tonight' | 'entire' | integer string of nights.
Writes one strict Agent Action Log row recording nights, folio, amount,
requested scope, stay dates, and balance before/after; log failure rolls
back the entire posting. Idempotent retries post nothing and log nothing.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `nights` | no | `'entire'` |
| `pin` | no | `None` |

### `kamra.ledger.reverse_unused_nights`

**POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Maximus Assistant`

Recover standing auto-posted night charges outside a reservation's current stay window (§13.1).

Runs stay_window.plan() against the stay's current [check_in_date, check_out_date), then
stay_window.apply() when dry_run=0. Dry run by default (dry_run=1 writes nothing).
Safe to repeat: a second run finds nothing. Enforces the §6 matrix (Front Desk for
unconsumed nights; Finance or Hotel Admin with sign-off for audited nights; KMR-STAY-003
for closed/invoiced folios; works for Checked Out stays with an Open folio).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `confirm_reversal` | no | `None` |
| `reason` | no | `None` |
| `pin` | no | `None` |
| `supervisor_user` | no | `None` |
| `supervisor_pin` | no | `None` |
| `dry_run` | no | `1` |

### `kamra.ledger.generate_proforma`

**POST**

A pro forma bill: an estimate, never an invoice. For a stay still in
progress (Checked In, or Confirmed with a deposit folio) it adds the
nights check-out will post as `projected_lines` (each projected: True)
and an `estimate` of posted + projected - worked out by the writer
check-out uses, in a savepoint that is always rolled back, so nothing
is posted. include_projected=0 prints the posted folio only.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `notes` | no | `None` |
| `include_projected` | no | `1` |

### `kamra.ledger.issue_credit_note`

**POST**

Credit an issued invoice. Credit notes never add up to more than the
invoice (OPERA's Credit Bill credits at most the bill). The folio and
its credit notes are read under lock, the notes with a locking read, so
a credit another desk committed meanwhile is counted (or, on MariaDB
11.8 with innodb_snapshot_isolation, the request is refused with 1020
and tried again) - never credited twice over.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `amount` | yes |  |
| `reason` | yes |  |
| `pin` | no | `None` |

### `kamra.ledger.record_folio_reprint`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `document` | no | `'Guest Folio'` |
| `reason` | no | `None` |
| `internal_number` | no | `None` |

### `kamra.ledger.folio_reprint_details`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Read a saved revision with the accounting reference visible to the current reader.

| Param | Required | Default |
| --- | --- | --- |
| `reprint` | yes |  |

### `kamra.ledger.folio_history`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `query` | no | `None` |
| `status` | no | `None` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.ledger.batch_post_charge`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

Post the same charge to many folios (group / event).

| Param | Required | Default |
| --- | --- | --- |
| `folios` | yes |  |
| `charge_type` | yes |  |
| `amount` | yes |  |
| `description` | no | `None` |
| `pin` | no | `None` |

### `kamra.ledger.batch_print_folios`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `folios` | yes |  |

### `kamra.ledger.quick_checkout`

**POST** · roles: `Front Desk`, `Night Auditor`, `Maximus Assistant`

Check out and close the guest folio in one step. check_out settles the
stay the one way: the stay's Company folio moves to the city ledger when
the company has credit (a group's master bill is settled with the
group), and the guest's
own folio must already be paid - liquor and extras are never billed to
the company.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `pin` | no | `None` |

### `kamra.ledger.group_checkout`

**POST** · roles: `Front Desk`, `Maximus Assistant`

Quick-checkout every Checked In reservation on a group, or only the
`reservations` picked on the rooming list.

| Param | Required | Default |
| --- | --- | --- |
| `group` | yes |  |
| `pin` | no | `None` |
| `reservations` | no | `None` |

### `kamra.ledger.list_exchange_rates`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`, `Night Auditor`, `Revenue Manager`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `currency` | no | `None` |

### `kamra.ledger.upsert_exchange_rate`

**POST** · roles: `Finance`, `Hotel Admin`

Set the cash desk buy/sell rates for the business date. Rates are
home-currency units per 1 foreign unit. A rate typed in here is Manual
and wins over a fetched (Online) one for the same day: a later fetch
leaves it alone.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `currency` | yes |  |
| `buy_rate` | no | `None` |
| `sell_rate` | no | `None` |
| `service_tax_pct` | no | `None` |
| `max_exchange` | no | `None` |

### `kamra.ledger.fetch_exchange_rates`

**POST** · roles: `Finance`, `Hotel Admin`

Fetch today's market rates for the property's listed currencies
(Settings, Finance, Exchange rates) and store them for the business
date: buy = mid less the margin, sell = mid plus it. A Manual rate
already set for today is kept.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.ledger.currency_calculator`

**GET/POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `currency` | yes |  |
| `fx_amount` | yes |  |
| `direction` | no | `'Buy'` |

### `kamra.ledger.post_exchange`

**POST** · roles: `Front Desk`, `Finance`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `currency` | yes |  |
| `fx_amount` | yes |  |
| `direction` | no | `'Buy'` |
| `folio` | no | `None` |
| `guest` | no | `None` |
| `pin` | no | `None` |

### `kamra.ledger.payment_rate`

**GET/POST** · roles: `Front Desk`, `Finance`, `Night Auditor`, `Maximus Assistant`

Resolve the Finance-published settlement rate for this property's open business day.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `currency` | yes |  |
| `amount` | no | `None` |
| `folio` | no | `None` |
| `reservation` | no | `None` |

### `kamra.ledger.folio_in_currency`

**GET/POST** · roles: `Front Desk`, `Finance`, `Night Auditor`, `Maximus Assistant`

A folio's total and balance shown in another currency, at today's
rate. Display only: the bill and tax invoice stay in home currency.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |
| `currency` | yes |  |

### `kamra.ledger.exchange_history`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Maximus Assistant`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `business_date` | no | `None` |

### `kamra.ledger.list_reason_codes`

**GET/POST** · roles: `Front Desk`, `Finance`, `F&B Manager`, `Maximus Assistant`, `Revenue Manager`

| Param | Required | Default |
| --- | --- | --- |
| `category` | no | `None` |


## Company credit (payment terms, credit limit, overdue check)

> Credit control is enforced inside check_out, create_booking and city_ledger_transfer; these endpoints explain and configure it.

### `kamra.credit.company_credit_status`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Night Auditor`, `Revenue Manager`, `Maximus Assistant`

The credit check for billing `amount` more to a company, without
doing anything: what the booking dialog shows before a company stay is
booked. `applies` is False for a company not on credit.

| Param | Required | Default |
| --- | --- | --- |
| `company` | yes |  |
| `property` | yes |  |
| `amount` | no | `0` |

### `kamra.credit.checkout_credit_preview`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

Before check-out: the credit check for each company the stay's bills
would move to, so the desk can warn, or ask Finance / a Hotel Admin to
override a block. Check-out re-runs the same check itself.

Check-out first posts any night not yet on the folio, so the preview
does the same inside a savepoint it rolls back - the amounts match
what check-out will move, and nothing is written.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.credit.company_credit_terms`

**GET/POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Revenue Manager`

A company's credit terms at one property: limit, credit days and
what it owes (for the corporate account editor).

| Param | Required | Default |
| --- | --- | --- |
| `company` | yes |  |
| `property` | yes |  |

### `kamra.credit.set_company_credit_terms`

**POST** · roles: `Finance`, `Hotel Admin`

Set a company's credit limit (0 = no limit) and payment terms at one
property: `use_default_credit_days` 1 follows the property's default
payment terms; 0 uses `credit_days` as given (0 = due on the invoice
date). Creates its city ledger account if it has none. Logged with
before / after.

| Param | Required | Default |
| --- | --- | --- |
| `company` | yes |  |
| `property` | yes |  |
| `credit_limit` | no | `None` |
| `credit_days` | no | `None` |
| `use_default_credit_days` | no | `None` |


## Company statements (print, email; daily payment reminders)

### `kamra.statements.company_statement`

**GET/POST** · roles: `Finance`, `Hotel Admin`

One company's statement at its property: open bills with invoice
date, due date, days overdue and amounts, unapplied credit, recent
payments, totals and aging by due date. format=html returns the
printable page (print or save as PDF from the browser).

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `format` | no | `'json'` |
| `lang` | no | `'en'` |

### `kamra.statements.email_company_statement`

**POST** · roles: `Finance`, `Hotel Admin`

Email a company its statement (HTML attachment). Without recipients
it goes to the company's billing contact email.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `recipients` | no | `None` |
| `lang` | no | `'en'` |

### `kamra.statements.email_statements_bulk`

**POST** · roles: `Finance`, `Hotel Admin`

Email several companies at once: their statement (kind=statement) or
their month-end bill for `month` (kind=monthly). Each goes to the
company's billing contact through the single-account functions, so the
same checks and Activity log apply. Accounts with no billing email are
skipped and named; the sending runs in the background.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `accounts` | yes |  |
| `kind` | no | `'statement'` |
| `month` | no | `None` |
| `lang` | no | `'en'` |

### `kamra.statements.company_monthly_bill`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

A company's month-end bill: every bill of the month with its invoice
number, taxable value and tax, the company's payments, and the balance
brought and carried forward. format=html returns the printable page.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `month` | yes |  |
| `format` | no | `'json'` |
| `lang` | no | `'en'` |

### `kamra.statements.email_monthly_bill`

**POST** · roles: `Finance`, `Hotel Admin`

Email a company its month-end bill (HTML attachment). Without
recipients it goes to the company's billing contact email.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `month` | yes |  |
| `recipients` | no | `None` |
| `lang` | no | `'en'` |


## Accounts receivable (account setup, invoices on an account, transfers)

> Bills land on the city ledger above; credit control runs on every new invoice.

### `kamra.receivables.ar_accounts`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Front Desk`, `Maximus Assistant`

Every AR account at the property with its contact and position - the
receivables list. Aging and balance come from city_ledger_aging so the
two screens always agree.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.receivables.guests_owing`

**GET/POST** · roles: `Finance`, `Front Desk`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

Guest bills still owed after the stay ended: departed, no-show or
cancelled with a balance (a no-show fee, a bill left open).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.receivables.save_ar_account`

**POST** · roles: `Finance`, `Hotel Admin`

Open a company's AR account at a property, or edit it (`account`).
One open account per company per property - checkout bills into it.
The account number is the company's reference on statements and must
be unique at the property. Opening an account puts the company on
credit (Corporate Account.credit_allowed), since that is what it is for.

On an edit, a field left out (None) keeps its value; an empty string
clears it. A create retried with the same `idempotency_key` returns the
account it opened instead of failing.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `company` | no | `None` |
| `account_number` | no | `None` |
| `credit_limit` | no | `None` |
| `use_default_credit_days` | no | `None` |
| `credit_days` | no | `None` |
| `billing_address` | no | `None` |
| `restricted` | no | `None` |
| `restricted_reason` | no | `None` |
| `account` | no | `None` |
| `idempotency_key` | no | `None` |

### `kamra.receivables.create_ar_invoice`

**POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

Bill a company directly, without a stay. `lines` is
[{charge_type, description, amount, qty, gst_rate}]: amount is the unit
price before tax, the tax rate must be one of the property's, and F&B or
alcohol lines take the hotel's own rate whatever is sent. Credit control
runs as at checkout. Returns the invoice number and the account's new
balance.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `lines` | yes |  |
| `reference` | no | `None` |
| `credit_override_reason` | no | `None` |

### `kamra.receivables.ar_invoice`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Front Desk`, `Maximus Assistant`

One AR bill's lines and totals, whether it came from a stay or was
raised on the account - what the invoice drawer shows and prints.

| Param | Required | Default |
| --- | --- | --- |
| `folio` | yes |  |

### `kamra.receivables.transfer_ar_invoice`

**POST** · roles: `Finance`, `Hotel Admin`

Move what is still owed on one bill to another company's account at
the same property. What was already paid stays with the first account;
the bill keeps its invoice number and invoice date, so it ages from when
it was really raised. Credit control on the receiving company is not
re-run - finance is choosing who pays.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |
| `folio` | yes |  |
| `to_account` | yes |  |
| `reason` | no | `None` |


## Accounts payable (vendors, supplier bills, approval, payments)

> Finance and Hotel Admin enter vendors and bills; only Hotel Admin approves and pays.

### `kamra.payables.vendors`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

Every vendor at the property with what the hotel still owes them,
aged by due date - the payables list.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `include_disabled` | no | `0` |

### `kamra.payables.save_vendor`

**POST** · roles: `Finance`, `Hotel Admin`

Add a supplier at the property, or edit one (`vendor`). Names are
unique per property, so a bill can name its vendor by name.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `vendor_name` | yes |  |
| `expense_category` | no | `None` |
| `payment_terms_days` | no | `30` |
| `tax_id` | no | `None` |
| `contact_name` | no | `None` |
| `phone` | no | `None` |
| `email` | no | `None` |
| `notes` | no | `None` |
| `disabled` | no | `0` |
| `vendor` | no | `None` |

### `kamra.payables.create_vendor_bill`

**POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

Enter a supplier's bill. `amount` is before tax; the tax is
amount x `tax_rate` %. The due date is the bill date plus the vendor's
payment terms unless `due_date` is given. The bill then waits for a
Hotel Admin to approve it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `vendor` | yes |  |
| `bill_date` | yes |  |
| `amount` | yes |  |
| `tax_rate` | no | `0` |
| `expense_category` | no | `None` |
| `bill_number` | no | `None` |
| `due_date` | no | `None` |
| `description` | no | `None` |

### `kamra.payables.approve_vendor_bill`

**POST** · roles: `Hotel Admin`

Approve a bill so it can be paid.

| Param | Required | Default |
| --- | --- | --- |
| `bill` | yes |  |

### `kamra.payables.pay_vendor_bill`

**POST** · roles: `Finance`, `Hotel Admin`

Record a payment against an approved bill: all of it or part. It
can't be more than the bill still owes. This records the payment; it
does not move money in a till (cash from the till is petty cash).

| Param | Required | Default |
| --- | --- | --- |
| `bill` | yes |  |
| `amount` | yes |  |
| `mode` | no | `'Bank Transfer'` |
| `reference` | no | `None` |
| `payment_date` | no | `None` |

### `kamra.payables.cancel_vendor_bill`

**POST** · roles: `Finance`, `Hotel Admin`

Cancel a bill entered by mistake. A bill with payments on it can't
be cancelled.

| Param | Required | Default |
| --- | --- | --- |
| `bill` | yes |  |
| `reason` | yes |  |

### `kamra.payables.vendor_bill`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

One bill with its payments.

| Param | Required | Default |
| --- | --- | --- |
| `bill` | yes |  |

### `kamra.payables.vendor_bills`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

Bills at the property, most urgent first. `status` is "open"
(not paid or cancelled, the default), "all", or one status.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `status` | no | `'open'` |
| `vendor` | no | `None` |
| `limit` | no | `500` |

### `kamra.payables.payables_aging`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

What the hotel owes each vendor, aged by due date: not_due, d1_30,
d31_60, d61_90, d90p and their sum `overdue`, plus totals.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |


## Management books (next days of cash, P&L, balance sheet)

> Read-only management views. Not statutory accounts.

### `kamra.books.cash_forecast`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

Money expected in and out over the next `days` days (5, 15 or 30;
default 5), day by day from today, with a running position and
subtotals by week.

In: company (city ledger) bills falling due, what departing guests
still owe, advance deposits due from arrivals. Out: supplier bills
falling due, drafts awaiting approval included and flagged `draft`.
Anything already overdue is counted today. `opening` is
the cash and bank to start from; without it, the cash in open tills.
Read-only.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `days` | no | `5` |
| `opening` | no | `None` |

### `kamra.books.profit_and_loss`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

A management P&L for the period, before tax: revenue by department
(rooms, food and beverage, banquets, other, less allowances) and
expenses (approved supplier bills by category on their bill date, petty
cash by category, cash paid out from the tills). Credit notes on
closed bills count under allowances. Not statutory accounts: payroll, depreciation and anything
paid outside Maximus are not in it.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `from_date` | yes |  |
| `to_date` | yes |  |

### `kamra.books.balance_sheet`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Maximus Assistant`

What is owed to the hotel and what it owes, as of a date (default
today): guest ledger and city ledger against advance deposits and
supplier bills, plus cash in open tills when the date is today. Tax
collected this month is shown for reference, not in the totals: Maximus
does not record tax paid to the government. Not a full balance sheet:
the bank, fixed assets, loans and equity are not in Maximus.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `as_of` | no | `None` |


## Night audit (End of Day checklist, audit pack)

### `kamra.night_audit.night_audit_precheck`

**GET/POST**

The night audit checklist for the property's current business date.
Read-only. Each check: key, title, severity (block | warn | info),
count, items (with reservation / folio / room / guest / amount /
outlet and bill no where they apply) and a suggested action. A manual
audit refuses while a blocking check has items, unless each one is
acknowledged with a reason (run_night_audit acknowledge=[keys], note).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.night_audit.night_audit_pack`

**GET/POST**

The saved audit pack of one Night Audit Run. Missing packs answer
has_pack: false with a message; rebuild_audit_pack can recreate them.

| Param | Required | Default |
| --- | --- | --- |
| `audit` | yes |  |

### `kamra.night_audit.rebuild_audit_pack`

**POST**

Rebuild and save the printable audit pack for a completed run.
Use when the automatic night left has_pack false, or to refresh the
pack. Does not re-post charges or roll the business date.

| Param | Required | Default |
| --- | --- | --- |
| `audit` | yes |  |
| `rebuild_reason` | no | `None` |

### `kamra.night_audit.recover_stuck_business_date`

**POST** · roles: `Finance`, `Hotel Admin`, `Night Auditor`, `Maximus Assistant`

Advance the business date when a completed audit exists for the
current date but the roll did not stick. Never re-posts room nights.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.night_audit.night_audit_history`

**GET/POST**

Night Audit Runs of a property, newest first, with whether each has a
saved audit pack. from_date/to_date narrow it to business dates in that
range (a year of nights fits under the cap).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `limit` | no | `20` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |

### `kamra.night_audit.night_audit_schedule`

**GET/POST** · roles: `Finance`, `Hotel Admin`, `Night Auditor`

The automatic night audit at a glance: on or off, the next run on the
property clock (None = manual only), the business date and the last 30
runs, scheduled and manual, from the Night Audit Log.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.night_audit.eod_session`

**POST**

Open (or resume) End of Day for the property's current business date:
the draft run that keeps the wizard's progress, every pre-check and
the step list with each step's status (pending, done, blocked). With
`audit`, a finished run is shown at its final reports.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `audit` | no | `None` |

### `kamra.night_audit.eod_progress`

**POST**

Save the wizard's place: the current step (1-based), a step's status
(`key` + `status`: done | skipped | pending) and the manager notes.
A blocked step cannot be marked done - acknowledge it first.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `step` | no | `None` |
| `status` | no | `None` |
| `key` | no | `None` |
| `notes` | no | `None` |
| `business_date` | no | `None` |

### `kamra.night_audit.eod_acknowledge`

**POST**

Acknowledge a blocking check with a reason so End of Day can go on.
Who and when are recorded on the run and in the Activity log.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `key` | yes |  |
| `reason` | yes |  |
| `expected_evidence` | no | `None` |
| `business_date` | no | `None` |

### `kamra.night_audit.no_show_preview`

**GET/POST**

What marking this arrival a no-show will do, for the confirm step on
Today, the reservation and End of Day: the fee the policy posts (pre-tax
and with tax, the same numbers apply_no_show posts) or why there is none,
what is already paid, and the credit left for the guest afterwards with
the property's default for it (refund or keep).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.night_audit.eod_mark_no_show`

**POST**

Mark an arrival that did not come a No Show now - from Today, the
reservation or End of Day - with the property's no-show fee policy
applied exactly as the audit applies it (fee posted on the business
date, or waived for an OTA booking). The room is free at once: the
channels get a push and open desk screens refresh. `credit` is what the
guest paid beyond the fee; settle it with settle_no_show_credit.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `reason` | no | `None` |

### `kamra.night_audit.settle_no_show_credit`

**POST** · roles: `Front Desk`, `Finance`, `Hotel Admin`, `Maximus Assistant`

A no-show paid more than its fee: refund the rest to the guest (the
refund writer, so till and ledger move) or keep it as a forfeited
deposit, with a reason. Same roles as a folio refund.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `action` | yes |  |
| `reason` | yes |  |
| `mode` | no | `None` |
| `pin` | no | `None` |

### `kamra.night_audit.eod_overview`

**GET/POST**

Manage End of Day: one row per property the user can access - the
business date, the property's local time, arrivals and departures
pending, open cashiers and POS bills, and the number of blockers.


## Activity ledger

### `kamra.agents_api.activity_feed`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Maximus Assistant`

The one ledger: every action anyone took - human or AI - newest first.
actor_kind filters to "human" or "agent".

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |
| `actor_kind` | no | `None` |
| `action_type` | no | `None` |
| `limit` | no | `50` |
| `start` | no | `0` |

### `kamra.agents_api.activity_detail`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Maximus Assistant`

Everything one ledger row knows  -  including the before/after
snapshots that are too heavy for the feed.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.agents_api.staff_sign_ins`

**GET/POST** · roles: `Hotel Admin`, `Finance`, `System Manager`

Who signed in to and out of Maximus, newest first: the sign-in and sign-out records (Activity Log), limited to this property's staff. Only
what the platform already stores is shown - who, when, in or out, and whether
the attempt worked. IP addresses are left out.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `limit` | no | `50` |
| `start` | no | `0` |
| `user` | no | `None` |


## Settings hub (module settings)

### `kamra.settings.rate_plan_readiness`

**GET/POST** · roles: `Hotel Admin`, `Front Desk`, `Revenue Manager`

Readiness check for switching on `rate_plan_required`: reports the
property's default plan and lists active/future reservations without a
rate plan. Existing reservations are never repriced when toggled.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.settings.menu_masters`

**GET/POST** · roles: `Finance`, `Front Desk`, `Night Auditor`, `F&B Manager`, `Revenue Manager`, `Maximus Assistant`

Allergen tags, prep stations, courses and category suggestions for
the Menu form and kitchen display. Edited under Settings → F&B → Menu
master lists. Also the property's rate categories for the Rate Plans
form (Settings → Revenue → Complimentary and house use).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.settings.settings_schema`

**GET/POST** · roles: `Front Desk`, `Finance`, `Revenue Manager`, `Housekeeping`, `Housekeeping Supervisor`, `F&B Manager`

Every settings page this user may see for the property, with current
values. Pages they can't change come back read-only (can_edit=False).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.settings.save_settings`

**POST** · roles: `Finance`, `Revenue Manager`, `Housekeeping Supervisor`, `F&B Manager`

Change some settings on one module page. Validates every key against
the registry, refuses keys from another module, and writes one
Activity log row with the before/after values.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `module` | yes |  |
| `changes` | yes |  |
| `door_lock_secret` | no |  |

### `kamra.settings.set_module_enabled`

**POST** · roles: `Hotel Admin`

Switch one module on or off for the property.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `module` | yes |  |
| `enabled` | yes |  |


## UI languages (which languages sign-in, staff and guests are offered)

> The list is the whole site. English stays on. Nothing saved means every shipped language is on.

### `kamra.languages.enabled_ui_languages` <Badge type='tip' text='public' />

**GET/POST**

Language codes sign-in, the staff app and guest pages may offer.

English is always included. With nothing saved, every shipped language
is included.

### `kamra.languages.set_disabled_ui_languages`

**POST**

Switch UI languages off for the whole site. Hotel Admin.

`disabled` is a JSON list of language codes to hide. English is ignored.
A shipped language left off this list stays on, including one added
after the list was last saved.

| Param | Required | Default |
| --- | --- | --- |
| `disabled` | no | `None` |


## Rooms (room board, room detail and history, insights)

> Read-only. Room changes go through set_housekeeping_status, the room block endpoints, check_in / check_out and move_reservation.

### `kamra.rooms.rooms_board`

**GET/POST**

Every room of the property as a tile: housekeeping status, who is in
it, who arrives or leaves today, whether it is out of service, and its
open housekeeping task. One call, a fixed number of queries.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.rooms.room_detail`

**GET/POST**

Everything about one room right now: what it is, its status, who is
in it (with the balance), who arrives next, whether it is held out of
service, and its open housekeeping work.

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |

### `kamra.rooms.room_availability`

**GET/POST**

This room, night by night: booked (by whom), held out of service, or
free. Same overlap rules as the tape chart and the block guard (the
check-out night is free; a day-use stay holds its own date).

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `start_date` | no | `None` |
| `days` | no | `14` |

### `kamra.rooms.room_history`

**GET/POST**

Who stayed in this room lately (nights, room revenue), who cleaned
and checked it and when, its service tickets, and the guests moved in
or out of it.

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `limit` | no | `15` |

### `kamra.rooms.room_insights`

**GET/POST**

Per-room numbers for the last `days` nights (7, 30, 90, 180 or 365,
up to yesterday): room nights sold and occupancy, room revenue posted to
folios, out-of-service nights, and how long cleans take. Cached for a
few minutes (refresh=1 recomputes); one query per measure, never one
per room.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `days` | no | `30` |
| `refresh` | no | `0` |
| `from_date` | no | `None` |
| `to_date` | no | `None` |


## Floors (Admin > Rooms: Add rooms)

> Hotel Admin. add_rooms with preview=1 only reports what it would create.

### `kamra.floors.add_rooms`

**GET/POST** · roles: `Hotel Admin`

Create rooms start..end on a floor (numbers that already exist are
skipped). preview=1 only reports what would happen. Admin > Rooms >
Add rooms.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `floor` | yes |  |
| `room_type` | yes |  |
| `start` | yes |  |
| `end` | yes |  |
| `prefix` | no | `''` |
| `preview` | no | `0` |


## Today layout (per-user widgets, hotel default)

### `kamra.today_layout.get_today_layout`

**GET/POST**

The layout this person sees on Today, and where it came from
("user", "property" or "default").

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |

### `kamra.today_layout.save_today_layout`

**POST**

Save this person's own Today layout.

| Param | Required | Default |
| --- | --- | --- |
| `layout` | yes |  |
| `property` | no | `None` |

### `kamra.today_layout.reset_today_layout`

**POST**

Drop this person's own layout: back to the hotel default.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |

### `kamra.today_layout.save_today_layout_default`

**POST** · roles: `Hotel Admin`

Hotel Admin: the layout everyone at this property sees until they
customise their own. Pass no layout to go back to the built-in one.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `layout` | no | `None` |


## Desk procedures (check-out, check-in and other SOPs)

### `kamra.sop.get_sop`

**GET/POST** · roles: `Front Desk`, `Maximus Assistant`, `Hotel Admin`

Return evaluated SOP steps for a procedure.

context is optional JSON (checkout_context shape for key=checkout). When
omitted, steps return as todo with template tips only.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `key` | yes |  |
| `context` | no | `None` |

### `kamra.sop.list_sops`

**GET/POST** · roles: `Hotel Admin`, `System Manager`, `Front Desk`, `Maximus Assistant`

List SOP templates for the settings editor.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.sop.get_sop_template`

**GET/POST** · roles: `Hotel Admin`, `System Manager`

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |

### `kamra.sop.save_sop_template`

**POST** · roles: `Hotel Admin`, `System Manager`

Create or update an SOP template and its steps.

| Param | Required | Default |
| --- | --- | --- |
| `name` | no | `None` |
| `property` | no | `None` |
| `key` | no | `None` |
| `title` | no | `None` |
| `active` | no | `1` |
| `steps` | no | `None` |

### `kamra.sop.seed_sop_templates`

**POST** · roles: `Hotel Admin`, `System Manager`

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |


## Housekeeping occupancy, turndown and assignment

### `kamra.housekeeping.report_hk_occupancy`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `hk_occupancy` | yes |  |

### `kamra.housekeeping.get_hk_discrepancies`

**GET/POST**

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.housekeeping.resolve_hk_discrepancy`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `resolution_note` | yes |  |

### `kamra.housekeeping.get_turndown_queue`

**GET/POST**

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.housekeeping.set_turndown_status`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `room` | yes |  |
| `status` | yes |  |

### `kamra.housekeeping.auto_assign_housekeeping_tasks`

**POST**

Allocate each open task once, preferring a section's current attendant.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `business_date` | yes |  |
| `attendants` | yes |  |
| `max_credits_per_attendant` | yes |  |
| `preview` | no | `0` |


## Guided check-in (steps, who did each, room-charges permission)

> The check-in checklist identifies outstanding steps. Complete all steps required by the property before checking the guest in.

### `kamra.checkin.retry_revocation`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `operation_id` | yes |  |

### `kamra.checkin.key_operation`

**POST**

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `operation` | yes |  |

### `kamra.checkin.checkin_flow`

**GET/POST**

Everything the guided check-in shows, in one round trip: the steps
(required or optional, done, skipped or to do, and who did them), plus
what each step screen needs.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.checkin.check_in_readiness`

**GET/POST** · roles: `Front Desk`, `Night Auditor`, `Finance`, `Hotel Admin`, `Maximus Assistant`

Read-only: which check-in steps are done, whether check_in would go
through now (room assigned), and which soft-required steps are still
open to finish later. Agents read this; they cannot do the desk's
steps for it.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.checkin.complete_checkin_step`

**POST**

The desk marks a step done (a confirm-only step, or the review of
what the guest sent online). Refused while what the step stands for is
not true yet - an ID still missing, a deposit not taken.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `step` | yes |  |
| `note` | no | `None` |

### `kamra.checkin.skip_checkin_step`

**POST**

Skip a step to finish later. Only the room cannot be skipped.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `step` | yes |  |
| `reason` | no | `None` |

### `kamra.checkin.save_guest_details`

**POST**

Correct the primary guest's contact and ID details at the desk, or
keep what an ID scan read. Only what is passed changes; an ID type must
be one the country recognises.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `phone` | no | `None` |
| `email` | no | `None` |
| `id_type` | no | `None` |
| `id_number` | no | `None` |
| `nationality` | no | `None` |
| `date_of_birth` | no | `None` |
| `gender` | no | `None` |
| `id_expiry_date` | no | `None` |
| `address_line` | no | `None` |
| `city` | no | `None` |

### `kamra.checkin.confirm_billing`

**POST**

The desk confirms who pays (OTA, guest, company, group).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `payer` | yes |  |
| `note` | no | `None` |

### `kamra.checkin.assign_checkin_room`

**POST**

Keep the assigned room, or put the guest in another free room of
the booked type. Upgrades and downgrades (a different type, maybe a
new price) go through the room move screen (room_move_preview +
move_reservation), which also records who assigned the room.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `room` | no | `None` |

### `kamra.checkin.sign_registration_card`

**POST**

The guest signs the registration card on screen (stored like the
online signature) or on the printed card (on_paper=1).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `signature` | no | `None` |
| `on_paper` | no | `0` |

### `kamra.checkin.issue_keys`

**POST**

Record the keys handed to the guest, and who handed them. With a
connected lock system the keys are made by it as soon as the guest is
checked in (now, if already in house); with no lock system the desk
encodes the cards at the encoder and notes the card numbers here.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `key_count` | no | `1` |
| `key_cards` | no | `None` |

### `kamra.checkin.log_checkin_requests`

**POST**

Quick requests at check-in become service tickets (one each); a free
note is kept on the step and, if given alone, raised as one ticket.
`prices` ({request: amount}) bills a paid request (an extra bed, an
airport drop) to the stay, by the hotel's tax rules and billing rules.

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `requests` | no | `None` |
| `note` | no | `None` |
| `prices` | no | `None` |

### `kamra.checkin.set_room_charges`

**POST** · roles: `Front Desk`, `Night Auditor`, `Finance`, `Hotel Admin`

May the guest charge outlets, laundry and minibar to the room? POS,
laundry and minibar postings check this flag. Changeable later in the
stay by the desk or finance (logged).

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |
| `allowed` | no | `1` |
| `reason` | no | `None` |

### `kamra.checkin.early_checkin_fee_preview`

**GET/POST**

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |

### `kamra.checkin.door_key_audit`

**GET/POST**

| Param | Required | Default |
| --- | --- | --- |
| `reservation` | yes |  |


## Staff & access

### `kamra.staff.staff_roles`

**GET/POST**

The roles a person can hold, and whether the caller may hand each out.

### `kamra.staff.list_staff`

**GET/POST**

Everyone with a Maximus role who can reach this property.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.staff.save_staff`

**POST**

Add a person, or change an existing person's roles, property access,
job title and whether they can sign in. Your own record: name only.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `email` | yes |  |
| `full_name` | yes |  |
| `roles` | yes |  |
| `properties` | no | `None` |
| `enabled` | no | `1` |
| `send_welcome` | no | `0` |
| `job_title` | no | `None` |

### `kamra.staff.role_matrix`

**GET/POST**

Per role, the settings pages it may change (admins: all of them).


## Outbound webhooks (subscriptions, delivery log)

> Hotel Admin / System Manager. Events are signed with HMAC-SHA256 - see the Integrations page.

### `kamra.webhooks.webhook_events`

**GET/POST** · roles: `Hotel Admin`

The events a webhook can subscribe to.

### `kamra.webhooks.list_webhooks`

**GET/POST** · roles: `Hotel Admin`

This property's webhook subscriptions (never the secrets).

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |

### `kamra.webhooks.save_webhook`

**POST** · roles: `Hotel Admin`

Create or update a subscription. A new one gets a signing secret,
returned once in `secret` - store it on the receiving side now.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `url` | yes |  |
| `events` | yes |  |
| `label` | no | `None` |
| `active` | no | `1` |
| `name` | no | `None` |

### `kamra.webhooks.rotate_webhook_secret`

**POST** · roles: `Hotel Admin`

Issue a new signing secret (returned once); the old one stops working.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |
| `property` | no | `None` |

### `kamra.webhooks.delete_webhook`

**POST** · roles: `Hotel Admin`

Remove a subscription and its delivery log.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |
| `property` | no | `None` |

### `kamra.webhooks.webhook_deliveries`

**GET/POST** · roles: `Hotel Admin`

The delivery log, newest first.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `webhook` | no | `None` |
| `status` | no | `None` |
| `limit` | no | `50` |

### `kamra.webhooks.delivery_detail`

**GET/POST** · roles: `Hotel Admin`

One delivery with the exact payload that was (or will be) sent.

| Param | Required | Default |
| --- | --- | --- |
| `delivery` | yes |  |

### `kamra.webhooks.resend_delivery`

**POST** · roles: `Hotel Admin`

Send a delivery again now - same event id, so the receiver can tell
it is the same event.

| Param | Required | Default |
| --- | --- | --- |
| `delivery` | yes |  |

### `kamra.webhooks.send_test_event`

**POST** · roles: `Hotel Admin`

Send a signed `ping` to one endpoint right now and report the result.

| Param | Required | Default |
| --- | --- | --- |
| `name` | yes |  |
| `property` | no | `None` |


## External POS (room charges from a third-party POS)

> For a POS Integrator service user. ticket_id makes every posting idempotent.

### `kamra.pos_interface.pos_room_lookup`

**GET/POST**

In-house stays matching a room number and/or the guest's last name.
Only checked-in guests, only this property, only what a cashier needs to
confirm the charge: room, guest name, reservation and departure date.
Ask with a room or a last name (2+ letters) - never the whole list.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room` | no | `None` |
| `last_name` | no | `None` |

### `kamra.pos_interface.room_charge_credit`

**GET/POST**

Credit shared by the checked-in guest's billing windows, including outstanding closed bills.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `reservation` | yes |  |
| `pos_profile` | no | `None` |

### `kamra.pos_interface.verify_room_charge`

**GET/POST**

Read-only room-charge eligibility lookup for POS tills.

Pass the posting description, ticket reference and tax rate for the ticket being checked.
Returns a neutral shape with guest match(es), posting_allowed, no_post,
limit, balance, available, currency, charge_amount (in property currency),
override_required, reason_code, and reason. Supports room number, surname
prefix (no wildcards), or explicit reservation, and rejects house accounts
and cross-property lookups.

| Param | Required | Default |
| --- | --- | --- |
| `property` | no | `None` |
| `room` | no | `None` |
| `surname` | no | `None` |
| `last_name` | no | `None` |
| `reservation` | no | `None` |
| `amount` | no | `None` |
| `currency` | no | `None` |
| `pos_profile` | no | `None` |
| `charge_type` | no | `'Food & Beverage'` |
| `is_alcohol` | no | `0` |
| `transaction_code` | no | `None` |
| `description` | no | `None` |
| `ticket_ref` | no | `None` |
| `tax_rate` | no | `0` |
| `tip_amount` | no | `0` |

### `kamra.pos_interface.pos_post_room_charge`

**POST**

Post one POS ticket to an in-house guest's bill.

`ticket_id` is the idempotency key: the same ticket again returns the
first posting with duplicate=true. Name the stay by room (number or id)
and/or reservation. Pass `transaction_code` to post under a specific
revenue code (Simphony-OPERA mapping); otherwise `is_alcohol=1` uses
the property's beverage transaction code (default 2010). The routing
and billing rules choose the folio by transaction code. Over-limit or
No Post stays refuse unless accompanied by a verified duty-manager
approval, which is audited on both sides.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `ticket_id` | yes |  |
| `amount` | yes |  |
| `description` | yes |  |
| `room` | no | `None` |
| `reservation` | no | `None` |
| `charge_type` | no | `'Food & Beverage'` |
| `is_alcohol` | no | `0` |
| `tax_rate` | no | `0` |
| `outlet_name` | no | `None` |
| `currency` | no | `None` |
| `override_approval` | no | `None` |
| `override_token` | no | `None` |
| `override_reason` | no | `None` |
| `pos_profile` | no | `None` |
| `reference_name` | no | `None` |
| `transaction_code` | no | `None` |
| `tip_amount` | no | `0` |


## Service accounts (scoped keys for connected apps)

> IT only. A key reaches only its scopes and properties; see Connected apps.

### `kamra.service_accounts.list_scopes`

**GET/POST** · roles: `System Manager`, `Administrator`

### `kamra.service_accounts.list_service_accounts`

**GET/POST** · roles: `System Manager`, `Administrator`

### `kamra.service_accounts.create_service_account`

**POST** · roles: `System Manager`, `Administrator`

A new service account. The secret is shown once, here.

| Param | Required | Default |
| --- | --- | --- |
| `account_name` | yes |  |
| `scopes` | yes |  |
| `properties` | yes |  |

### `kamra.service_accounts.rotate_service_account_key`

**POST** · roles: `System Manager`, `Administrator`

A new secret; the old one stops working now. Shown once.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |

### `kamra.service_accounts.revoke_service_account`

**POST** · roles: `System Manager`, `Administrator`

Stop the account at once: its user is disabled and its secret
replaced, so the next call with the old key fails to sign in.

| Param | Required | Default |
| --- | --- | --- |
| `account` | yes |  |


## Connected apps (connect, pair, disconnect, property profile)

> pair is the one allow_guest endpoint here, rate-limited and logged; see Connected apps.

### `kamra.apps.preview`

**GET/POST** · roles: `System Manager`, `Administrator`

The consent step: what the app is and what it asks for.

| Param | Required | Default |
| --- | --- | --- |
| `app_url` | yes |  |

### `kamra.apps.connect`

**POST** · roles: `System Manager`, `Administrator`

Approve an app: a service account with exactly these scopes and
properties, a registry entry, its redirect address, and a one-time
pairing code (shown once).

| Param | Required | Default |
| --- | --- | --- |
| `app_url` | yes |  |
| `scopes` | yes |  |
| `properties` | yes |  |

### `kamra.apps.new_pairing_code`

**POST** · roles: `System Manager`, `Administrator`

A fresh code for an app that has not paired yet; the old one stops.

| Param | Required | Default |
| --- | --- | --- |
| `app_id` | yes |  |

### `kamra.apps.disconnect`

**POST** · roles: `System Manager`, `Administrator`

Off at once: the service account is revoked, the redirect address and
the staff tokens issued through it go, and the tile disappears.

| Param | Required | Default |
| --- | --- | --- |
| `app_id` | yes |  |

### `kamra.apps.list_apps`

**GET/POST** · roles: `System Manager`, `Administrator`

### `kamra.apps.set_trust`

**POST** · roles: `System Manager`, `Administrator`

IT: allow unsigned (self-hosted) apps, and/or replace the list of
trusted publisher keys (base64 Ed25519 public keys).

| Param | Required | Default |
| --- | --- | --- |
| `unsigned` | no | `None` |
| `keys` | no | `None` |

### `kamra.apps.pair` <Badge type='tip' text='public' />

**POST**

The one unauthenticated endpoint: the app trades its one-time code for
its key and secret. Every attempt that gets past the rate limit is in the
Agent Action Log. A refused attempt gets HTTP 403 and
{"error": "invalid_code"}.

| Param | Required | Default |
| --- | --- | --- |
| `code` | yes |  |
| `app_id` | yes |  |

### `kamra.apps.my_apps`

**GET/POST**

Paired apps in the switcher for the signed-in person: admins see every
one, staff the ones whose manifest names one of their roles. Apps whose
manifest sets "switcher": false are left out.

### `kamra.apps.property_profile`

**GET/POST**

Read-only branding and locale for one property: name, logo, address,
tax ID, currency, language, time zone, check-in and check-out times.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |


## Public (no auth - booking page, check-in)

> These endpoints are public and rate-limited. Check-in endpoints require the opaque link token for the reservation.

### `kamra.public_api.catalog_index` <Badge type='tip' text='public' />

**GET/POST**

Entry point for /book  -  how many properties, sites, or listings to show.

Several properties live: mode "properties" lists them, and the guest
picks one - /book?property=&lt;slug> (or /stay/&lt;slug>) calls back with
that property's slug and gets its own sites / listings / catalog.

| Param | Required | Default |
| --- | --- | --- |
| `property_slug` | no | `None` |

### `kamra.public_api.resolve_slug` <Badge type='tip' text='public' />

**GET/POST**

Resolve /stay/:slug to a listing or multi-listing site.

| Param | Required | Default |
| --- | --- | --- |
| `slug` | yes |  |

### `kamra.public_api.start_social_login` <Badge type='tip' text='public' />

**POST**

Issue a fresh authorization URL for the selected, currently enabled provider.

| Param | Required | Default |
| --- | --- | --- |
| `provider` | yes |  |

### `kamra.public_api.site_info` <Badge type='tip' text='public' />

**GET/POST**

Public site metadata for the login/boot screen.

demo_mode identifies the seeded playground for the authenticated shell.
Local demo sign-in also requires the site to allow password login.
The login screen and bug reports use the public version.

### `kamra.public_api.default_property` <Badge type='tip' text='public' />

**GET/POST**

Which Property the public booking engine (``/book``) should show.

Each Maximus deploy is single-tenant: one site = one hotel/villa. The
frontend used to hardcode the demo property name, which only worked
on the seeded demo site and broke the booking engine on every other
tenant (``Property &lt;name> not found`` / permission error for Guest).

Picks the Property with booking_engine_enabled=1; if none are flagged
(fresh install) or several are, falls back to the first Property so
the page still renders instead of hanging on a guest permission error.

### `kamra.public_api.showcase` <Badge type='tip' text='public' />

**GET/POST**

Everything the public booking page needs to render.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `listing_slug` | no | `None` |
| `location_slug` | no | `None` |

### `kamra.public_api.search_stay` <Badge type='tip' text='public' />

**GET/POST**

Availability + real quoted price per room type for the stay.

Each available row also carries `plans`: the stay quoted room only
(first) and with each meal plan, so the page lists real totals per plan. A valid
`voucher_code` discounts every quote, and each plan then keeps its
undiscounted `list_amount` for the strike-through; an invalid one is
ignored here (check_voucher tells the guest why).

`child_ages` (e.g. [3, 8, 13]) lets each room type's age bands decide who
is free, a child or an adult; without it `children` are all children.
Each row says whether the room type can take the party: `available`, a
`reason` when it cannot, and `needs_confirmation` when the party is above
what it sleeps but within the extra guests it allows by arrangement.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `adults` | no | `2` |
| `children` | no | `0` |
| `listing_slug` | no | `None` |
| `location_slug` | no | `None` |
| `pets` | no | `0` |
| `child_ages` | no | `None` |
| `voucher_code` | no | `None` |

### `kamra.public_api.precheckin_info` <Badge type='tip' text='public' />

**GET/POST**

Stay summary for the pre-arrival check-in page.

| Param | Required | Default |
| --- | --- | --- |
| `token` | yes |  |

### `kamra.public_api.precheckin_submit` <Badge type='tip' text='public' />

**POST**

Submit the registration details and record consent for this reservation.

| Param | Required | Default |
| --- | --- | --- |
| `token` | yes |  |
| `id_type` | yes |  |
| `id_number` | yes |  |
| `email` | no | `''` |
| `nationality` | no | `''` |
| `address_line` | no | `''` |
| `city` | no | `''` |
| `eta` | no | `''` |
| `special_requests` | no | `''` |
| `signature` | no | `''` |
| `consent` | no | `0` |
| `id_image` | no | `''` |
| `address_image` | no | `''` |
| `occupants` | no | `''` |
| `billing_address` | no | `''` |

### `kamra.public_api.precheckin_upload_id` <Badge type='tip' text='public' />

**POST**

The guest photographs their ID during pre-arrival check-in.

Deliberately NOT the general file-upload endpoint. That endpoint would need the
site-wide `allow_guests_to_upload_files` setting, which opens
unauthenticated upload to the whole site; on its guest branch it sets
ignore_permissions and never sees a token, so it cannot tell whether this
guest owns this booking; and it takes is_private from the client - i.e.
it trusts the browser to protect an Aadhaar scan. Here the token is the
gate, the rate limit is real, and privacy is not negotiable.

Optional by design: nothing downstream requires a document. A guest with
a cracked camera or a bad lobby connection must still be able to
pre-register, so the submit gate never mentions this.

| Param | Required | Default |
| --- | --- | --- |
| `token` | yes |  |
| `data` | yes |  |

### `kamra.public_api.laundry_info` <Badge type='tip' text='public' />

**GET/POST**

Laundry price list + stay context for the in-stay guest page.
Read-only  -  the guest sees what things cost, never a folio.

| Param | Required | Default |
| --- | --- | --- |
| `token` | yes |  |

### `kamra.public_api.request_guest_laundry` <Badge type='tip' text='public' />

**POST**

In-house guest asks housekeeping to pick their laundry up. Written on
the guest's behalf by the governed agent  -  the guest never touches pricing
or the folio; staff count and price the bag at the door (status
'Requested', exactly where a staff-logged pickup lands).

| Param | Required | Default |
| --- | --- | --- |
| `token` | yes |  |
| `notes` | no | `''` |
| `express` | no | `0` |

### `kamra.public_api.cart_quote` <Badge type='tip' text='public' />

**POST**

Quote live inventory and prices for all cart rooms, in input order.

Each line carries room_type, check_in_date, check_out_date, adults and
children. Optional fields are child_ages, meal_plan, rate_plan, pets,
voucher_code and upsells (a list of published Experience names).
The total and its tax use the property's currency precision.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `lines` | yes |  |

### `kamra.public_api.create_multi_room_booking` <Badge type='tip' text='public' />

**POST**

Create all cart reservations in one transaction and return their reference.

Accepts the same lines as cart_quote. The response includes the group
reference for a multi-room booking and one pre-check-in token per
confirmed reservation. Supply a unique idempotency_key of 16 to 128 letters,
digits, underscores or hyphens. Reuse that key only to retry the same checkout.

Pass the complete cart_quote the guest accepted as expected_quote. A missing
or changed quote returns price_changed=true and the refreshed quote. Show it
and obtain confirmation before submitting again. A completed checkout replays
its original prices and references with the current reservation statuses.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `lines` | yes |  |
| `guest_name` | yes |  |
| `phone` | yes |  |
| `email` | no | `''` |
| `special_requests` | no | `''` |
| `marketing_consent` | no | `0` |
| `idempotency_key` | yes |  |
| `expected_quote` | no | `None` |

### `kamra.public_api.book` <Badge type='tip' text='public' />

**POST**

Create a Website booking. An existing guest profile is reused when
both the phone and the full name match; staff verify at check-in.
The advance owed is computed from the property's
current payment policy and snapshotted onto the booking.

Instant mode (default): Confirmed when nothing is due now, else
Pending Payment with a hold window. Request to Book: Requested (no
inventory) until the host approves. A party above what the room sleeps,
within the extra guests it allows, is also Requested: the host confirms
the sleeping arrangement and agrees the price for them.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `room_type` | yes |  |
| `check_in_date` | yes |  |
| `check_out_date` | yes |  |
| `guest_name` | yes |  |
| `phone` | yes |  |
| `email` | no | `''` |
| `adults` | no | `2` |
| `children` | no | `0` |
| `meal_plan` | no | `''` |
| `special_requests` | no | `''` |
| `addons` | no | `None` |
| `voucher_code` | no | `''` |
| `idempotency_key` | no | `''` |
| `pets` | no | `0` |
| `child_ages` | no | `None` |
| `marketing_consent` | no | `0` |

### `kamra.public_api.access_info` <Badge type='tip' text='public' />

**GET/POST**

Guest access instructions when gates pass (precheckin token).

| Param | Required | Default |
| --- | --- | --- |
| `token` | yes |  |

### `kamra.public_api.check_voucher` <Badge type='tip' text='public' />

**GET/POST**

Live promo-code feedback on the booking page. Never throws - returns
{ok, message, discount_type, value} so the guest sees a friendly note.

| Param | Required | Default |
| --- | --- | --- |
| `property` | yes |  |
| `code` | yes |  |
| `nights` | no | `1` |

### `kamra.public_api.hosting_enquiry` <Badge type='tip' text='public' />

**POST**

Hosting / implementation enquiry from the public hosting site. Stored first (a lead is
never lost even without SMTP), then a best-effort email to the team.

Leads are System Manager-only and purged after
``hosting_enquiry_retention_months`` (default 24) unless status is Won.

| Param | Required | Default |
| --- | --- | --- |
| `full_name` | yes |  |
| `email` | yes |  |
| `phone` | no | `''` |
| `property_name` | no | `''` |
| `rooms` | no | `0` |
| `city` | no | `''` |
| `message` | no | `''` |
| `country` | no | `''` |
| `interest` | no | `''` |
