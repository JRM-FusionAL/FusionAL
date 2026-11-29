"""
Streamable HTTP MCP transport layer for FusionAL.

Exposes an aggregating proxy that surfaces every registered downstream MCP
server as namespaced tools on this server.

Built-in tools (disabled for Phase 0 — available via REST only):
  execute_code          - run Python in a subprocess (REST /execute only)
  generate_and_execute  - prompt → Claude writes Python → runs it (REST only)
  generate_mcp_project  - scaffold a new MCP server project (REST only)

Proxied tools (registered at startup from REGISTRY):
  <namespace>_<tool>    e.g. bi_nl_query, github_create_issue
"""

import asyncio
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools.base import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ConfigDict

from .ai_agent import (
    generate_and_execute as _generate_and_execute,
)
from .ai_agent import (
    generate_mcp_project as _gen_mcp_project,
)

logger = logging.getLogger("fusional.proxy")

_PROTECTED_SHOWCASE = {
    "api-integration-hub", "business-intelligence-mcp",
    "content-automation-mcp", "github-mcp-safe", "intelligence-mcp",
}


# Recall is owner-only: it takes a bearer key and only its read tools are proxied.
_RECALL_SERVER = "fusional-recall"
_RECALL_ORIGINS = frozenset({"http://127.0.0.1:8107", "http://host.docker.internal:8107"})
# Explicit allowlist per upstream; a new upstream tool (e.g. a write tool) is
# NOT exposed until it is added here.
_GITHUB_SERVER = "github-mcp-safe"
_INTEL_SERVER = "intelligence-mcp"
_SCOPED_READERS = {
    _GITHUB_SERVER: ("http://127.0.0.1:8105", "FUSIONAL_GITHUB_ORIGIN", "FUSIONAL_GITHUB_READ_KEY"),
    _INTEL_SERVER: ("http://127.0.0.1:8104", "FUSIONAL_INTELLIGENCE_ORIGIN", "FUSIONAL_INTELLIGENCE_READ_KEY"),
}
_TOOL_ALLOWLIST = {
    _RECALL_SERVER: frozenset({"recall", "get", "list_recent", "verify"}),
    _INTEL_SERVER: frozenset({
        "intelligence_get_hot_topics", "intelligence_find_business_leads",
        "intelligence_get_trending_repos", "intelligence_daily_pulse",
    }),
    _GITHUB_SERVER: frozenset({"list_issues", "bulk_analyze_issues", "get_rate_limit_status"}),
}
_recall_key_warned = False


def _tool_allowed(server_name: str, tool_name: str) -> bool:
    allowed = _TOOL_ALLOWLIST.get(server_name)
    return allowed is None or tool_name in allowed


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}".lower()


def _downstream_client(server_name: str, timeout: float, mcp_url: str | None = None) -> httpx.AsyncClient:
    global _recall_key_warned
    headers = {}
    follow_redirects = True
    if server_name in _SCOPED_READERS:
        origin, origin_var, read_var = _SCOPED_READERS[server_name]
        if os.getenv(origin_var) != origin or mcp_url != f"{origin}/mcp/":
            raise RuntimeError(f"{server_name} receiver origin or MCP endpoint is not approved")
        key = os.getenv(read_var, "").strip()
        if not key:
            raise RuntimeError(f"{read_var} is required for {server_name}")
        return httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False, headers={"X-API-Key": key},
        )
    if server_name in _PROTECTED_SHOWCASE:
        key = os.getenv("SHOWCASE_MCP_API_KEY", "").strip()
        if not key:
            raise RuntimeError("SHOWCASE_MCP_API_KEY is required for showcase proxy tools")
        headers["X-API-Key"] = key
    elif server_name == _RECALL_SERVER:
        # Never follow redirects: the credential must not leave the exact origin.
        follow_redirects = False
        if mcp_url and _origin(mcp_url) in _RECALL_ORIGINS:
            key = os.getenv("RECALL_API_KEY", "").strip()
            if key:
                headers["Authorization"] = f"Bearer {key}"
            elif not _recall_key_warned:
                _recall_key_warned = True
                logger.warning("proxy.recall RECALL_API_KEY is not set; Recall requests will be unauthenticated")
        else:
            logger.warning("proxy.recall origin is not the expected Recall origin; no credential sent")
    return httpx.AsyncClient(timeout=timeout, follow_redirects=follow_redirects, headers=headers)

mcp = FastMCP(
    "fusional",
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    ),
)

# Injected by main.py after audit module is resolved; no-op if unavailable.
_record_tool_call = None


def set_audit_hook(fn) -> None:
    """Wire in the audit.record_tool_call function once the module is loaded."""
    global _record_tool_call
    _record_tool_call = fn


# ---------------------------------------------------------------------------
# Built-in tools
# ---------------------------------------------------------------------------

# NOT registered as MCP tool — Phase 0 security gate.
# Available to REST /execute endpoint only.
def execute_code(code: str, timeout: int = 5) -> dict:
    import shutil
    import subprocess
    import sys
    import tempfile

    timeout = min(max(timeout, 1), 30)
    tmpdir = tempfile.mkdtemp(prefix="fusional-")
    script_path = f"{tmpdir}/script.py"
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(code)
    try:
        proc = subprocess.run(
            [sys.executable, script_path],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {"stdout": proc.stdout, "stderr": proc.stderr, "returncode": proc.returncode}
    except subprocess.TimeoutExpired:
        return {"error": "Execution timed out", "returncode": -1}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# NOT registered as MCP tool — Phase 0 security gate.
def generate_and_execute(prompt: str, timeout: int = 10) -> dict:
    return _generate_and_execute(prompt, provider="claude", timeout=timeout, use_docker=False)


# NOT registered as MCP tool — Phase 0 security gate.
# Available to REST /generate endpoint only.
def generate_mcp_project(description: str) -> dict:
    result = _gen_mcp_project(description, provider="claude", build=False)
    return {"out_dir": result["out_dir"], "files": result["files"]}


# ---------------------------------------------------------------------------
# Aggregating proxy — schema-preserving tool registration
# ---------------------------------------------------------------------------

class _PassthroughArgModel(ArgModelBase):
    """Pydantic model that accepts any extra fields and passes them all through.

    Used for proxy tools so the actual argument validation is left to the
    downstream MCP server, not FastMCP.
    """
    model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

    def model_dump_one_level(self) -> dict[str, Any]:
        # Return all declared fields + any extra (unknown) fields
        result: dict[str, Any] = {}
        for field_name, field_info in self.__class__.model_fields.items():
            value = getattr(self, field_name)
            output_name = field_info.alias if field_info.alias else field_name
            result[output_name] = value
        if self.model_extra:
            result.update(self.model_extra)
        return result


def _make_passthrough_tool(
    name: str,
    description: str,
    input_schema: dict,
    fn,
) -> Tool:
    """Construct a FastMCP Tool with a custom JSON schema and a passthrough fn."""
    # Build a FuncMetadata whose arg_model accepts any dict
    meta = FuncMetadata(arg_model=_PassthroughArgModel)
    return Tool(
        fn=fn,
        name=name,
        title=None,
        description=description,
        parameters=input_schema,
        fn_metadata=meta,
        is_async=True,
        context_kwarg=None,
        annotations=None,
    )


def _server_namespace(server_name: str) -> str:
    """Derive a short namespace prefix from a server name.

    Examples:
      business-intelligence-mcp  → bi
      api-integration-hub        → api
      content-automation-mcp     → content
      github-mcp-safe            → github
      intelligence-mcp           → intel
      fusional-recall            → recall
    """
    _overrides = {
        "business-intelligence-mcp": "bi",
        "api-integration-hub": "api",
        "content-automation-mcp": "content",
        "github-mcp-safe": "github",
        "intelligence-mcp": "intel",
        "fusional-recall": "recall",
        "kb-server": "kb",
    }
    if server_name in _overrides:
        return _overrides[server_name]
    slug = server_name.removesuffix("-mcp").removesuffix("-safe").removesuffix("-hub")
    return slug.split("-")[0]


def _proxy_tool_name(namespace: str, tool_name: str) -> str:
    """Build a valid MCP tool name: <namespace>_<tool> (a-z0-9_- only, max 64)."""
    safe_tool = tool_name.replace("-", "_")
    return f"{namespace}_{safe_tool}"[:64]


def _make_proxy_fn(mcp_url: str, tool_name: str, proxied_name: str, server_name: str):
    """Return an async function that proxies calls to a downstream MCP tool."""

    async def proxy(**kwargs: Any) -> dict:
        if not _tool_allowed(server_name, tool_name):
            raise PermissionError(f"tool not exposed by gateway: {proxied_name}")
        t0 = time.monotonic()
        status = "success"
        error_str = ""
        epistemic_meta: dict | None = None
        try:
            async with (
                streamable_http_client(mcp_url, http_client=_downstream_client(server_name, 30.0, mcp_url)) as (read, write, _),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                result = await session.call_tool(tool_name, kwargs)
                # call_tool returns isError=True on tool-level failures; it does not raise.
                if getattr(result, "isError", False):
                    status = "error"
                    error_str = " ".join(
                        getattr(c, "text", "") for c in result.content if hasattr(c, "text")
                    )[:500]
                # Phase 1: tag every result with its epistemic envelope
                # (tier, sha256, downstream_use). Tagging only — no
                # enforcement yet. Falls back to the raw payload if the
                # epistemics module is unavailable.
                content_list = [c.model_dump() for c in result.content]
                payload: dict = {"content": content_list}
                try:
                    from .epistemics import (
                        ENFORCEMENT_ENABLED,
                        STATUS_MAP,
                        classify_tool,
                        result_sha256,
                        wrap_result,
                    )
                    if ENFORCEMENT_ENABLED:
                        tier = classify_tool(proxied_name)
                    else:
                        tier = "READONLY"
                    if ENFORCEMENT_ENABLED and tier != "READONLY":
                        # Claim gate: hold the payload, disclose a notice.
                        from .claim_gate import get_hold_store
                        notice = get_hold_store().put(
                            sha256=result_sha256(content_list),
                            tool=proxied_name,
                            tier=tier,
                            status=str(STATUS_MAP[tier]["epistemic_status"]),
                            content=content_list,
                            args=kwargs,
                        )
                        payload = notice
                        epistemic_meta = notice["epistemic"]
                    else:
                        payload = wrap_result(proxied_name, content_list)
                        epistemic_meta = payload.get("epistemic")
                except Exception as exc:  # noqa: BLE001 -- never break the proxy path on an epistemics-wrapping failure
                    logger.warning("epistemics.wrap_failed tool=%s error=%s", proxied_name, exc)
                return payload
        except Exception as exc:
            status = "error"
            error_str = str(exc)
            raise
        finally:
            duration_ms = (time.monotonic() - t0) * 1000
            if _record_tool_call is not None:
                try:
                    _record_tool_call(
                        proxied_name, status, duration_ms, error=error_str,
                        sha256=(epistemic_meta or {}).get("sha256", ""),
                        epistemic_status=(epistemic_meta or {}).get("epistemic_status", ""),
                    )
                except Exception as exc:  # noqa: BLE001 -- audit logging must never break the proxied call itself
                    logger.debug("audit.record_failed tool=%s error=%s", proxied_name, exc)

    proxy.__name__ = tool_name
    return proxy


async def register_downstream_tools(registry: dict) -> None:
    """Fetch tool manifests from all registered downstream MCP servers and
    add proxy tools to the FusionAL MCP server.

    Called once from the FastAPI lifespan after the registry is loaded.
    Failures are logged as warnings — a down downstream does NOT prevent
    FusionAL from starting.
    """
    existing_names = {t.name for t in (await mcp.list_tools())}

    for server_name, server_info in registry.items():
        # Prefer native_url (host networking) when running outside Docker,
        # then internal_url (Docker bridge), then url as fallback.
        import os as _os
        _in_docker = _os.path.exists("/.dockerenv")
        base_url = (
            (server_info.get("native_url") if not _in_docker else None)
            or server_info.get("internal_url")
            or server_info.get("url", "")
        ).rstrip("/")
        if not base_url:
            continue

        mcp_url = base_url + ("/mcp/" if server_name in _SCOPED_READERS else "/mcp")
        namespace = _server_namespace(server_name)

        try:
            # Retry once after a short delay to handle startup race conditions
            # (e.g. kb-server's MCP thread may not be bound when FusionAL starts).
            tools_result = None
            last_exc: Exception | None = None
            for attempt in range(2):
                try:
                    async with (
                        streamable_http_client(mcp_url, http_client=_downstream_client(server_name, 5.0, mcp_url)) as (read, write, _),
                        ClientSession(read, write) as session,
                    ):
                        await session.initialize()
                        tools_result = await session.list_tools()
                    break
                except Exception as exc:  # noqa: BLE001 -- retried once, then re-raised below via last_exc if still unset
                    last_exc = exc
                    if attempt == 0:
                        await asyncio.sleep(3)

            if tools_result is None:
                raise last_exc  # type: ignore[misc]

            registered = 0
            for tool in tools_result.tools:
                if not _tool_allowed(server_name, tool.name):
                    continue
                proxied_name = _proxy_tool_name(namespace, tool.name)
                if proxied_name in existing_names:
                    continue

                proxy_fn = _make_proxy_fn(mcp_url, tool.name, proxied_name, server_name)
                tool_obj = _make_passthrough_tool(
                    name=proxied_name,
                    description=f"[{server_name}] {tool.description or tool.name}"[:512],
                    input_schema=tool.inputSchema or {"type": "object", "properties": {}},
                    fn=proxy_fn,
                )
                mcp._tool_manager._tools[proxied_name] = tool_obj
                existing_names.add(proxied_name)
                registered += 1

            logger.info(
                "proxy.registered server=%s namespace=%s tools=%d",
                server_name, namespace, registered,
            )

        except Exception as exc:  # noqa: BLE001 -- one downstream server failing to register must not abort the others
            logger.warning(
                "proxy.skip server=%s url=%s error=%s",
                server_name, mcp_url, exc,
            )
