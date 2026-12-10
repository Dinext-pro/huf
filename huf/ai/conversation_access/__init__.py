"""Conversation access checks contributed by installed applications."""

import frappe


def check_conversation_access(conversation_id: str | None, operation: str | None = None) -> None:
	"""Run the configured checks for the authenticated actor."""
	if not conversation_id:
		return
	for hook in frappe.get_hooks("huf_conversation_access") or ():
		frappe.get_attr(hook)(conversation_id=conversation_id, user=frappe.session.user, operation=operation)
