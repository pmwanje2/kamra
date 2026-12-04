"""Contract for the operator and client sides of a failed PIN operation."""

import json
import re
import unittest
from unittest.mock import Mock

from kamra.tests.test_p53_doa_floor_pin import _FakeFrappe, _load_module


class PinScrubDiagnosticsTest(unittest.TestCase):
	def setUp(self):
		self.site = _FakeFrappe()
		self.site.local.message_log = self.site.messages
		self.site.log_error = Mock()
		self.authz, _ = _load_module("kamra.authz", "authz.py", self.site)

	def check_diagnostic(self, echo):
		@self.authz.scrub_pin_arguments
		def endpoint(pin, *, pin_secret, supervisor_pin, comp_supervisor_pin,
		             restriction_supervisor_pin, property):
			values = [p.reveal() for p in (pin, pin_secret, supervisor_pin,
			                               comp_supervisor_pin, restriction_supervisor_pin)]
			self.site.messages.append(" ".join(values))
			if echo:
				raise KeyError(f"boom {values} {property}")
			raise KeyError("boom")

		with self.assertRaises(self.site.ValidationError) as raised:
			endpoint(pin="4321", pin_secret="9876", supervisor_pin="5678",
			         comp_supervisor_pin="3456", restriction_supervisor_pin="7654",
			         property="private-property")
		client = str(raised.exception)
		self.assertIn("KMR-PIN-500", client)
		self.assertIsNone(raised.exception.__context__)
		self.site.log_error.assert_called_once()
		log = self.site.log_error.call_args.kwargs
		match = re.fullmatch(r"KMR-PIN-500 \[([A-Z0-9]+)\] KeyError", log["title"])
		self.assertIsNotNone(match)
		self.assertIn(match[1], client)
		self.assertIn("Traceback", log["message"])
		self.assertIn("KeyError", log["message"])
		self.assertIn("boom", log["message"])
		messages = json.dumps(self.site.local.message_log)
		for detail in ("boom", "Traceback", "KeyError"):
			self.assertNotIn(detail, client + messages)
		for secret in ("4321", "9876", "5678", "3456", "7654", "private-property"):
			self.assertNotIn(secret, client + messages + json.dumps(log))

	def test_key_error_logs_one_matching_reference(self):
		self.check_diagnostic(False)

	def test_echoed_credentials_are_scrubbed(self):
		self.check_diagnostic(True)

	def test_expected_errors_pass_through(self):
		for cls in (self.site.ValidationError, self.site.PermissionError):
			with self.subTest(cls=cls):
				error = cls("expected denial")

				@self.authz.scrub_pin_arguments
				def endpoint(pin):
					raise error

				with self.assertRaises(cls) as raised:
					endpoint("4321")
				self.assertIs(raised.exception, error)
				self.site.log_error.assert_not_called()
