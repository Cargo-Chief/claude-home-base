import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HELPER = Path(__file__).resolve().parents[1] / "atlassian_mcp.py"


class AtlassianHeadersHelperTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env_file = Path(self.temp.name) / "credential file"

    def write(self, text, mode=0o600):
        self.env_file.write_text(text)
        os.chmod(self.env_file, mode)

    def run_helper(self, *args):
        return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True)

    def assert_refused(self, reason):
        result = self.run_helper(str(self.env_file))
        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertIn(reason, result.stderr)
        self.assertNotIn("secret-value", result.stderr)

    def test_prints_one_bearer_header_from_plain_or_exported_lines(self):
        for text in (
            "JIRA_SERVICE_EMAIL=bot@example.invalid\nJIRA_API_TOKEN=secret=value==\nJIRA_CLOUD_ID=x\n",
            "# c\nexport JIRA_SERVICE_EMAIL='bot@example.invalid'\nexport JIRA_API_TOKEN=\"secret=value==\" # c\n",
        ):
            self.write(text)
            result = self.run_helper(str(self.env_file))
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("", result.stderr)
            headers = json.loads(result.stdout)
            self.assertEqual(["Authorization"], list(headers))
            self.assertEqual("Bearer secret=value==", headers["Authorization"])

    def test_refuses_a_file_others_can_read(self):
        self.write("JIRA_SERVICE_EMAIL=bot@example.invalid\nJIRA_API_TOKEN=secret-value\n", mode=0o640)
        self.assert_refused("chmod 600")

    def test_refuses_a_missing_key_or_file(self):
        self.assert_refused("not readable")
        self.write("JIRA_SERVICE_EMAIL=bot@example.invalid\nOTHER=secret-value\n")
        self.assert_refused("JIRA_API_TOKEN is not set")

    def test_wrong_arguments_print_usage(self):
        result = self.run_helper()
        self.assertEqual(2, result.returncode)
        self.assertIn("usage:", result.stderr)


if __name__ == "__main__":
    unittest.main()
