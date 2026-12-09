import inspect
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from conftest import CONTEXT, RAW
from test_draft_provider import fake_client, payload

from semantic_entry.draft_provider import DraftProvider
from semantic_entry.errors import SemanticError, error_details, log_failure
from semantic_entry.history_tool import HistoryTool
from semantic_entry.provider import DEFAULT_MODEL, Provider
from semantic_entry.server import environment_dependencies

BASE = (
    "https://gateway.ai.cloudflare.com/v1/"
    + "a" * 32
    + "/jopie_test-1/google-ai-studio"
)
KEY = "sentinel-gemini-key"
TOKEN = "sentinel-gateway-token"
TEXT = "sentinel-private-expense"
PATHS = ["text", "text-tool", "text-stream"]


async def invoke(provider, path):
    if path == "text-tool":
        return await provider.with_tool(
            TEXT, CONTEXT, HistoryTool(AsyncMock(return_value=[]))
        )
    if path == "text-stream":
        return await provider.stream(TEXT, CONTEXT, AsyncMock())
    return await provider(TEXT, CONTEXT)


def dependencies(monkeypatch, client, url="", token=""):
    monkeypatch.setattr(
        "semantic_entry.server.os.environ",
        {
            "GEMINI_API_KEY": KEY,
            "SEMANTIC_AI_GATEWAY_URL": url,
            "CF_AIG_TOKEN": token,
        },
    )
    return environment_dependencies(client)


def success(path):
    data = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {"analysis": "已辨識支出。", "extraction": RAW}
                            )
                        }
                    ]
                },
            }
        ]
    }
    return (
        httpx.Response(200, text="data: " + json.dumps(data) + "\n\n")
        if path == "text-stream"
        else httpx.Response(200, json=data)
    )


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("gateway", [None, False, True])
async def test_request_shape(monkeypatch, path, gateway):
    requests = []

    def send(request):
        requests.append(request)
        return success(path)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        deps = dependencies(
            monkeypatch, client, BASE + "/" if gateway else "", TOKEN if gateway else ""
        )
        if gateway is None:
            monkeypatch.setattr(
                "semantic_entry.server.os.environ", {"GEMINI_API_KEY": KEY}
            )
            deps = environment_dependencies(client)
        await invoke(deps.extract_entry, path)
        actual = requests.pop()
        # The unchanged default provider supplies the baseline body for each call site.
        await invoke(Provider(client, KEY), path)
        baseline = requests.pop()
    operation = (
        "streamGenerateContent?alt=sse" if path == "text-stream" else "generateContent"
    )
    base = BASE if gateway else "https://generativelanguage.googleapis.com"
    assert str(actual.url) == f"{base}/v1beta/models/{DEFAULT_MODEL}:{operation}"
    assert actual.content == baseline.content
    expected = {"x-goog-api-key": KEY}
    if gateway:
        expected.update(
            {
                "cf-aig-authorization": "Bearer " + TOKEN,
                "cf-aig-collect-log-payload": "false",
                "cf-aig-skip-cache": "true",
                "cf-aig-metadata": '{"app":"jopie-semantic","path":"' + path + '"}',
            }
        )
    # HTTPX adds transport headers; compare the complete adapter-supplied header set.
    headers = {
        k: v for k, v in actual.headers.items() if k.startswith(("x-goog-", "cf-aig-"))
    }
    assert headers == expected
    assert all(s not in expected.get("cf-aig-metadata", "") for s in (KEY, TOKEN, TEXT))


INVALID = [
    (BASE, ""),
    ("", TOKEN),
    *[
        (url, TOKEN)
        for url in [
            BASE.replace("https:", "http:"),
            BASE.replace(".com/", ".com.evil.com/"),
            BASE.replace("https://", "https://user:pass@"),
            BASE + "?q=x",
            BASE + "#x",
            BASE.replace("/v1/", "/v2/"),
            BASE.replace("a" * 32, "a" * 31),
            BASE.replace("google-ai-studio", "openai"),
            BASE.replace(".com/", ".com:443/"),
            BASE + "//",
            BASE + "?",
            BASE + "#",
            BASE.replace("jopie_test-1", "bad.id"),
            BASE.replace("a" * 32, "g" * 32),
            BASE + "\n",
        ]
    ],
]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("url,token", INVALID)
async def test_fail_closed_before_request(monkeypatch, path, url, token, caplog):
    send = Mock(return_value=success(path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        deps = dependencies(monkeypatch, client, url, token)
        with pytest.raises(SemanticError) as exc:
            await invoke(deps.extract_entry, path)
    assert (exc.value.status, exc.value.code) == (502, "provider_configuration")
    send.assert_not_called()
    observed = json.dumps(error_details(exc.value)) + str(exc.value) + caplog.text
    assert all(s not in observed for s in (KEY, TOKEN, BASE))


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize(
    "failure", [401, 429, 500, "timeout", "transport", "invalid", "refusal"]
)
async def test_error_diagnostics(monkeypatch, path, gateway, failure, caplog):
    requests = []

    def send(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout(KEY + TOKEN + BASE)
        if failure == "transport":
            raise httpx.ConnectError(KEY + TOKEN + BASE)
        if failure == "invalid":
            return httpx.Response(200, text=KEY + TOKEN + BASE)
        if failure == "refusal":
            data = {"promptFeedback": {"blockReason": "SAFETY"}}
            return (
                httpx.Response(200, text="data: " + json.dumps(data) + "\n\n")
                if path == "text-stream"
                else httpx.Response(200, json=data)
            )
        return httpx.Response(
            failure, json={"error": {"message": KEY + TOKEN + BASE + TEXT}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        deps = dependencies(
            monkeypatch, client, BASE if gateway else "", TOKEN if gateway else ""
        )
        with pytest.raises(SemanticError) as exc:
            await invoke(deps.extract_entry, path)
    code = {
        "timeout": "provider_timeout",
        "invalid": "provider_invalid",
        "refusal": "provider_refusal",
    }.get(failure, "provider_error")
    assert (exc.value.status, exc.value.code) == (
        504 if failure == "timeout" else 502,
        code,
    )
    assert exc.value.diagnostics["upstreamVia"] == (
        "ai_gateway" if gateway else "direct"
    )
    if isinstance(failure, int):
        assert exc.value.diagnostics["upstreamHttpStatus"] == failure
    logs = []
    log_failure(logs.append, "extract", exc.value, None, 1)
    observed = str(exc.value) + json.dumps(logs) + caplog.text
    assert all(s not in observed for s in (KEY, TOKEN, BASE, TEXT))
    assert len(requests) == 1


@pytest.mark.parametrize(
    "url,token", [("", ""), (BASE, TOKEN), (BASE, ""), ("", TOKEN)]
)
@pytest.mark.parametrize("mode", ["image", "revise"])
@pytest.mark.parametrize("with_tool", [False, True])
async def test_drafts_remain_direct(monkeypatch, url, token, mode, with_tool):
    sdk = fake_client()
    factory = Mock(return_value=sdk)
    monkeypatch.setattr("semantic_entry.draft_provider.genai.Client", factory)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ) as client:
        deps = dependencies(monkeypatch, client, url, token)
        provider = deps.extract_drafts
        if with_tool:
            await provider.with_tool(
                payload(mode), CONTEXT, HistoryTool(AsyncMock(return_value=[]))
            )
        else:
            await provider(payload(mode), CONTEXT)
    factory.assert_called_once_with(api_key=KEY)
    config = sdk.aio.models.generate_content.call_args.kwargs["config"]
    assert not config.http_options.base_url
    assert not config.http_options.headers
    # Existing SDK test hook observes construction/config, rather than HTTP transport.
    source = inspect.getsource(DraftProvider)
    assert "SEMANTIC_AI_GATEWAY_URL" not in source and "CF_AIG_TOKEN" not in source
    assert "gateway" not in inspect.signature(DraftProvider).parameters
