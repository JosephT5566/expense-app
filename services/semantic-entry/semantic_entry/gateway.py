"""Request-time routing for the text adapter only."""

import json
import re

from .errors import SemanticError


def validate_gateway_url(value: str) -> str:
    if not re.fullmatch(
        r"https://gateway\.ai\.cloudflare\.com/v1/[A-Fa-f0-9]{32}/"
        r"[A-Za-z0-9_-]+/google-ai-studio/?",
        value,
    ):
        raise SemanticError(502, "provider_configuration")
    return value.rstrip("/")


def resolve_gateway(
    url: str, token: str, api_key: str, path: str
) -> tuple[str, dict[str, str]]:
    headers = {"x-goog-api-key": api_key}
    if not url and not token:
        return "https://generativelanguage.googleapis.com", headers
    if not url or not token:
        raise SemanticError(502, "provider_configuration")
    base = validate_gateway_url(url)
    headers.update(
        {
            "cf-aig-authorization": f"Bearer {token}",
            "cf-aig-collect-log-payload": "false",
            "cf-aig-skip-cache": "true",
            "cf-aig-metadata": json.dumps(
                {"app": "jopie-semantic", "path": path}, separators=(",", ":")
            ),
        }
    )
    return base, headers
