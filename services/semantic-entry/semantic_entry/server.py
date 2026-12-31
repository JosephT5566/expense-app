import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial

import httpx
import uvicorn
from fastapi import FastAPI, Request
from starlette.responses import Response

from .contracts import JSON
from .draft_provider import DraftProvider
from .graph import Dependencies
from .handler import handle
from .images import GcsImageStore
from .provider import DEFAULT_MODEL, Provider
from .resume_token import signing_key
from .router import parse_mode, route_expense
from .supabase import SupabaseAdapter
from .tracing import TraceRequests, create_client

# Force external payload tracing off, including environment-enabled tracing.
os.environ["LANGCHAIN_TRACING_V2"] = "false"
os.environ["LANGSMITH_TRACING"] = "false"


def sanitize_langfuse_log(record: logging.LogRecord) -> bool:
    # The SDK catches score failures internally, including in its consumer thread.
    if record.levelno >= logging.WARNING or record.exc_info:
        record.msg = '{"node":"feedback","status":"export_failed"}'
        record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
    return True


def allow_httpx_log(record: logging.LogRecord) -> bool:
    # HTTPX's INFO request log includes the Workers AI account ID in the URL.
    return not (
        isinstance(record.args, tuple)
        and any(
            isinstance(arg, httpx.URL)
            and arg.host == "api.cloudflare.com"
            and arg.path.startswith("/client/v4/accounts/")
            for arg in record.args
        )
    )


def environment_dependencies(client: httpx.AsyncClient) -> Dependencies:
    names = json.loads(os.environ.get("SEMANTIC_MEMBER_NAMES", "{}"))
    if not isinstance(names, dict) or any(
        not isinstance(v, str) for v in names.values()
    ):
        raise ValueError("Invalid SEMANTIC_MEMBER_NAMES configuration")

    def adapter(token: str) -> SupabaseAdapter:
        return SupabaseAdapter(
            client,
            os.environ.get("SUPABASE_URL", ""),
            os.environ.get("SUPABASE_PUBLISHABLE_KEY", ""),
            names,
            token,
        )

    def log(event: JSON) -> None:
        print(json.dumps(event), flush=True)

    provider = Provider(
        client,
        os.environ.get("GEMINI_API_KEY", ""),
        os.environ.get("SEMANTIC_MODEL", DEFAULT_MODEL),
        gateway_url=os.environ.get("SEMANTIC_AI_GATEWAY_URL", ""),
        gateway_token=os.environ.get("CF_AIG_TOKEN", ""),
    )
    router_mode = parse_mode(os.environ.get("SEMANTIC_SYSTEM_ONE_MODE"))
    if router_mode != "off":
        logging.getLogger("httpx").addFilter(allow_httpx_log)
    return Dependencies(
        adapter,
        provider,
        log,
        tuple(
            o.strip()
            for o in os.environ.get("SEMANTIC_ALLOWED_ORIGINS", "").split(",")
            if o.strip()
        ),
        stream_entry=provider.stream,
        router_mode=router_mode,
        resume_key=signing_key(
            os.environ.get("SEMANTIC_RESUME_HMAC_KEY", ""),
            os.environ.get("SEMANTIC_RESUME_HMAC_KID", ""),
        ),
        route_expense=(
            partial(
                route_expense,
                client=client,
                gateway_url=provider.gateway_url,
                gateway_token=provider.gateway_token,
                workers_token=os.environ.get("CF_WORKERS_AI_TOKEN", ""),
            )
            if router_mode != "off"
            else None
        ),
        extract_drafts=DraftProvider(
            api_key=os.environ.get("GEMINI_API_KEY", ""),
            model=os.environ.get("SEMANTIC_MODEL", DEFAULT_MODEL),
        ),
        image_store=(
            GcsImageStore(bucket)
            if (bucket := os.environ.get("SEMANTIC_UPLOAD_BUCKET"))
            else None
        ),
    )


def create_app(deps: Dependencies | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with httpx.AsyncClient(
            timeout=30, transport=httpx.AsyncHTTPTransport(retries=0)
        ) as client:
            app.state.deps = deps or environment_dependencies(client)
            app.state.tracing = create_client()
            if app.state.tracing is not None:
                logger = logging.getLogger("langfuse")
                logger.addFilter(sanitize_langfuse_log)
                for child in logger.getChildren():
                    child.addFilter(sanitize_langfuse_log)
            try:
                yield
            finally:
                if app.state.tracing is not None:
                    with suppress(Exception):
                        await asyncio.to_thread(app.state.tracing.shutdown)

    mcp_enabled = os.getenv("MCP_ENABLED", "").lower() in {"1", "true"}

    async def endpoint(request: Request) -> Response:
        if not mcp_enabled and request.url.path in (
            "/mcp",
            "/mcp/",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            return Response(status_code=404)
        return await handle(request, deps or request.app.state.deps)

    app = FastAPI(
        lifespan=lifespan,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        redirect_slashes=False,
    )
    app.add_middleware(TraceRequests)
    # Read Request directly so the portable validators, body limit and wire
    # errors remain authoritative instead of FastAPI's automatic validation.
    app.add_api_route("/health", endpoint, methods=["GET"], name="health")
    app.add_api_route(
        "/semantic-entry", endpoint, methods=["POST"], name="create_entry"
    )
    app.add_api_route(
        "/semantic-entry/uploads", endpoint, methods=["POST"], name="upload_images"
    )
    app.add_api_route(
        "/semantic-entry/uploads/urls", endpoint, methods=["POST"], name="read_images"
    )
    app.add_api_route(
        "/semantic-entry/{requestId}/feedback",
        endpoint,
        methods=["POST"],
        name="feedback",
    )
    app.add_api_route(
        "/semantic-entry/{requestId}",
        endpoint,
        methods=["GET"],
        name="lookup_entry",
    )
    if mcp_enabled:
        from .mcp_endpoint import register

        register(app, deps)

    # Last route preserves CORS preflight and JSON errors for unknown paths
    # and unsupported methods, including origin checks before route errors.
    app.add_api_route(
        "/{path:path}",
        endpoint,
        methods=[
            "GET",
            "POST",
            "OPTIONS",
            "HEAD",
            "PUT",
            "PATCH",
            "DELETE",
            "TRACE",
            "CONNECT",
        ],
        include_in_schema=False,
    )
    return app


def main() -> None:
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,
        timeout_keep_alive=5,
    )


if __name__ == "__main__":
    main()
