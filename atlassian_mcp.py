#!/usr/bin/env python3
"""Print the Authorization header for the Atlassian MCP server, as a Claude Code `headersHelper`.

WARNING: this prints a live credential on stdout for Claude Code. Never run it by hand or in a session.

Usage: atlassian_mcp.py <jira.env>

Claude Code runs this when it connects, so the credential never appears in the claude command line
or environment. The env file is held to the same rules as the docs repo's jira_service.py, and the
key must belong to the configured account before the header is printed. Errors never contain a
value from the file or a response body.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import re
import shlex
import stat
import sys
import urllib.request
from pathlib import Path

REQUIRED = frozenset({
    "JIRA_SITE_URL",
    "JIRA_SERVICE_EMAIL",
    "JIRA_CLOUD_ID",
    "JIRA_ACCOUNT_ID",
    "JIRA_API_TOKEN",
})
EXPECTED_SITE = "https://cargochief.atlassian.net"
# Below Claude Code's own limit on a headers helper, so a slow reply ends as our refusal.
IDENTITY_TIMEOUT_SECONDS = 5


class CredentialError(Exception):
    """A refusal whose message is safe to print."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# The key goes to api.atlassian.com only: no redirects, no proxy from the environment.
_DIRECT = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({})).open


def _read_private_file(path: Path) -> str:
    """The file's text, with every check made on the descriptor that is read."""
    path = path.expanduser()
    if not path.is_absolute():
        raise CredentialError("the credential file path must be absolute")
    try:
        # O_NONBLOCK so opening a FIFO cannot hang before the regular-file check.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CredentialError(f"{path} must not be a symlink") from None
        raise CredentialError(f"{path} is not readable: {exc.strerror}") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise CredentialError(f"{path} is not a regular file")
        if info.st_uid != os.getuid():
            raise CredentialError(f"{path} is not owned by this user")
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise CredentialError(f"{path} is accessible by others; chmod 600 it")
        with open(descriptor, encoding="utf-8", closefd=False) as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        raise CredentialError(f"{path} could not be read") from None
    finally:
        os.close(descriptor)


def load_config(path: Path) -> dict[str, str]:
    """The validated Jira service config from a private env file."""
    values: dict[str, str] = {}
    for raw in _read_private_file(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator:
            raise CredentialError("malformed line")
        try:
            parsed = shlex.split(value)
        except ValueError:
            parsed = []
        if len(parsed) != 1:
            # An unknown key could be a stray piece of a credential, so only known names are shown.
            raise CredentialError(f"malformed value: {key if key in REQUIRED else 'unrecognized key'}")
        values[key] = parsed[0]
    missing = sorted(REQUIRED - values.keys())
    if missing:
        raise CredentialError("missing: " + ", ".join(missing))
    empty = sorted(key for key in REQUIRED if not values[key])
    if empty:
        raise CredentialError("empty: " + ", ".join(empty))
    if values["JIRA_SITE_URL"].rstrip("/") != EXPECTED_SITE:
        raise CredentialError("JIRA_SITE_URL is not the Cargo Chief Jira site")
    if not re.fullmatch(r"[0-9a-f-]{36}", values["JIRA_CLOUD_ID"]):
        raise CredentialError("JIRA_CLOUD_ID is malformed")
    if not values["JIRA_ACCOUNT_ID"].startswith("712020:"):
        raise CredentialError("JIRA_ACCOUNT_ID is malformed")
    return values


def auth_headers(config: dict[str, str]) -> dict[str, str]:
    # A service-account API key is sent as a bearer credential; Basic is for a person's API token.
    return {"Authorization": f"Bearer {config['JIRA_API_TOKEN']}"}


def verify_identity(config: dict[str, str], opener=_DIRECT) -> None:
    """Refuse unless the key belongs to the configured, active account."""
    request = urllib.request.Request(
        f"https://api.atlassian.com/ex/jira/{config['JIRA_CLOUD_ID']}/rest/api/3/myself",
        method="GET",
        headers={
            **auth_headers(config),
            "Accept": "application/json",
            "User-Agent": "cargo-chief-atlassian-mcp-helper",
        },
    )
    try:
        with opener(request, timeout=IDENTITY_TIMEOUT_SECONDS) as response:
            identity = json.loads(response.read())
    except (OSError, ValueError, http.client.HTTPException):
        raise CredentialError("could not confirm the Jira identity") from None
    if not isinstance(identity, dict):
        raise CredentialError("could not confirm the Jira identity")
    if identity.get("accountId") != config["JIRA_ACCOUNT_ID"]:
        raise CredentialError("the key's account ID does not match JIRA_ACCOUNT_ID")
    if identity.get("emailAddress") != config["JIRA_SERVICE_EMAIL"]:
        raise CredentialError("the key's email does not match JIRA_SERVICE_EMAIL")
    if not identity.get("active"):
        raise CredentialError("the configured Jira account is inactive")


def env_file_problem(env_file: Path) -> str | None:
    """Why the helper would refuse this file, or None; never returns a value from it.

    Checks the file only, offline. The helper checks the identity when Claude Code connects.
    """
    try:
        load_config(env_file)
    except CredentialError as exc:
        return str(exc)
    return None


def main(argv: list[str], opener=_DIRECT) -> int:
    if len(argv) != 1:
        print("usage: atlassian_mcp.py <jira.env>", file=sys.stderr)
        return 2
    try:
        config = load_config(Path(argv[0]))
        verify_identity(config, opener)
    except CredentialError as exc:
        print(f"atlassian MCP has no credential: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(auth_headers(config)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
