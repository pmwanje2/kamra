"""Stay dates determine which rate codes the property sells."""
import frappe
from frappe import _
from frappe.utils import cint, date_diff


MEAL_PLAN_GUEST_CHOICE = "Guest Choice"
MEAL_PLAN_FIXED = "Fixed Meal Plan"
MEAL_PLAN_ROOM_ONLY = "Room Only"
MEAL_PLAN_POLICIES = (MEAL_PLAN_GUEST_CHOICE, MEAL_PLAN_FIXED, MEAL_PLAN_ROOM_ONLY)


class RatePlanMealPlanError(frappe.ValidationError):
	pass


def plan_meal_policy(plan):
	return ((plan or {}).get("meal_plan_policy") or "").strip() or MEAL_PLAN_GUEST_CHOICE


def resolve_plan_meal_plan(property, rate_plan, meal_plan, *, strict=True) -> str | None:
	"""Validate explicit sales. Rate comparisons and plan switches may coerce a previous choice."""
	if not rate_plan:
		return meal_plan or None
	plan = frappe.get_doc("Rate Plan", rate_plan) if isinstance(rate_plan, str) else rate_plan
	if (isinstance(rate_plan, str) or plan.get("property")) and plan.get("property") != property:
		frappe.throw(_("This rate plan belongs to another property. Choose an active rate plan at this property."),
		             RatePlanMealPlanError)
	if not frappe.get_meta("Rate Plan").has_field("meal_plan_policy"):
		return meal_plan or None
	policy = plan_meal_policy(plan)
	if policy == MEAL_PLAN_GUEST_CHOICE:
		return meal_plan or None
	label = plan.get("rate_plan_name") or plan.get("name")
	if policy == MEAL_PLAN_ROOM_ONLY:
		if strict and meal_plan:
			frappe.throw(_("Rate plan '{0}' is Room Only and cannot include a meal plan.").format(label),
			             RatePlanMealPlanError)
		return None
	default = plan.get("default_meal_plan")
	if policy != MEAL_PLAN_FIXED or not default:
		frappe.throw(_("Choose a default meal plan for rate plan '{0}'.").format(label), RatePlanMealPlanError)
	if strict and meal_plan and meal_plan != default:
		frappe.throw(_("Rate plan '{0}' requires meal plan '{1}'.").format(label, default), RatePlanMealPlanError)
	# A comparison may replace the guest's choice, but must still be bookable.
	meal = frappe.db.get_value("Meal Plan", default, ["property", "disabled"], as_dict=True)
	if not meal or meal.property != property or cint(meal.disabled):
		frappe.throw(_("The default meal plan for rate plan '{0}' is unavailable at this property.").format(label),
		             RatePlanMealPlanError)
	return default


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
