frappe.ui.form.on("Reservation", {
	refresh(frm) {
		if (frm.is_new() || !["Confirmed", "Checked In"].includes(frm.doc.status)) return;
		frm.add_custom_button(__("Staff beneficiary"), () => frappe.prompt([
			{fieldname: "rate_plan", fieldtype: "Link", options: "Rate Plan", label: __("Rate Plan"),
			 default: frm.doc.rate_plan, get_query: () => ({filters: {property: frm.doc.property}}), reqd: 1},
			{fieldname: "staff_beneficiary", fieldtype: "Data", label: __("Staff beneficiary"),
			 default: frm.doc.staff_beneficiary, reqd: 1},
			{fieldname: "comp_supervisor_user", fieldtype: "Link", options: "User", label: __("Supervisor"), reqd: 1},
			{fieldname: "comp_supervisor_pin", fieldtype: "Password", label: __("Supervisor PIN"), reqd: 1},
		], async (args) => {
			const stay = {reservation: frm.doc.name, check_in_date: frm.doc.check_in_date,
				check_out_date: frm.doc.check_out_date};
			const {message} = await frappe.call({method: "kamra.api.amend_stay_preview",
				args: {...stay, rate_plan: args.rate_plan}});
			const apply = async () => {
				await frappe.call({method: "kamra.api.amend_stay", freeze: true,
					args: {...stay, ...args, confirm_price: 1}});
				await frm.reload_doc();
			};
			if (message.needs_confirmation) {
				frappe.confirm(format_currency(message.new_amount, frm.doc.currency), apply);
			} else {
				await apply();
			}
		}, __("Staff beneficiary")));
	},
});
