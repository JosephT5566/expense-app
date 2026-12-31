"""Single-version MCP resource. SDK 2.4 routes headerless requests to the
legacy handshake transport, while modern discovery omits initialize. Use
its wire models with one stateless dispatcher for both entry points.
"""

import asyncio
import json
import logging
import os
from collections import deque
from time import monotonic
from typing import cast

import httpx
import mcp.types as types
from fastapi import FastAPI, Request
from mcp.shared import inbound
from starlette.responses import JSONResponse, Response

from .contracts import JSON
from .errors import SemanticError
from .flows.runtime import Dependencies
from .mcp_auth import Caller, authenticate
from .query_tools import TOOLS, Permission, Tool
from .supabase import SupabaseAdapter

VERSION = "2026-07-28"
PRM = "/.well-known/oauth-protected-resource"
CAPABILITIES = types.ServerCapabilities(tools=types.ToolsCapability())
TIMEOUT = 10


def rpc_error(
    code: int, message: str, rid: object = None, status: int = 200
) -> Response:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
        status,
    )


def tool_result(data: JSON, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text=json.dumps(data, ensure_ascii=False, allow_nan=False)
            )
        ],
        structured_content=data,
        is_error=error,
    )


async def invoke(
    tool: Tool, args: JSON, caller: Caller, deps: Dependencies
) -> types.CallToolResult:
    start = monotonic()
    status = "error"
    count = 0
    try:
        async with asyncio.timeout(TIMEOUT):
            if tool.required_permission not in caller.permissions:
                status = "forbidden"
                return tool_result({"untrusted": True, "error": status}, True)
            issues = tool.validate(args)
            if issues:
                status = "invalid_arguments"
                return tool_result(
                    {"untrusted": True, "ok": False, "issues": issues}, True
                )
            context = await caller.db.load_context(caller.user)
            data = await tool.handler(caller.db, context, args)
            if data.get("ok") is False:
                status = "rejected"
                return tool_result(data, True)
            result = tool_result(data)
            count = data.get("row_count", len(data.get("expenses", [])))
            if "byCurrency" in data:
                count = sum(map(len, data["byCurrency"].values()))
            status = "ok"
            return result
    except SemanticError:
        raise
    except (ValueError, OverflowError):
        status = "invalid_arguments"
    except TimeoutError:
        status = "timeout"
    except Exception:
        status = "query_failed"
    finally:
        if deps.log:
            deps.log(
                dict(
                    tool=tool.name,
                    status=status,
                    duration_ms=int((monotonic() - start) * 1000),
                    row_count=count,
                )
            )
    return tool_result({"untrusted": True, "error": status}, True)


async def dispatch(
    request: Request, body: bytearray, caller: Caller, deps: Dependencies
) -> Response:
    try:
        raw = json.loads(body)
    except (ValueError, RecursionError):
        return rpc_error(-32700, "Parse error", status=400)
    try:
        message: types.JSONRPCNotification | types.JSONRPCRequest
        if isinstance(raw, dict) and "id" not in raw:
            message = types.JSONRPCNotification.model_validate(raw)
            rid = None
        else:
            rpc = types.JSONRPCRequest.model_validate(raw)
            message = rpc
            rid = rpc.id
    except ValueError:
        return rpc_error(-32600, "Invalid request", status=400)
    params = message.params or {}
    method = message.method
    headers = request.headers
    if inbound.find_duplicated_routing_header(headers.items()):
        return rpc_error(types.HEADER_MISMATCH, "Duplicate routing header", rid, 400)
    # Only the headerless handshake uses the legacy parameter shape.
    if (
        method in ("initialize", "notifications/initialized")
        and not any(
            key in headers for key in ("mcp-protocol-version", "mcp-method", "mcp-name")
        )
        and "_meta" not in params
    ):
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return rpc_error(
                    types.INVALID_PARAMS, "Missing protocolVersion", rid, 400
                )
            rejection = inbound.unsupported_protocol_version_rejection(
                version, [VERSION]
            )
        else:
            rejection = None
    else:
        route = inbound.classify_inbound_request(
            raw, headers=headers, supported_modern_versions=[VERSION]
        )
        rejection = route if isinstance(route, inbound.InboundLadderRejection) else None
    if rejection:
        error = types.ErrorData(
            code=rejection.code, message=rejection.message, data=rejection.data
        )
        return JSONResponse(
            {"jsonrpc": "2.0", "id": rid, "error": error.model_dump(exclude_none=True)},
            inbound.ERROR_CODE_HTTP_STATUS[rejection.code],
        )
    result: types.Result
    if method == "tools/call" and rid is not None:
        name = params.get("name")
        tool = TOOLS.get(name) if isinstance(name, str) else None
        if not tool:
            return rpc_error(-32602, "Unknown tool", rid)
        result = await invoke(tool, params.get("arguments", {}), caller, deps)
    else:
        await caller.db.load_context(caller.user)
        if rid is None:
            return Response(status_code=202)
        if method == "initialize":
            result = types.InitializeResult(
                protocol_version=VERSION,
                capabilities=CAPABILITIES,
                server_info=types.Implementation(name="JoPie", version="1"),
            )
        elif method == "server/discover":
            result = types.DiscoverResult(
                supported_versions=[VERSION], capabilities=CAPABILITIES
            )
        elif method == "ping":
            result = types.EmptyResult()
        elif method == "tools/list":
            result = types.ListToolsResult(
                tools=[
                    types.Tool(
                        name=t.name,
                        description=t.description,
                        input_schema=t.input_schema,
                        output_schema=t.output_schema,
                        annotations=types.ToolAnnotations(
                            read_only_hint=t.required_permission
                            == Permission.EXPENSES_READ
                        ),
                    )
                    for t in TOOLS.values()
                    if t.required_permission in caller.permissions
                ]
            )
        else:
            return rpc_error(-32601, "Method not found", rid)
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": rid,
            "result": result.model_dump(mode="json", by_alias=True, exclude_none=True),
        }
    )


def safe_http_log(record: logging.LogRecord) -> bool:
    # HTTPX logs full URLs at INFO, including search terms and payer filters.
    return not (
        isinstance(record.args, tuple)
        and any(
            isinstance(a, httpx.URL) and a.path.endswith("/rest/v1/expenses")
            for a in record.args
        )
    )


def register(app: FastAPI, deps: Dependencies | None) -> None:
    logging.getLogger("httpx").addFilter(safe_http_log)
    origins = {
        o.strip() for o in os.getenv("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip()
    }
    try:
        limit = max(1, int(os.getenv("MCP_RATE_LIMIT_PER_MINUTE", "60")))
    except ValueError:
        limit = 60
    calls: dict[str, deque[float]] = {}

    async def post(request: Request) -> Response:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if (
            scheme.lower() != "bearer"
            or not token
            or not token.isprintable()
            or " " in token
            or len(request.headers.getlist("authorization")) != 1
            or not token.isascii()
        ):
            raise SemanticError(401, "unauthorized")
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 65536:
                return Response(status_code=413)
            body.extend(part)
        dependencies: Dependencies = deps or request.app.state.deps
        db = cast(SupabaseAdapter, dependencies.create_adapter(token))
        caller = await authenticate(db, token)
        now = monotonic()
        for key in list(calls):
            if calls[key][-1] <= now - 60:
                del calls[key]
        recent = calls.setdefault(caller.user["id"], deque())
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= limit:
            return Response(status_code=429)
        recent.append(now)
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            return Response(status_code=415)
        return await dispatch(request, body, caller, dependencies)

    async def endpoint(request: Request) -> Response:
        origin = request.headers.get("origin")
        if origin is not None and (
            origin not in origins or len(request.headers.getlist("origin")) != 1
        ):
            return Response(status_code=403)
        metadata = request.url.path.startswith(PRM)
        allowed = "GET, OPTIONS" if metadata else "POST, OPTIONS"
        public = (os.getenv("MCP_PUBLIC_URL") or str(request.base_url) + "mcp").rstrip(
            "/"
        )
        if request.method == "OPTIONS":
            response = Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Methods": allowed,
                    "Access-Control-Allow-Headers": "Authorization, Content-Type, MCP-Protocol-Version, Mcp-Method, Mcp-Name",
                },
            )
        elif metadata and request.method == "GET":
            response = JSONResponse(
                {
                    "resource": public,
                    "authorization_servers": [
                        os.getenv("SUPABASE_URL", "").rstrip("/") + "/auth/v1"
                    ],
                    "bearer_methods_supported": ["header"],
                }
            )
        elif not metadata and request.method == "POST":
            try:
                response = await post(request)
            except SemanticError as exc:
                response = Response(status_code=exc.status)
                if exc.status == 401:
                    response.headers["WWW-Authenticate"] = (
                        f'Bearer resource_metadata="{public.removesuffix("/mcp")}{PRM}/mcp"'
                    )
            except Exception:
                response = Response(status_code=500)
        else:
            response = Response(status_code=405, headers={"Allow": allowed})
        if origin:
            response.headers.update(
                {
                    "Access-Control-Allow-Origin": origin,
                    "Vary": "Origin",
                    "Access-Control-Expose-Headers": "WWW-Authenticate",
                }
            )
        return response

    for path in ("/mcp", "/mcp/", PRM, PRM + "/mcp"):
        app.add_api_route(
            path,
            endpoint,
            methods=[
                "GET",
                "POST",
                "DELETE",
                "HEAD",
                "OPTIONS",
                "PUT",
                "PATCH",
                "TRACE",
                "CONNECT",
            ],
            include_in_schema=False,
        )
