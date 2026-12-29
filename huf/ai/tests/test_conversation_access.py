from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from huf.ai import conversation_access


class TestConversationAccess(TestCase):
	def setUp(self):
		stack = ExitStack()
		self.addCleanup(stack.close)
		self.session = SimpleNamespace(user="operator@example.invalid")
		self.checks = []
		stack.enter_context(patch.object(frappe, "session", self.session))
		stack.enter_context(patch.object(frappe.local, "flags", frappe._dict(in_test=False), create=True))
		stack.enter_context(patch.object(frappe, "logger", return_value=Mock()))
		self.policy = SimpleNamespace(
			get_hooks=Mock(return_value=["adapter.check"]), get_attr=Mock(return_value=self.check_scope),
			session=self.session, PermissionError=frappe.PermissionError,
		)
		stack.enter_context(patch.object(conversation_access, "frappe", self.policy))

	def check_scope(self, *, conversation_id, user, operation):
		self.checks.append((conversation_id, user, operation))
		if conversation_id == "protected":
			raise frappe.PermissionError("Raven scope denied")

	def test_sites_without_a_hook_keep_the_original_access_checks(self):
		self.policy.get_hooks.return_value = []
		conversation_access.check_conversation_access("protected")
		self.policy.get_attr.assert_not_called()

	def test_hook_receives_actor_and_server_operation(self):
		conversation_access.check_conversation_access("ordinary", operation="approved_tool")
		self.assertEqual(self.checks, [("ordinary", self.session.user, "approved_tool")])

	def test_history_fork_artifacts_and_voice_refuse_a_revoked_scope(self):
		from huf.ai import artifact_api, conversation_fork
		from huf.ai.agent import chat
		from huf.ai.voice import api as voice_api

		source = SimpleNamespace(owner=self.session.user, agent="Agent")
		reads = (
			lambda: chat.get_history("protected"),
			lambda: conversation_fork.fork_conversation_impl("protected", "full_history"),
			lambda: artifact_api._check_conversation_access("protected"),
			lambda: artifact_api._check_conversation_read_access("protected"),
			lambda: voice_api._check_conversation_access(SimpleNamespace(name="Agent"), "protected"),
		)
		with patch.object(frappe, "get_doc", return_value=source):
			for read in reads:
				with self.assertRaisesRegex(frappe.PermissionError, "Raven scope denied"):
					read()

	def test_both_explicit_and_session_matched_reuse_check_scope(self):
		from huf.ai.conversation_manager import ConversationManager

		manager = SimpleNamespace(agent_name="Agent", session_id="session")
		conversation = SimpleNamespace(
			name="protected", owner=self.session.user, agent="Agent", session_id="session", is_active=True
		)
		with (
			patch.object(frappe, "get_doc", return_value=conversation),
			patch.object(frappe, "get_all", return_value=[conversation]),
		):
			for requested in ("protected", None):
				with self.assertRaisesRegex(frappe.PermissionError, "Raven scope denied"):
					ConversationManager.get_or_create_conversation(manager, conversation_id=requested)

	def test_confirmation_list_filters_protected_rows_even_without_a_conversation_filter(self):
		from huf.ai import tool_confirmation

		rows = {"private": SimpleNamespace(conversation="protected"), "ordinary": SimpleNamespace(conversation="open")}
		with (
			patch.object(frappe, "get_all", return_value=list(rows)),
			patch.object(tool_confirmation, "now_datetime", return_value=datetime(2026, 1, 1)),
			patch.object(frappe, "get_doc", side_effect=lambda _doctype, name: rows[name]),
			patch.object(tool_confirmation, "_serialize", side_effect=lambda row: {"conversation": row.conversation}),
		):
			self.assertEqual(tool_confirmation.get_pending(), {"confirmations": [{"conversation": "open"}]})
			with self.assertRaisesRegex(frappe.PermissionError, "Raven scope denied"):
				tool_confirmation.get_pending("protected")

	def test_decision_checks_scope_before_modifying_the_pending_row(self):
		from huf.ai import tool_confirmation

		doc = SimpleNamespace(user=self.session.user, conversation="protected", save=Mock())
		with (
			patch.object(frappe, "db", Mock()),
			patch.object(frappe, "get_doc", return_value=doc),
			self.assertRaisesRegex(frappe.PermissionError, "Raven scope denied"),
		):
			tool_confirmation.decide("approval", approve=True)
		doc.save.assert_not_called()

	def test_queued_confirmation_rechecks_permission_as_the_requesting_user(self):
		from huf.ai import tool_confirmation

		self.session.user = "worker@example.invalid"
		requester = "requester@example.invalid"
		doc = SimpleNamespace(
			name="approval", user=requester, conversation="protected", state="approved",
			result="", raw_args="{}", args_hash="checksum", save=Mock()
		)
		with (
			patch.object(frappe, "db", Mock()),
			patch.object(frappe, "get_doc", return_value=doc),
			patch.object(frappe, "set_user", side_effect=lambda user: setattr(self.session, "user", user)),
			patch.object(frappe, "log_error"),
			patch.object(tool_confirmation, "verify_args_hash", return_value=True),
			patch.object(tool_confirmation, "_execute") as execute,
			patch.object(tool_confirmation, "_append_followup"),
			patch.object(tool_confirmation, "_publish"),
		):
			tool_confirmation.run_approved("approval", requester)
		self.assertEqual(self.checks, [("protected", requester, "approved_tool")])
		self.assertEqual(doc.state, "failed")
		execute.assert_not_called()
		self.assertEqual(self.session.user, "worker@example.invalid")
