import ast
import importlib.util
from pathlib import Path
import re
import types
import unittest

BOT = Path(__file__).parents[1] / "bot.py"
HAVE_FLASK = importlib.util.find_spec("flask") is not None
TUNNEL_HEADERS = ("Cf-Connecting-Ip", "Cf-Ray", "X-Forwarded-For")


def load(names, **namespace):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	nodes = []
	for node in tree.body:
		if isinstance(node, ast.FunctionDef) and node.name in names:
			node.decorator_list = []
			nodes.append(node)
	ns = dict(namespace)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), ns)
	return ns


def guard_for(remote_addr, headers=None):
	request = types.SimpleNamespace(remote_addr=remote_addr, headers=dict(headers or {}))
	return load(("_is_direct_local_request",), request=request)["_is_direct_local_request"]()


class DirectLocalRequestTests(unittest.TestCase):
	def test_loopback_without_tunnel_headers_is_local(self):
		self.assertTrue(guard_for("127.0.0.1"))
		self.assertTrue(guard_for("::1"))

	def test_loopback_with_any_tunnel_header_is_refused(self):
		for header in TUNNEL_HEADERS:
			with self.subTest(header=header):
				self.assertFalse(guard_for("127.0.0.1", {header: "203.0.113.7"}))

	def test_non_loopback_is_refused(self):
		self.assertFalse(guard_for("203.0.113.7"))
		self.assertFalse(guard_for("10.0.0.5"))


@unittest.skipUnless(HAVE_FLASK, "requires flask from requirements.txt")
class ForwardRouteTests(unittest.TestCase):
	def setUp(self):
		import flask

		ns = load(("_is_direct_local_request", "register_forward_endpoint"),
		          request=flask.request, jsonify=flask.jsonify, re=re)
		app = flask.Flask(__name__)
		app.add_url_rule("/internal/forward", view_func=ns["register_forward_endpoint"], methods=["POST"])
		self.client = app.test_client()

	def post(self, remote_addr="127.0.0.1", headers=None):
		return self.client.post("/internal/forward", json={}, headers=headers or {},
		                        environ_base={"REMOTE_ADDR": remote_addr})

	def test_direct_loopback_passes_the_guard(self):
		response = self.post()
		self.assertNotEqual(response.status_code, 403)
		self.assertEqual(response.status_code, 400)

	def test_tunnel_relayed_loopback_is_forbidden(self):
		for header in TUNNEL_HEADERS:
			with self.subTest(header=header):
				response = self.post(headers={header: "203.0.113.7"})
				self.assertEqual(response.status_code, 403)
				self.assertEqual(response.get_json(), {"error": "forbidden"})

	def test_non_loopback_is_forbidden(self):
		self.assertEqual(self.post(remote_addr="203.0.113.7").status_code, 403)


if __name__ == "__main__":
	unittest.main()
