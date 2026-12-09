frappe.ui.form.on("Folio", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.status === "Closed") return;
		frm.add_custom_button(__("Staff discount"), () => {
			const newKey = () => Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
			let key = newKey();
			const dialog = new frappe.ui.Dialog({
				title: __("Staff discount"),
				fields: [
					{fieldname: "staff_beneficiary", fieldtype: "Data", label: __("Staff beneficiary"), reqd: 1},
					{fieldname: "group", fieldtype: "Select", label: __("Revenue Group"),
					 options: "Room\nF&B\nSpa\nLaundry\nMinibar\nExperience", reqd: 1},
					{fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1},
					{fieldname: "pin", fieldtype: "Password", label: __("Your PIN")},
					{fieldname: "supervisor", fieldtype: "Link", options: "User", label: __("Supervisor")},
					{fieldname: "supervisor_pin", fieldtype: "Password", label: __("Supervisor PIN")},
				],
				primary_action_label: __("Submit"),
				async primary_action({group, ...args}) {
					const {message} = await frappe.call({
						method: "kamra.api.post_discount", freeze: true,
						args: {...args, folio: frm.doc.name, revenue_groups: [group], idempotency_key: key},
					});
					dialog.hide();
					const buckets = {Posted: [], Pending: [], Rejected: []};
					for (const line of message.results?.length ? message.results : [message]) {
						const status = line.status === "Rejected" ? "Rejected" : (line.pending || line.status === "Pending") ? "Pending" : "Posted";
						buckets[status].push(line.serial || line.request);
					}
					const labels = {Posted: __("Posted"), Pending: __("Pending"), Rejected: __("Rejected")};
					const groups = Object.entries(buckets).filter(([, refs]) => refs.length);
					const summary = groups.map(([status, refs]) => {
						if (groups.length === 1) return labels[status];
						const ids = refs.filter(Boolean).map(id => frappe.utils.escape_html(id));
						return [labels[status] + " (" + refs.length + ")", ids.join(", ")].filter(Boolean).join(" ");
					});
					frappe.show_alert(summary.join(" · "));
					await frm.reload_doc();
				},
			});
			dialog.$wrapper.on("input change", ":input", () => { key = newKey(); });
			dialog.show();
		});
	},
});
