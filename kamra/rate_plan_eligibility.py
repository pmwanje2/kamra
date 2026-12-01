"""Stay dates determine which rate codes the property sells."""
import frappe
from frappe import _
from frappe.utils import date_diff


class RatePlanStayTypeError(frappe.ValidationError):
	pass


def plan_sells_stay(plan, nights):
	stay = plan.get("stay_type")
	return nights >= 0 and stay in ("Overnight and Day Use", "Day Use" if nights == 0 else "Overnight")


def assert_plan_sells_stay(property, rate_plan, check_in, check_out):
	if not rate_plan:
		return
	plan = frappe.get_doc("Rate Plan", rate_plan) if isinstance(rate_plan, str) else rate_plan
	if plan.property != property:
		frappe.throw(_("This rate plan belongs to another property. Choose an active rate plan at this property."))
	nights = date_diff(check_out, check_in)
	if nights < 0:
		frappe.throw(_("Check-out cannot be before check-in."))
	if not plan.get("stay_type"):
		frappe.throw(_("Configure the stay type for {0} before selling it.").format(plan.name), RatePlanStayTypeError)
	if not plan_sells_stay(plan, nights):
		message = (
			_("{0} is sold only on day-use stays. Choose an overnight rate plan, or switch the booking to Day use.")
			if nights else
			_("{0} is sold only on overnight stays. Choose a day-use rate plan, or switch the booking to Overnight.")
		)
		frappe.throw(message.format(plan.rate_plan_name or plan.name), RatePlanStayTypeError)
