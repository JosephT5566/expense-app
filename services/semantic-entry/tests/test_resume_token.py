import hmac
from unittest.mock import Mock

import pytest
from conftest import REQUEST
from test_resume import KEY

from semantic_entry import resume_token as rt


def test_roundtrip(monkeypatch):
    identity = rt.binding("a", REQUEST, "2026-03-01")
    raw = {"categoryId": None, "note": "午餐"}
    monkeypatch.setattr(rt.time, "time", lambda: 100)
    token = rt.sign(KEY, identity, "q", raw)
    compare = Mock(wraps=hmac.compare_digest)
    monkeypatch.setattr(hmac, "compare_digest", compare)
    assert rt.verify(KEY, token) == {**identity, "qid": "q", "x": raw, "exp": 86500}
    compare.assert_called_once()
    version, kid, data, sig = token.split(".")
    for bad in [
        token.replace(data, "A" + data),
        token.replace(sig, "A" + sig),
        token.replace(kid, "old"),
        token.replace(version, "v2"),
        "bad",
        "x" * 4097,
        token + "=",
    ]:
        assert rt.verify(KEY, bad) is None
    assert rt.verify((b"test-only-other", "test"), token) is None
    monkeypatch.setattr(rt.time, "time", lambda: 86500)
    assert rt.verify(KEY, token) is None
    with pytest.raises(ValueError):
        rt.sign(KEY, identity, "q", {**raw, "note": "x" * 4096})


def test_key_and_text():
    assert rt.signing_key("test-only-resume", "test") == KEY
    for secret, kid in [("", "test"), ("test-only", ""), ("test-only", "a.b")]:
        assert rt.signing_key(secret, kid) is None
    assert rt.binding("a", {**REQUEST, "text": "é"}, "d") == rt.binding(
        "a", {**REQUEST, "text": "e\u0301"}, "d"
    )
