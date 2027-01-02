#!/usr/bin/env python3
"""Print the Authorization header for the Atlassian MCP server, as a Claude Code `headersHelper`.

Usage: atlassian_mcp.py <jira.env>

Claude Code runs this when it connects, so the credential never appears in the claude command line
or environment. It is read from the principal's own env file (`JIRA_API_TOKEN`, the
service account's API key), under the same file checks as notion_mcp.py. Only stdout carries the header;
errors never contain the file's contents.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from notion_mcp import LaunchError, read_env_values

TOKEN_KEY = "JIRA_API_TOKEN"


def auth_headers(env_file: Path) -> dict[str, str]:
    # A service-account API key is sent as a bearer credential; Basic is for a person's API token.
    values = read_env_values(env_file, (TOKEN_KEY,))
    return {"Authorization": f"Bearer {values[TOKEN_KEY]}"}


def env_file_problem(env_file: Path) -> str | None:
    """Why the helper would refuse this file, or None; never returns a value from it."""
    try:
        read_env_values(env_file, (TOKEN_KEY,))
    except LaunchError as exc:
        return str(exc)
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: atlassian_mcp.py <jira.env>", file=sys.stderr)
        return 2
    try:
        headers = auth_headers(Path(argv[0]))
    except LaunchError as exc:
        print(f"atlassian MCP has no credential: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(headers))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
