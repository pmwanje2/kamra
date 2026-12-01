frappe.ui.form.on("Folio", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.status === "Closed") return;
		frm.add_custom_button(__("Staff discount"), () => frappe.prompt([
			{fieldname: "staff_beneficiary", fieldtype: "Data", label: __("Staff beneficiary"), reqd: 1},
			{fieldname: "group", fieldtype: "Select", label: __("Revenue Group"),
			 options: "Room\nF&B\nSpa\nLaundry\nMinibar\nExperience", reqd: 1},
			{fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1},
			{fieldname: "pin", fieldtype: "Password", label: __("Your PIN")},
			{fieldname: "supervisor", fieldtype: "Link", options: "User", label: __("Supervisor")},
			{fieldname: "supervisor_pin", fieldtype: "Password", label: __("Supervisor PIN")},
		], async ({group, ...args}) => {
			const {message} = await frappe.call({
				method: "kamra.api.post_discount", freeze: true,
				args: {...args, folio: frm.doc.name, revenue_groups: [group]},
			});
			frappe.show_alert(message.pending ? __("Pending") : __("Posted"));
			await frm.reload_doc();
		}, __("Staff discount")));
	},
});
