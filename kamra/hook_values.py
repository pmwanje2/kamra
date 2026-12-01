import frappe


def hook_values(hook_name: str) -> tuple[str, ...]:
	raw = frappe.get_hooks(hook_name) or ()
	if isinstance(raw, str):
		raw = (raw,)
	out: list[str] = []
	for item in raw:
		if isinstance(item, str) and item.strip():
			out.append(item.strip())
		elif isinstance(item, (list, tuple, set)):
			out.extend(v.strip() for v in item if isinstance(v, str) and v.strip())
	return tuple(dict.fromkeys(out))
