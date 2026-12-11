"""Booking-time fixed nightly prices on the property's posting and tax basis."""

import math
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import cint, getdate, now_datetime

from kamra import approval_policy, erp_bridge, pricing
from kamra.business_date import get_business_date
from kamra.settings import get_setting


class RateVarianceConfirmationRequired(frappe.ValidationError):
	"""A hand-entered fixed rate differs from the published rate by more than
	rate_variance_confirm_pct; review the home equivalent and pass
	confirm_rate_variance=1 (or fixed_rate_confirm_variance=1)."""


def _non_negative_setting(property, key) -> Decimal:
	raw = get_setting(property, key, 0)
	dec = _finite_non_negative_rate(raw)
	return dec if dec is not None else Decimal(0)


def _fmt_currency_amount(amount, currency) -> str:
	rounded = pricing.round_rate_amount(amount, 0, "Nearest", currency)
	return format(rounded, ",f")


def _format_signed_decimal(val: Decimal, digits: int) -> str:
	text = f"{val:+,.{digits}f}"
	if "." in text:
		text = text.rstrip("0").rstrip(".")
	return text


def _fmt_signed_pct(pct, *, threshold=None) -> str:
	if pct is None:
		return "0"
	d = Decimal(str(pct))
	if not d.is_finite() or d == 0:
		return "0"
	t = Decimal(str(threshold)) if threshold is not None else Decimal(0)
	boundary = None
	if t > 0:
		if d > t:
			boundary = t
		elif d < 0:
			down = -(Decimal(100) * t) / (Decimal(100) + t)
			if d < down:
				boundary = down
	if boundary is None:
		text = f"{float(d):+,.1f}"
		return text[:-2] if text.endswith(".0") else text
	for digits in (1, 2, 3, 4):
		rounded = d.quantize(Decimal(10) ** -digits, rounding=ROUND_HALF_UP)
		if (d > 0 and rounded > boundary) or (d < 0 and rounded < boundary):
			return _format_signed_decimal(rounded, digits)
	return _format_signed_decimal(d.quantize(Decimal("0.0001"), rounding=ROUND_UP), 4)


EXTENSION_RATE_POLICIES = ("Carry agreed price", "Current rate")


def extension_rate_policy(property: str) -> str:
	val = get_setting(property, "extension_rate_policy", "Carry agreed price")
	return val if val in EXTENSION_RATE_POLICIES else "Carry agreed price"


def stamp_agreed_fields(doc, terms: dict | None) -> None:
	"""Mirror agreed terms onto read-only Reservation fields without touching custom_tariff_*."""
	if not isinstance(terms, dict) or not terms.get("currency"):
		doc.agreed_currency = None
		doc.agreed_amount = 0
		doc.agreed_basis = None
		doc.agreed_fx_rate = 0
		doc.agreed_fx_date = None
		return
	basis = terms.get("basis")
	doc.agreed_currency = terms.get("currency") or None
	doc.agreed_amount = float(terms.get("amount") or 0)
	doc.agreed_basis = basis if basis in ("gross", "net") else None
	doc.agreed_fx_rate = float(terms.get("fx_rate") or 0)
	doc.agreed_fx_date = terms.get("fx_date") or None


def desk_agreed_home_amount(doc, desk_agreed: dict) -> Decimal:
	"""Return the posting-basis home nightly amount for a desk-agreed stay."""
	if desk_agreed.get("home_amount") is not None:
		return Decimal(str(desk_agreed["home_amount"]))
	home = pricing.property_currency(doc.property)
	currency = (desk_agreed.get("currency") or home).strip().upper()
	amount = Decimal(str(desk_agreed.get("amount") or 0))
	fx = Decimal(str(desk_agreed.get("fx_rate") or 1))
	value = pricing.round_rate_amount(amount * fx, 0, "Nearest", home) if currency != home else amount
	inclusive = pricing.rates_include_tax(doc.property)
	places = pricing.night_rate_places(doc.property)
	basis = desk_agreed.get("basis") or ("gross" if inclusive else "net")
	return _entry(doc.property, pricing.billing_room_type(doc), value, basis, inclusive, places)


def format_extension_limit_refusal(*, date: str, currency: str, amount, cut_pct, limit_pct) -> str:
	amount_text = _fmt_currency_amount(amount, currency)
	pct_text = f"{round(float(cut_pct), 2):g}"
	limit_text = f"{float(limit_pct):g}"
	return _(
		"KMR-RATE-004: Night {0}'s published price rose; keeping the agreed {1} {2} is a {3}% cut, "
		"over the desk's {4}%. A manager signs it off with their PIN, or price the added night at "
		"the current rate. Nothing was changed."
	).format(str(date), currency, amount_text, pct_text, limit_text)


def format_fixed_rate_memo(contract_tariff, home_currency):
	parsed = frappe.parse_json(contract_tariff) or {}
	terms = parsed.get("agreed_override") or parsed.get("desk_agreed") or {}
	currency = terms.get("currency")
	if not currency or currency == home_currency or not terms.get("fx_rate"):
		return None
	fx = format(Decimal(str(terms["fx_rate"])), ",f")
	if "." in fx:
		fx = fx.rstrip("0").rstrip(".")
	amount = pricing.round_rate_amount(terms["amount"], 0, "Nearest", currency)
	return _("Quoted {0} {1} @ {2}").format(currency, format(amount, ",f"), fx)


def check_inputs(property, inputs):
	from kamra.group_blocks import group_rate

	if approval_policy.is_agent_origin():
		frappe.throw(_("An AI agent can't agree a rate on its own."), frappe.PermissionError)
	group = inputs.get("group_booking")
	if (any(inputs.get(key) not in (None, "", 0, "0", [], {}, "[]", "{}") for key in
	        ("night_prices", "voucher_code", "ota_total", "discount_type", "discount_value",
	         "discount_currency", "discount_reason", "discount_note", "night_discounts", "fixed_rate"))
	    or (group and group_rate(group, inputs["room_type"]))):
		frappe.throw(_("A fixed rate replaces discounts and typed prices; use one."))


def posting_terms(property, currency, day, home):
	if currency == home:
		return Decimal(1), str(day), None
	quote = pricing.posting_fx_rate(property, currency, day)
	if not quote:
		frappe.throw(_("No {0} exchange rate is available for {1}. Add an approved selling rate in Currency Exchange, or quote in {2}.").format(currency, day, home))
	fx, date = quote
	source = None
	if frappe.db.exists("DocType", "Currency Exchange"):
		filters = dict(from_currency=currency, to_currency=home, for_selling=1, date=date, exchange_rate=fx)
		state = pricing.workflow_state_field("Currency Exchange")
		if state:
			filters[state] = "Approved"
		source = frappe.db.get_value("Currency Exchange", filters, "name")
	return Decimal(str(fx)), date, source


def _bridged_tax_basis(property):
	"""Return (tax_basis_dict | None, error_reason | None) from the ERP tax bridge."""
	before = len(getattr(frappe.local, "message_log", None) or [])
	try:
		tax = pricing.tax_basis(property)
	except Exception as exc:
		if getattr(frappe.local, "message_log", None):
			del frappe.local.message_log[before:]
		return None, str(exc).strip() or type(exc).__name__
	if not isinstance(tax, dict):
		return None, None
	return tax, None


def _finite_non_negative_rate(raw) -> Decimal | None:
	"""Parse a tax rate into a finite non-negative Decimal, rejecting empty/bool/NaN/Infinity."""
	if raw is None or isinstance(raw, bool):
		return None
	text = str(raw).strip()
	if not text:
		return None
	try:
		dec = Decimal(text)
	except (InvalidOperation, ValueError):
		return None
	if not dec.is_finite() or dec < 0:
		return None
	try:
		flt_val = float(dec)
	except (OverflowError, ValueError):
		return None
	if not math.isfinite(flt_val) or flt_val < 0:
		return None
	return dec


def _options_tax_basis(property):
	if not erp_bridge.erp_determines_tax():
		return None
	tax, _err = _bridged_tax_basis(property)
	prop_inclusive = bool(pricing.rates_include_tax(property))
	determined = bool(tax and tax.get("determined"))
	rate = 0.0
	if determined:
		dec = _finite_non_negative_rate(tax.get("rate"))
		if dec is None:
			determined = False
		elif dec > 0 and tax.get("inclusive") is not None and bool(cint(tax.get("inclusive"))) != prop_inclusive:
			determined = False
		else:
			rate = float(dec)
	return {
		"label": str(tax.get("label") or "") if determined and tax else "",
		"rate": rate,
		"inclusive": prop_inclusive,
		"determined": determined,
	}


def _entry(property, room_type, home_amount, basis, inclusive, places):
	if basis not in ("gross", "net"):
		frappe.throw(_("Choose gross or net for the fixed rate."))
	value = home_amount
	prop_inclusive = bool(inclusive)
	if erp_bridge.erp_determines_tax():
		tax, error_reason = _bridged_tax_basis(property)
		determined = bool(tax and tax.get("determined"))
		slab = None
		if determined:
			slab = _finite_non_negative_rate(tax.get("rate"))
			if slab is None:
				determined = False
		if determined and slab > 0 and tax and tax.get("inclusive") is not None and bool(cint(tax.get("inclusive"))) != prop_inclusive:
			if prop_inclusive:
				frappe.throw(
					_(
						"KMR-RATE-003: This property is set to tax-inclusive rates, but the ERP sales tax template is tax-exclusive. "
						"Ask Finance to align the property's tax setting and sales tax template. "
						"Nothing was booked."
					)
				)
			frappe.throw(
				_(
					"KMR-RATE-003: This property is set to tax-exclusive rates, but the ERP sales tax template is tax-inclusive. "
					"Ask Finance to align the property's tax setting and sales tax template. "
					"Nothing was booked."
				)
			)
		if (basis == "gross") != prop_inclusive:
			if not determined:
				reason = (
					error_reason
					or (str(tax.get("reason") or "").strip() if isinstance(tax, dict) else "")
					or _("tax basis not determined")
				)
				if prop_inclusive:
					frappe.throw(
						_(
							"KMR-RATE-003: This property's tax comes from the ERP and its rate could not be read ({0}). "
							"Enter the rate tax-inclusive, or ask Finance to fix the property's sales tax template. "
							"Nothing was booked."
						).format(reason)
					)
				frappe.throw(
					_(
						"KMR-RATE-003: This property's tax comes from the ERP and its rate could not be read ({0}). "
						"Enter the rate tax-exclusive, or ask Finance to fix the property's sales tax template. "
						"Nothing was booked."
					).format(reason)
				)
			factor = Decimal(1) + slab / Decimal(100)
			value = home_amount * factor if prop_inclusive else home_amount / factor
	elif (basis == "gross") != prop_inclusive:
		rt = frappe.get_cached_doc("Room Type", room_type)
		slab = pricing.room_gst_rate(property, rt, value)
		for _attempt in range(2):
			factor = 1 + Decimal(str(slab)) / 100
			value = home_amount * factor if prop_inclusive else home_amount / factor
			next_slab = pricing.room_gst_rate(property, rt, value)
			if slab == next_slab:
				break
			slab = next_slab
		else:
			frappe.throw(_("This net rate sits on a tax-slab boundary; enter the rate including tax."))
	return pricing.entry_rate(value, 0, False, places)


def _desk_tariff_lower(card, manager, cut, increase):
	return bool(card.get("tariff") and not manager and cut > 0 and increase == 0)


def plan_fixed_rate(property, room_type, rate_plan, check_in_date, check_out_date, *, amount,
                    currency, basis, adults, children, meal_plan, business_date=None,
                    company=None, group_booking=None, extra_beds=0, reason_code=None, **quote_options):
	from kamra.api import _can_set_rate, desk_limit_pct, rate_plan_discount_eligible
	from kamra.packages import meal_element_package, split_package_night

	if approval_policy.is_agent_origin():
		frappe.throw(_("An AI agent can't agree a rate on its own."), frappe.PermissionError)
	try:
		amount = Decimal(str(amount))
	except InvalidOperation:
		amount = Decimal(0)
	if not amount.is_finite() or amount <= 0:
		frappe.throw(_("Enter the new nightly rate."))
	home = pricing.property_currency(property)
	day = business_date or get_business_date(property)
	currency = (currency or home).strip().upper()
	fx, date, source = posting_terms(property, currency, day, home)
	places = pricing.night_rate_places(property)
	inclusive = pricing.rates_include_tax(property)
	basis = basis or ("gross" if inclusive else "net")
	value = amount
	if currency != home:
		amount = pricing.round_rate_amount(amount, 0, "Nearest", currency)
		value = pricing.round_rate_amount(amount * fx, 0, "Nearest", home)
	entry = _entry(property, room_type, value, basis, inclusive, places)
	if entry <= 0:
		frappe.throw(_("Enter the new nightly rate."))
	args = (property, room_type, check_in_date, check_out_date, int(adults), int(children), meal_plan, rate_plan)
	q = pricing.quote(*args, agreed_rate=float(entry), company=company, **quote_options)
	card = pricing.quote_with_contract(*args, company=company, group_booking=group_booking,
	                                   extra_beds=extra_beds, **quote_options)
	meal = meal_element_package(frappe.get_doc("Meal Plan", meal_plan), property) if meal_plan else None
	party = frappe._dict(property=property, check_in_date=check_in_date, check_out_date=check_out_date,
	                     adults=int(adults), children=int(children))
	rails = frappe.get_all("Rate Guardrail", filters={"property": property, "disabled": 0},
	                       fields=["room_type", "floor_price", "days_of_week"])
	cut = increase = difference = Decimal(0)
	max_variance_ratio = worst_published = Decimal(0)
	worst_variance_pct = None
	has_positive_published = False
	has_zero_published = False
	floor = False
	rows = []
	# Use the same taxable rate and rounding remainder that apply_quote locks on insert.
	stay = frappe.get_doc(dict(doctype="Reservation", property=property, meal_plan=meal_plan,
	                           adults=int(adults), children=int(children)))
	locked_rows = stay.quote_night_rows(q)
	for n, ref, locked in zip(q["nightly"], card["nightly"], locked_rows, strict=True):
		day = n["date"]
		gst = Decimal(str(n.get("room_gst_rate", n["gst_rate"])))
		published = Decimal(str(ref["sold_room_gross"])) if inclusive and "sold_room_gross" in ref else pricing.entry_rate(
			ref.get("planned_rate", ref.get("quoted_base_rate", ref["rate"])), ref["gst_rate"], inclusive, places)
		if published > 0:
			pct = Decimal(100) * (published - entry) / published
			cut, increase = max(cut, pct), max(increase, -pct)
			signed_var = -pct
			ratio_pct = (
				Decimal(100) * (entry - published) / published
				if entry >= published
				else Decimal(100) * (published - entry) / entry
			)
			if not has_positive_published or ratio_pct > max_variance_ratio:
				has_positive_published = True
				max_variance_ratio = ratio_pct
				worst_variance_pct = signed_var
				worst_published = published
		else:
			has_zero_published = True
		difference += max(0, published - entry)
		rail = pricing.rail_for_day(rails, room_type, getdate(day).strftime("%a").lower())
		floor |= bool(rail and rail.floor_price and entry < Decimal(str(rail.floor_price)))
		levy, levy_tax = (Decimal(str(n.get(k, 0))) for k in ("levy_net", "levy_tax"))
		accommodation = entry - levy - (levy_tax if inclusive else 0)
		carved = Decimal(0)
		net = Decimal(str(n.get("room_net", locked["rate"])))
		tax = Decimal(str(n["room_tax"])) if "room_tax" in n else (
			accommodation - net if inclusive else pricing.entry_rate(net * gst / 100, 0, False, places))
		if meal:
			split = split_package_night(party, meal, net, day, gst_rate=gst,
			                            sold_gross=accommodation if inclusive else None)
			carved = sum((item.get("gross", item["amount"]) for item in split["elements"]
			              if item["included_in_rate"]), Decimal(0))
			if carved >= accommodation:
				frappe.throw(_("The fixed rate {0} is below the breakfast/package included in it ({1}). Raise the rate or choose a room-only plan.").format(entry, carved))
			if carved:
				net = split["room_net"]
				tax = accommodation - carved - net if inclusive else pricing.round_rate_amount(net * gst / 100, 0, "Nearest", home)
		rows.append(dict(date=day, entry=float(entry), net=float(net), tax=float(tax), levy=float(levy),
		                 levy_tax=float(levy_tax), meal_carved=float(carved), published=float(published)))
	manager = _can_set_rate()
	if _desk_tariff_lower(card, manager, cut, increase):
		rate_plan_discount_eligible(card.get("rate_plan") or rate_plan, require=True)
	reason_supervisor = not manager and reason_code and rate_reason(property, reason_code).get("requires_supervisor")
	gate = approval_policy.gate(property, "rates", legacy_required=not manager and
	                            (float(cut) > desk_limit_pct(property) + 0.005 or floor or reason_supervisor),
	                            amount_home=float(difference))
	limit = float(get_setting(property, "desk_rate_raise_limit_pct", 0) or 0)
	variance_threshold = _non_negative_setting(property, "rate_variance_confirm_pct")
	needs_variance_confirmation = bool(
		variance_threshold > 0
		and (has_zero_published or (has_positive_published and max_variance_ratio > variance_threshold))
	)
	if has_zero_published and (not has_positive_published or max_variance_ratio <= variance_threshold):
		worst_published = Decimal(0)
		worst_variance_pct = None
	elif not has_positive_published and rows:
		worst_published = Decimal(str(rows[0]["published"]))
	total = Decimal(str(q["amount_after_tax"]))
	if card.get("tariff"):
		q["tariff"] = card["tariff"]
		q["published_agreed_rate"] = card["agreed_rate"]
	q["agreed_rate"] = float(entry)
	q["fixed_rate"] = dict(currency=currency, amount=float(amount), basis=basis, fx_rate=float(fx),
	                       fx_date=date, fx_source=source, home_currency=home, nightly=rows,
	                       total_home=float(total), total_quote_currency=float(pricing.round_rate_amount(total / fx, 0, "Nearest", currency)),
	                       cut_pct=float(cut), raise_pct=float(increase), needs_supervisor=gate.required,
	                       approval_waived_by_policy=gate.waived, policy_state=gate.policy_state,
	                       raise_allowed=manager or float(increase) <= limit + 0.005, raise_limit_pct=limit,
	                       variance_pct=float(worst_variance_pct) if worst_variance_pct is not None else None,
	                       rate_variance_confirm_pct=float(variance_threshold),
	                       needs_variance_confirmation=needs_variance_confirmation,
	                       variance_published_home=float(worst_published),
	                       variance_entry_home=float(entry))
	return q, gate


def rate_reason(property, reason_code):
	from kamra.api import agreed_rate_reason_categories
	return frappe.db.get_value("Reason Code", {"name": reason_code or "", "disabled": 0,
	                           "category": ["in", agreed_rate_reason_categories(property)]},
	                           ["name", "requires_supervisor"], as_dict=True) or {}


def authorize(property, plan, gate, reason_code, note, supervisor, pin, *, confirm_rate_variance=0):
	from kamra.api import _can_set_rate, _verify_discount_supervisor, agreed_rate_reason_categories
	from kamra.ledger import ensure_default_reason_codes
	if plan.get("needs_variance_confirmation"):
		if not cint(confirm_rate_variance):
			home = plan.get("home_currency") or pricing.property_currency(property)
			cur = plan.get("currency") or home
			amount_text = _fmt_currency_amount(plan.get("amount", 0), cur)
			entry_home = plan.get("variance_entry_home", plan["nightly"][0]["entry"])
			published_home = plan.get("variance_published_home", plan["nightly"][0]["published"])
			home_text = f"{home} {_fmt_currency_amount(entry_home, home)}"
			published_text = f"{home} {_fmt_currency_amount(published_home, home)}"
			variance_pct = plan.get("variance_pct")
			if variance_pct is None or Decimal(str(published_home)) <= 0:
				message = _(
					"KMR-RATE-002: {0} {1} is {2} a night, while the published rate is {3}. "
					"Check the amount and currency, then confirm the rate. Nothing was booked."
				).format(cur, amount_text, home_text, published_text)
			else:
				pct_text = _fmt_signed_pct(variance_pct, threshold=plan.get("rate_variance_confirm_pct"))
				message = _(
					"KMR-RATE-002: {0} {1} is {2} a night, {3}% from the published {4}. "
					"Check the amount and currency, then confirm the rate. Nothing was booked."
				).format(cur, amount_text, home_text, pct_text, published_text)
			frappe.throw(
				message,
				exc=RateVarianceConfirmationRequired,
				title=_("Confirm the nightly rate"),
			)
		plan["variance_confirmed"] = True
	else:
		plan["variance_confirmed"] = False
	if not plan["raise_allowed"]:
		frappe.throw(_("The front desk can lower a stay's rate, not raise it. Ask a Revenue Manager."), frappe.PermissionError)
	difference = sum(max(0, n["published"] - n["entry"]) for n in plan["nightly"])
	if reason_code or any(n["published"] != n["entry"] for n in plan["nightly"]):
		ensure_default_reason_codes()
		code = rate_reason(property, reason_code)
		if not code:
			frappe.throw(_("Pick a {0} reason code for the agreed rate.").format(", ".join(agreed_rate_reason_categories(property))))
		if code.requires_supervisor and not (note or "").strip():
			frappe.throw(_("Enter a note for this fixed rate."))
		if code.requires_supervisor and not _can_set_rate():
			gate = approval_policy.gate(property, "rates", legacy_required=True, amount_home=difference)
	plan.update(policy_state=gate.policy_state, approval_waived_by_policy=gate.waived, needs_supervisor=gate.required)
	approver = None
	if gate.required or (gate.waived and pin):
		approver = _verify_discount_supervisor(property, supervisor, pin,
			amount_home=difference, requester=frappe.session.user)
	return gate, approver


def set_authority(doc, route, cut, increase, cut_limit, raise_limit, approver, code):
	# A positive price on a zero-rate night has no finite percentage increase.
	direction = "raise" if increase is None or increase else "lower" if cut else "same"
	doc.flags.kamra_rate_authority = dict(
		route=route, direction=direction, pct=None if increase is None else float(increase or cut),
		limit_pct=float(raise_limit if direction == "raise" else cut_limit), approver=approver, reason_code=code or None)


def night_discount(day, published, target, currency, tariff, home):
	terms = pricing.contract_night_tariff(tariff, day, allow_stepped=True)
	value = Decimal(str(published)) - Decimal(str(target))
	# Keep the requested posting amount exact when the contract currency
	# cannot express it at its minor-unit precision.
	if terms and terms[0] == currency and currency != home:
		foreign = pricing.round_rate_amount(value / terms[2], 0, "Nearest", currency)
		if pricing.round_rate_amount(foreign * terms[2], 0, "Nearest", home) == value:
			return dict(date=day, discount_type="Amount", discount_value=float(foreign), discount_currency=currency)
	return dict(date=day, discount_type="Amount", discount_value=float(value), discount_currency=home)


def plan_stay_discount(doc, plan, reason_code):
	from copy import deepcopy
	from kamra.api import _discount_plan, _entry_figures
	from kamra.folio import charged_nights

	home = pricing.property_currency(doc.property)
	snapshot = pricing.saved_contract_tariff(doc)
	currency = pricing.effective_rate_currency(doc.property, contract_tariff=snapshot, rate_plan=doc.rate_plan)
	charged = set(charged_nights(doc.name))
	if doc.nights_cover_stay() and doc.lock_is_current():
		bases = [(str(row.stay_date), _entry_figures(doc.property, row)["entry_base_rate"]) for row in doc.night_rates]
	else:
		# Older stays can predate locked night rows. The discount writer
		# requotes those nights, so take their bases from the same preview.
		bases = [(n["date"], n["entry_base_rate"]) for n in _discount_plan(deepcopy(doc))["nights"]]
	discounts = [night_discount(day, base, plan["agreed_rate"], currency, snapshot, home)
	             for day, base in bases if day not in charged]
	return _discount_plan(doc, reason_code=reason_code, night_discounts=discounts)


def stamp(doc, plan, card, code, note, approver=None, supervisor=None, pin=None):
	from kamra.api import _can_set_rate, _set_discount_inputs, desk_limit_pct

	rows = plan["nightly"]
	snapshot = {}
	if card.get("tariff"):
		snapshot = {"tariff": card["tariff"], "agreed_rate": card["published_agreed_rate"], "company": doc.company}
	terms = booking_terms(plan, code, note)
	doc.flags.kamra_channel_tariff = True
	if _desk_tariff_lower(card, _can_set_rate(), plan["cut_pct"], plan["raise_pct"]):
		doc.contract_tariff = {**snapshot, "desk_agreed": terms}
		stamp_agreed_fields(doc, terms)
		doc.fixed_rate = 0
		doc.agreed_rate = snapshot["agreed_rate"]
		home = plan["home_currency"]
		currency = pricing.effective_rate_currency(doc.property, contract_tariff=snapshot, rate_plan=doc.rate_plan)
		nights = [night_discount(str(n["date"]), n["published"], n["entry"], currency, snapshot, home) for n in rows]
		disc = pricing.normalize_discounts(None, 0, nights, doc.check_in_date, doc.check_out_date,
		                                   property=doc.property, rate_currency=currency)
		_set_discount_inputs(doc, disc, code, 0, supervisor_user=supervisor, supervisor_pin=pin)
		return terms
	set_authority(doc, "booking_fixed_rate", plan["cut_pct"], plan["raise_pct"],
	              desk_limit_pct(doc.property), plan["raise_limit_pct"], approver, code)
	doc.contract_tariff = {**snapshot, "agreed_override": terms}
	stamp_agreed_fields(doc, terms)
	doc.flags.kamra_agreed_rate_override = True
	doc.agreed_rate = rows[0]["entry"]
	doc.auto_price = doc.fixed_rate = 1
	return terms


def booking_terms(plan, code, note):
	rows = plan["nightly"]
	terms = {
		**{key: plan[key] for key in ("currency", "amount", "basis", "fx_rate", "fx_date", "fx_source", "policy_state")},
		"home_amount": rows[0]["entry"], "published_home": sum(n["published"] for n in rows) / len(rows),
		"reason_code": code, "note": note, "set_by": frappe.session.user, "set_at": str(now_datetime()),
	}
	if plan.get("variance_confirmed"):
		terms.update(
			variance_confirmed=True,
			variance_pct=plan.get("variance_pct"),
			rate_variance_confirm_pct=plan.get("rate_variance_confirm_pct"),
		)
	return terms


def record_booking(doc, plan, gate, approver, terms):
	from kamra.savings import log_action
	before = {"nightly": [{"date": row["date"], "published": row["published"]} for row in plan["nightly"]]}
	after = {**terms, "nightly": plan["nightly"]}
	reference = dict(property=doc.property, reference_doctype="Reservation", reference_name=doc.name)
	for night, row in zip(sorted(doc.night_rates, key=lambda n: str(n.stay_date)), plan["nightly"], strict=True):
		if str(night.stay_date) != str(row["date"]):
			raise ValueError("Booked night differs from fixed rate quote")
		if night.rate_code_amount != row["published"]:
			night.db_set("rate_code_amount", row["published"], update_modified=False)
	rationale = ""
	if plan.get("variance_confirmed"):
		home = plan["home_currency"]
		cur = plan["currency"]
		entry_home = plan.get("variance_entry_home", plan["nightly"][0]["entry"])
		published_home = plan.get("variance_published_home", plan["nightly"][0]["published"])
		variance_pct = plan.get("variance_pct")
		if variance_pct is None or Decimal(str(published_home)) <= 0:
			vs_text = f"vs published {home} {_fmt_currency_amount(published_home, home)}"
		else:
			pct_text = _fmt_signed_pct(variance_pct, threshold=plan.get("rate_variance_confirm_pct"))
			vs_text = f"{pct_text}% vs published {home} {_fmt_currency_amount(published_home, home)}"
		rationale = (
			f"Rate variance confirmed (KMR-RATE-002): {cur} {_fmt_currency_amount(plan['amount'], cur)} "
			f"= {home} {_fmt_currency_amount(entry_home, home)}/night "
			f"({vs_text}; threshold {plan.get('rate_variance_confirm_pct', 0)}%)"
		)
	log_action("fixed_rate_set", **reference, strict=True, approver=approver,
	           rationale=rationale, before_snapshot=before, after_snapshot=after)
	# A tariff discount records its waiver in Reservation.on_update.
	if gate.waived and doc.fixed_rate:
		approval_policy.record_waiver(gate, **reference, action="fixed_rate_set",
			reason_code=after["reason_code"], reason=after["note"], before=before, after=after,
			amount=sum(max(0, n["published"] - n["entry"]) for n in plan["nightly"]), currency=plan["home_currency"])


def _enrich_price_currency(row, business_date, warning_days: int, home: str) -> dict:
	is_home = (row.get("currency") or "").strip().upper() == (home or "").strip().upper()
	raw_date = row.get("rate_date") if row.get("rate_date") is not None else row.get("date")
	rate_date = None
	if raw_date:
		try:
			rate_date = str(getdate(raw_date))
		except (TypeError, ValueError):
			rate_date = None
	if is_home:
		biz = str(getdate(business_date)) if business_date else rate_date
		return {**row, "rate_date": biz, "age_days": 0, "stale": False}
	age_days = None
	if rate_date and business_date:
		try:
			age_days = max(0, int((getdate(business_date) - getdate(rate_date)).days))
		except (TypeError, ValueError):
			age_days = None
	stale = bool(warning_days > 0 and age_days is not None and age_days > warning_days)
	return {**row, "rate_date": rate_date, "age_days": age_days, "stale": stale}


def price_currencies(property):
	"""Posting currencies, including unavailable pairs so the desk can explain them."""
	from kamra.ledger import list_exchange_rates
	rates = list_exchange_rates(property)
	home_code = pricing.property_currency(property)
	business_date = rates.get("business_date") or get_business_date(property)
	warning_days = int(_non_negative_setting(property, "fx_stale_warning_days"))
	home = dict(currency=home_code, rate=1, status="Available", date=business_date)
	return [
		_enrich_price_currency(row, business_date, warning_days, home_code)
		for row in (home, *rates["posting_rates"])
	]


def booking_options_for_rates(property):
	from kamra.api import agreed_rate_reason_categories, desk_limit_pct
	from kamra.ledger import ensure_default_reason_codes
	ensure_default_reason_codes()
	variance_pct = _non_negative_setting(property, "rate_variance_confirm_pct")
	stale_warning_days = int(_non_negative_setting(property, "fx_stale_warning_days"))
	return dict(salutations=frappe.get_all("Salutation", pluck="name", order_by="name asc"),
	            price_currencies=price_currencies(property),
	            desk_limit_pct=desk_limit_pct(property), rates_include_tax=pricing.rates_include_tax(property),
	            tax_basis=_options_tax_basis(property),
	            desk_rate_raise_limit_pct=get_setting(property, "desk_rate_raise_limit_pct", 0),
	            rate_variance_confirm_pct=int(variance_pct) if variance_pct == int(variance_pct) else float(variance_pct),
	            fx_stale_warning_days=stale_warning_days,
	            fixed_rate_reason_codes=frappe.get_all("Reason Code",
	                filters={"category": ["in", agreed_rate_reason_categories(property)], "disabled": 0},
	                fields=["name", "code", "description", "requires_supervisor"], order_by="code asc"))


def group_room_inputs(rooms):
	"""Wrap room-level PINs before passing the rows through booking and pricing."""
	from kamra.authz import _discard_request_query, _protect_pin, _scrub_pin_from_form_dict, _scrub_pin_request_body

	rows = frappe.parse_json(rooms) if isinstance(rooms, str) else rooms
	if not any("supervisor_pin" in row for row in rows):
		return rows
	protected = [{**row, "supervisor_pin": _protect_pin(row["supervisor_pin"])} if "supervisor_pin" in row else row
	             for row in rows]
	request = getattr(frappe.local, "request", None)
	if request is not None:
		# The normal PIN scrubber handles top-level RPC arguments. Rooms can also
		# arrive as a JSON string inside a form, so remove the credential-bearing
		# argument from the cached request used for diagnostics.
		_scrub_pin_from_form_dict("rooms")
		if request.is_json:
			data = request.get_json(silent=True)
			if isinstance(data, dict):
				data.pop("rooms", None)
		else:
			request.form = type(request.form)((k, v) for k, v in request.form.items(multi=True) if k != "rooms")
		_scrub_pin_request_body(request)
		if "rooms" in request.args:
			_discard_request_query(request)
			frappe.throw(_("Send PINs and passwords in the request body."))
	return protected
