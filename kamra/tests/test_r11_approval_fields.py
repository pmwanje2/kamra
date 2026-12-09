"""Approval RPCs accept plain scalar form fields before session initialization."""
from io import BytesIO
from unittest import TestCase

from werkzeug.datastructures import FileStorage, MultiDict
from werkzeug.test import Client, encode_multipart
from werkzeug.wrappers import Response

from kamra.wsgi import approval_middleware


class TestApprovalFields(TestCase):
	def setUp(self):
		self.calls = []
		def downstream(environ, start_response):
			self.calls.append(True)
			return Response(status=204)(environ, start_response)
		self.client = Client(approval_middleware(downstream))

	def submit(self, media_type, filename=None):
		field = FileStorage(BytesIO(b"ordinary text"), filename=filename, content_type=media_type)
		boundary, data = encode_multipart(MultiDict([("reason", field)]))
		return self.client.post("/api/method/kamra.api.move_room", data=data,
		                        content_type=f"multipart/form-data; boundary={boundary}")

	def test_rejects_non_plain_fields_and_attachments(self):
		for media, filename in (("application/json", None), ("application/xml", None), ("text/plain", "note.txt")):
			with self.subTest(media_type=media, filename=filename):
				self.calls.clear()
				response = self.submit(media, filename)
				self.assertEqual((response.status_code, response.data, self.calls), (400, b"", []))

	def test_accepts_plain_fields(self):
		self.assertEqual(self.submit("text/plain; charset=utf-8").status_code, 204)
		response = self.client.post("/api/method/kamra.api.move_room", data={"reason": "ordinary text"},
		                            content_type="multipart/form-data")
		self.assertEqual((response.status_code, self.calls), (204, [True, True]))

	def test_failed_session_initialization_sees_no_refund_credential(self):
		from werkzeug.wrappers import Request
		def failed_session(environ, start_response):
			request = Request(environ)
			self.assertNotIn(b"test-private-value", request.get_data())
			method, secret = environ["kamra.approval_credential"]
			self.assertEqual(method, request.path.rsplit("/", 1)[1])
			if isinstance(secret, dict):
				self.assertTrue(all(v.reveal() == "test-private-value" for v in secret.values()))
			else:
				self.assertEqual(secret.reveal(), "test-private-value")
			self.assertNotIn("test-private-value", repr(environ))
			return Response(status=500)(environ, start_response)

		client = Client(approval_middleware(failed_session))
		for method, legacy in (("approve_folio_refund", "supervisor_pin"), ("request_folio_refund", "pin"),
		                       ("pay_out_folio_refund", "pin"), ("correct_folio_payment", "pin")):
			for field in (("pin", "supervisor_pin", "pin_secret", "confirm_pin_secret")
			              if method == "correct_folio_payment" else ("pin_secret", legacy)):
				with self.subTest(method=method, field=field):
					response = client.post("/api/method/kamra.api." + method, json={field:"test-private-value"})
					self.assertEqual(response.status_code, 500)

	def test_agreed_rate_stages_each_supported_pin_before_session(self):
		from werkzeug.wrappers import Request
		def downstream(environ, start_response):
			self.assertEqual(Request(environ).get_json(), {"reservation": "TEST"})
			self.assertEqual(environ["kamra.approval_credential"][0], "kamra.api.set_agreed_rate")
			return Response(status=204)(environ, start_response)
		client = Client(approval_middleware(downstream))
		for key in ("pin", "supervisor_pin", "pin_secret"):
			with self.subTest(key=key):
				response = client.post("/api/method/kamra.api.set_agreed_rate",
				                       json={"reservation": "TEST", key: "test-value"})
				self.assertEqual(response.status_code, 204)
