import ast
import importlib.util
from pathlib import Path
import re
import types
import unittest

BOT = Path(__file__).parents[1] / "bot.py"
HAVE_FLASK = importlib.util.find_spec("flask") is not None
REFUSED_HEADERS = ("Cf-Connecting-Ip", "Cf-Ray", "X-Forwarded-For", "Origin")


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


class Headers:
    """Case-insensitive like werkzeug's request headers."""

    def __init__(self, headers):
        self._names = {name.lower() for name in headers}

    def __contains__(self, name):
        return name.lower() in self._names


def guard_for(remote_addr, headers=None, host="127.0.0.1:3000"):
    request = types.SimpleNamespace(remote_addr=remote_addr, host=host, headers=Headers(headers or {}))
    return load(("_is_direct_local_request",), request=request)["_is_direct_local_request"]()


class DirectLocalRequestTests(unittest.TestCase):
    def test_loopback_without_relay_headers_is_local(self):
        self.assertTrue(guard_for("127.0.0.1"))
        self.assertTrue(guard_for("::1", host="[::1]:3000"))
        self.assertTrue(guard_for("127.0.0.1", host="localhost"))

    def test_loopback_with_any_relay_header_is_refused(self):
        for header in REFUSED_HEADERS + tuple(h.lower() for h in REFUSED_HEADERS):
            with self.subTest(header=header):
                self.assertFalse(guard_for("127.0.0.1", {header: "203.0.113.7"}))

    def test_loopback_with_foreign_host_is_refused(self):
        for host in ("slack.example.net", "rebound.example.com:3000", "127.0.0.1.example.com"):
            with self.subTest(host=host):
                self.assertFalse(guard_for("127.0.0.1", host=host))

    def test_non_loopback_is_refused(self):
        self.assertFalse(guard_for("203.0.113.7"))
        self.assertFalse(guard_for("10.0.0.5"))


class ForwardSenderTests(unittest.TestCase):
    def test_cli_sender_bypasses_environment_proxies(self):
        import json
        import urllib.error
        import urllib.request
        from unittest import mock

        opened = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class Opener:
            def open(self, req, timeout):
                opened.append(req.full_url)
                return Response()

        def build_opener(*handlers):
            proxy = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(len(proxy), 1)
            self.assertEqual(proxy[0].proxies, {})
            return Opener()

        ns = load(("_register_forward_via_server",), json=json, urllib=urllib, PORT=3000, logger=mock.MagicMock())
        with mock.patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}), \
                mock.patch.object(urllib.request, "build_opener", build_opener), \
                mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("urlopen uses env proxies")):
            ns["_register_forward_via_server"](from_channel="C0ROOM", from_thread="1.1", to_thread="2.2")
        self.assertEqual(opened, ["http://127.0.0.1:3000/internal/forward"])


@unittest.skipUnless(HAVE_FLASK, "requires flask from requirements.txt")
class ForwardRouteTests(unittest.TestCase):
    def setUp(self):
        import flask

        ns = load(("_is_direct_local_request", "register_forward_endpoint"),
                  request=flask.request, jsonify=flask.jsonify, re=re)
        app = flask.Flask(__name__)
        app.add_url_rule("/internal/forward", view_func=ns["register_forward_endpoint"], methods=["POST"])
        self.client = app.test_client()

    def post(self, remote_addr="127.0.0.1", headers=None, host="127.0.0.1:3000"):
        return self.client.post("/internal/forward", json={}, headers={"Host": host, **(headers or {})},
                                environ_base={"REMOTE_ADDR": remote_addr})

    def test_direct_loopback_passes_the_guard(self):
        response = self.post()
        self.assertNotEqual(response.status_code, 403)
        self.assertEqual(response.status_code, 400)

    def test_relayed_loopback_is_forbidden(self):
        for header in REFUSED_HEADERS + tuple(h.lower() for h in REFUSED_HEADERS):
            with self.subTest(header=header):
                response = self.post(headers={header: "203.0.113.7"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.get_json(), {"error": "forbidden"})

    def test_foreign_host_is_forbidden(self):
        self.assertEqual(self.post(host="rebound.example.com:3000").status_code, 403)

    def test_non_loopback_is_forbidden(self):
        self.assertEqual(self.post(remote_addr="203.0.113.7").status_code, 403)


if __name__ == "__main__":
    unittest.main()
