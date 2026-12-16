"""Signed, caller-bound category questions. Payloads are readable by the caller."""

import base64
import hashlib
import hmac
import json
import re
import time
import unicodedata

from .contracts import JSON, RESUME_TOKEN, parse_resume_token


def signing_key(secret: str, kid: str) -> tuple[bytes, str] | None:
    if not secret or not re.fullmatch(r"[A-Za-z0-9]+", kid):
        return None
    return secret.encode(), kid


def binding(uid: str, request: JSON, reference_date: str) -> JSON:
    text = unicodedata.normalize("NFC", request["text"])
    return {
        "uid": uid,
        "rid": request["requestId"],
        "rd": reference_date,
        "th": hashlib.sha256(text.encode()).hexdigest(),
    }


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _signature(key: bytes, message: str) -> str:
    return _encode(hmac.digest(key, message.encode(), "sha256"))


def sign(key: tuple[bytes, str], identity: JSON, qid: str, extraction: JSON) -> str:
    secret, kid = key
    payload = {**identity, "qid": qid, "x": extraction, "exp": int(time.time()) + 86400}
    encoded = _encode(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    )
    message = f"v1.{kid}.{encoded}"
    return parse_resume_token(f"{message}.{_signature(secret, message)}")


def verify(key: tuple[bytes, str], token: str) -> JSON | None:
    secret, kid = key
    if not RESUME_TOKEN.fullmatch(token):
        return None
    parts = token.split(".")
    if len(parts) != 4 or parts[:2] != ["v1", kid] or not parts[2]:
        return None
    message, signature = token.rsplit(".", 1)
    if not hmac.compare_digest(_signature(secret, message), signature):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[2] + "===").decode())
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(payload, dict)
        or type(payload.get("exp")) is not int
        or payload["exp"] <= time.time()
        or not isinstance(payload.get("x"), dict)
        or payload["x"].get("categoryId", False) is not None
    ):
        return None
    return payload
