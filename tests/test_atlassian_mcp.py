import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

import atlassian_mcp
from atlassian_mcp import CredentialError, env_file_problem, load_config, main, verify_identity

HELPER = Path(atlassian_mcp.__file__).resolve()
CLOUD_ID = "00000000-0000-0000-0000-000000000000"
ACCOUNT_ID = "712020:00000000-0000-0000-0000-000000000000"
EMAIL = "bot@example.invalid"
SECRET = "secret-value"
IDENTITY = {"accountId": ACCOUNT_ID, "emailAddress": EMAIL, "active": True}


class FakeOpener:
    """Stands in for urlopen: returns a body or raises, and records each request."""

    def __init__(self, body=b"", error=None):
        self.body = body
        self.error = error
        self.calls = []

    def __call__(self, request, timeout=None):
        self.calls.append((request, timeout))
        if self.error is not None:
            raise self.error
        return io.BytesIO(self.body)


def identity_opener(**changes):
    return FakeOpener(json.dumps({**IDENTITY, **changes}).encode())


class AtlassianHeadersHelperTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env_file = Path(self.temp.name) / "credential file"
        self.write()

    def write(self, mode=0o600, extra="", **changes):
        """A good file with these raw values changed; None leaves the key out."""
        values = {
            "JIRA_SITE_URL": "https://cargochief.atlassian.net",
            "JIRA_SERVICE_EMAIL": EMAIL,
            "JIRA_CLOUD_ID": CLOUD_ID,
            "JIRA_ACCOUNT_ID": ACCOUNT_ID,
            "JIRA_API_TOKEN": SECRET,
            **changes,
        }
        lines = [f"{key}={value}\n" for key, value in values.items() if value is not None]
        self.env_file.write_text("".join(lines) + extra)
        os.chmod(self.env_file, mode)

    def run_main(self, opener, path=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main([str(path or self.env_file)], opener)
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_file_refused(self, reason, path=None):
        """The helper and the preflight probe agree, and nothing is sent."""
        opener = identity_opener()
        code, stdout, stderr = self.run_main(opener, path)
        self.assertEqual(2, code)
        self.assertEqual("", stdout)
        self.assertIn(reason, stderr)
        self.assertNotIn(SECRET, stderr)
        self.assertEqual([], opener.calls)
        self.assertIn(reason, env_file_problem(path or self.env_file))

    def assert_identity_refused(self, opener, reason):
        code, stdout, stderr = self.run_main(opener)
        self.assertEqual(2, code)
        self.assertEqual("", stdout)
        self.assertIn(reason, stderr)
        self.assertNotIn(SECRET, stderr)
        self.assertNotIn("response-text", stderr)
        self.assertEqual(1, len(opener.calls))

    def test_prints_one_bearer_header_when_the_identity_matches(self):
        opener = identity_opener()
        code, stdout, stderr = self.run_main(opener)
        self.assertEqual((0, ""), (code, stderr))
        self.assertEqual({"Authorization": f"Bearer {SECRET}"}, json.loads(stdout))
        [(request, timeout)] = opener.calls
        self.assertEqual("GET", request.get_method())
        self.assertEqual(f"https://api.atlassian.com/ex/jira/{CLOUD_ID}/rest/api/3/myself", request.full_url)
        self.assertEqual(f"Bearer {SECRET}", request.get_header("Authorization"))
        self.assertEqual("application/json", request.get_header("Accept"))
        self.assertEqual("cargo-chief-atlassian-mcp-helper", request.get_header("User-agent"))
        self.assertEqual(5, timeout)

    def test_refuses_an_identity_that_does_not_match(self):
        self.assert_identity_refused(identity_opener(accountId="712020:response-text"), "JIRA_ACCOUNT_ID")
        self.assert_identity_refused(identity_opener(emailAddress="response-text@example.invalid"), "JIRA_SERVICE_EMAIL")
        self.assert_identity_refused(identity_opener(active=False), "inactive")

    def test_refuses_when_the_identity_cannot_be_confirmed(self):
        openers = {
            "url error": FakeOpener(error=urllib.error.URLError("response-text")),
            "http error": FakeOpener(error=urllib.error.HTTPError(
                "https://example.invalid", 401, "response-text", {}, io.BytesIO(b"response-text"))),
            "timeout": FakeOpener(error=TimeoutError("response-text")),
            "broken response": FakeOpener(error=http.client.BadStatusLine("response-text")),
            "bad header value": FakeOpener(error=ValueError(f"Invalid header value {SECRET}")),
            "not json": FakeOpener(b"<html>response-text</html>"),
            "not utf-8": FakeOpener(b"\xff\xfe\xfa"),
            "empty": FakeOpener(b""),
            "not an object": FakeOpener(b'["response-text"]'),
        }
        for name, opener in openers.items():
            with self.subTest(name):
                self.assert_identity_refused(opener, "could not confirm the Jira identity")

    def test_verify_identity_raises_or_returns_none(self):
        config = load_config(self.env_file)
        self.assertIsNone(verify_identity(config, identity_opener()))
        with self.assertRaises(CredentialError):
            verify_identity(config, identity_opener(active=None))

    def test_preflight_probe_makes_no_request(self):
        with mock.patch("atlassian_mcp.verify_identity") as verify:
            self.assertIsNone(env_file_problem(self.env_file))
        verify.assert_not_called()

    def test_loads_exported_quoted_and_escaped_values(self):
        self.write(
            JIRA_API_TOKEN=None,
            JIRA_SERVICE_EMAIL=f"'{EMAIL}'",
            JIRA_SITE_URL="https://cargochief.atlassian.net/",
            extra="\n# comment\nexport JIRA_API_TOKEN=abc\\=def\n",
        )
        config = load_config(self.env_file)
        self.assertEqual("abc=def", config["JIRA_API_TOKEN"])
        self.assertEqual(EMAIL, config["JIRA_SERVICE_EMAIL"])

    def test_refuses_an_unsafe_file(self):
        link = self.env_file.with_name("link")
        link.symlink_to(self.env_file)
        self.assert_file_refused("must not be a symlink", link)
        self.assert_file_refused("not a regular file", Path(self.temp.name))
        self.assert_file_refused("not readable", self.env_file.with_name("none"))
        self.assert_file_refused("must be absolute", Path(os.path.relpath(self.env_file)))
        fifo = self.env_file.with_name("fifo")
        os.mkfifo(fifo, 0o600)
        self.assert_file_refused("not a regular file", fifo)
        with mock.patch("atlassian_mcp.os.getuid", return_value=os.getuid() + 1):
            self.assert_file_refused("not owned by this user")
        for mode in (0o640, 0o604, 0o620):
            os.chmod(self.env_file, mode)
            self.assert_file_refused("chmod 600")

    def test_refuses_an_empty_value(self):
        self.write(JIRA_API_TOKEN='""')
        self.assert_file_refused("empty: JIRA_API_TOKEN")

    def test_default_opener_follows_no_redirect(self):
        handler = atlassian_mcp._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://example.invalid"))

    def test_refuses_each_missing_key(self):
        for key in sorted(atlassian_mcp.REQUIRED):
            with self.subTest(key):
                self.write(**{key: None})
                self.assert_file_refused(f"missing: {key}")

    def test_refuses_malformed_values_without_showing_them(self):
        for value in ("", "# secret-value", f"{SECRET} # note", f"{SECRET} two", f"'{SECRET}"):
            with self.subTest(value):
                self.write(JIRA_API_TOKEN=value)
                self.assert_file_refused("malformed value: JIRA_API_TOKEN")
        self.write(extra=f"{SECRET}=\n")
        self.assert_file_refused("malformed value: unrecognized key")
        self.write(extra=f"{SECRET}\n")
        self.assert_file_refused("malformed line")

    def test_refuses_the_wrong_site_cloud_or_account(self):
        for key, value in (
            ("JIRA_SITE_URL", "https://secret-value.example.invalid"),
            ("JIRA_CLOUD_ID", SECRET),
            ("JIRA_ACCOUNT_ID", SECRET),
        ):
            with self.subTest(key):
                self.write(**{key: value})
                self.assert_file_refused(key)

    def test_script_refuses_before_any_request(self):
        def run_helper(*args):
            return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True)

        usage = run_helper()
        self.assertEqual((2, ""), (usage.returncode, usage.stdout))
        self.assertIn("usage:", usage.stderr)
        self.write(mode=0o640)
        refused = run_helper(str(self.env_file))
        self.assertEqual((2, ""), (refused.returncode, refused.stdout))
        self.assertIn("chmod 600", refused.stderr)
        self.assertNotIn(SECRET, refused.stderr)


if __name__ == "__main__":
    unittest.main()
