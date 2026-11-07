"""
FusionAL - FastAPI MCP Execution Server

Core execution engine for MCP servers with Docker sandboxing support.
Provides REST APIs for code execution, MCP server registration, and catalog management.

Security: API key auth + rate limiting via shared common/security.py
         (sourced from mcp-consulting-kit/showcase-servers/common/)
"""

import asyncio
import json
import logging
import os
import re
import socket
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiohttp
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

# --- Security module: cross-platform path resolution ---
_this_file = Path(__file__).resolve()
_SECURITY_CANDIDATES = [
    _this_file.parent / "common",
    Path.home() / "Projects" / "mcp-consulting-kit" / "showcase-servers" / "common",
    Path.home() / "projects" / "mcp-consulting-kit" / "showcase-servers" / "common",
    Path.home() / "mcp-consulting-kit" / "showcase-servers" / "common",
]

if len(_this_file.parents) > 2:
    _SECURITY_CANDIDATES.append(
        _this_file.parents[2] / "mcp-consulting-kit" / "showcase-servers" / "common"
    )

if len(_this_file.parents) > 3:
    _SECURITY_CANDIDATES.append(
        _this_file.parents[3] / "mcp-consulting-kit" / "showcase-servers" / "common"
    )

for _candidate in _SECURITY_CANDIDATES:
    if _candidate.exists() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
        break

try:
    from security import (
        configure_cors,
        configure_observability,
        enforce_rate_limit,
        initialize_rate_limit_store,
        verify_api_key,
    )
    _SECURITY_ENABLED = True
except ImportError:
    _SECURITY_ENABLED = False

if not _SECURITY_ENABLED:
    raise RuntimeError("FusionAL security module is required; refusing to start without authentication")

try:
    from tracing import configure_tracing
    _TRACING_IMPORTABLE = True
except ImportError:
    _TRACING_IMPORTABLE = False

try:
    from audit import get_audit_store, record_tool_call, records_to_csv, records_to_json
    _AUDIT_ENABLED = True
except ImportError:
    _AUDIT_ENABLED = False

# --- MCP transport + aggregating proxy ---
from .mcp_transport import mcp, register_downstream_tools, set_audit_hook

# Wire the audit hook so proxied tool calls are recorded
if _AUDIT_ENABLED:
    set_audit_hook(record_tool_call)

# --- Docker runner ---
run_in_docker: Callable[..., dict] | None
try:
    from .runner_docker import run_in_docker as _run_in_docker

    run_in_docker = _run_in_docker
except Exception:  # noqa: BLE001 -- optional dependency; any import failure disables the docker runner
    run_in_docker = None

from .ai_agent import generate_python_from_claude, generate_python_from_openai

PORT = int(os.getenv("PORT", "8009"))
LOGGER = logging.getLogger("fusional.main")

# --- MCP sub-app must exist before FastAPI() so its session-manager lifespan
# gets wired into the parent app via _lifespan. Mounting alone does not propagate it.
mcp.settings.streamable_http_path = "/"
mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def _lifespan(app):
    """Wrap the MCP session-manager lifespan, then register downstream proxy tools."""
    async with mcp_app.router.lifespan_context(app):
        await register_downstream_tools(REGISTRY)
        yield


# --- App ---
app = FastAPI(
    title="FusionAL - MCP Execution Server",
    description="AI-powered MCP server builder and executor with Docker sandboxing",
    version="1.0.0",
    lifespan=_lifespan,
)

if _SECURITY_ENABLED:
    configure_cors(app)
    configure_observability(app)
    initialize_rate_limit_store(app)

if _TRACING_IMPORTABLE:
    configure_tracing(app)


@app.middleware("http")
async def authenticate_mcp(request: Request, call_next):
    """REST dependencies do not run for a mounted FastMCP application."""
    if request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
        key = request.headers.get("X-API-Key")
        if not key:
            scheme, _, bearer = request.headers.get("Authorization", "").partition(" ")
            if scheme.lower() == "bearer":
                key = bearer.strip()
        try:
            verify_api_key(request, key)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return await call_next(request)

app.mount("/mcp", mcp_app)
from fastapi.staticfiles import StaticFiles

_wk_dir = os.environ.get("WELL_KNOWN_DIR", os.path.join(os.path.dirname(__file__), "..", "well-known"))
if os.path.isdir(_wk_dir):
    app.mount("/.well-known", StaticFiles(directory=_wk_dir), name="well-known")


def _auth():
    pass


def _rate():
    pass


if _SECURITY_ENABLED:
    _auth = verify_api_key
    _rate = enforce_rate_limit


# ── Models ───────────────────────────────────────────────────────────��[...]

class ExecRequest(BaseModel):
    language: str = "python"
    code: str
    timeout: int = 5
    use_docker: bool | None = True
    memory_mb: int | None = 128


class RegisterRequest(BaseModel):
    name: str
    description: str | None = None
    url: str | None = None
    metadata: dict | None = None


class GenerateRequest(BaseModel):
    prompt: str
    sandbox: bool = True


# ── Registry ───────────────────────────────────────────────────────────[...]

REGISTRY: dict = {}
REGISTRY_FILE = os.path.join(os.getcwd(), "mcp_registry.json")

# Showcase servers: `url` is the external/catalog URL; `internal_url` is used
# by the aggregating proxy when connecting from inside the Docker network.
_SHOWCASE_SERVERS = {
    "business-intelligence-mcp": {
        "description": "Natural language → SQL queries against PostgreSQL/MySQL/SQLite",
        "url": "http://localhost:8101",
        "internal_url": "http://business-intelligence-mcp:8101",
        "native_url": "http://127.0.0.1:8101",
        "metadata": {"version": "0.3.0", "tools": ["nl_query"], "port": 8101, "source": "mcp-consulting-kit"},
        "registered_at": "2026-02-23T00:00:00"
    },
    "api-integration-hub": {
        "description": "Slack, GitHub, and Stripe integrations via natural language",
        "url": "http://localhost:8102",
        "internal_url": "http://api-integration-hub:8102",
        "native_url": "http://127.0.0.1:8102",
        "metadata": {"version": "0.3.0", "tools": ["slack/send", "github/create-issue", "stripe/customer"], "port": 8102, "source": "mcp-consulting-kit"},
        "registered_at": "2026-02-23T00:00:00"
    },
    "content-automation-mcp": {
        "description": "Web scraping, link extraction, table parsing, and RSS feeds",
        "url": "http://localhost:8103",
        "internal_url": "http://content-automation-mcp:8103",
        "native_url": "http://127.0.0.1:8103",
        "metadata": {"version": "0.3.0", "tools": ["scrape/article", "scrape/links", "scrape/tables", "rss/parse"], "port": 8103, "source": "mcp-consulting-kit"},
        "registered_at": "2026-02-23T00:00:00"
    },
    "github-mcp-safe": {
        "description": "Safe GitHub API operations (list issues, create issue, search code)",
        "url": "http://localhost:8105",
        "internal_url": "http://github-mcp-safe:8105",
        "native_url": "http://127.0.0.1:8105",
        "metadata": {"version": "0.3.0", "tools": ["github_list_issues", "github_create_issue"], "port": 8105, "source": "mcp-consulting-kit"},
        "registered_at": "2026-02-23T00:00:00"
    },
    "intelligence-mcp": {
        "description": "Intelligence and research tools",
        "url": "http://localhost:8104",
        "internal_url": "http://intelligence-mcp:8104",
        "native_url": "http://127.0.0.1:8104",
        "metadata": {"version": "0.3.0", "tools": [], "port": 8104, "source": "mcp-consulting-kit"},
        "registered_at": "2026-02-23T00:00:00"
    },
    # Host-network services (systemd, not Docker) — reachable via host.docker.internal
    # when FusionAL runs in Docker, or 127.0.0.1 when running natively.
    "fusional-recall": {
        "description": "Semantic recall and solved-issues memory search",
        "url": "http://localhost:8107",
        "internal_url": "http://host.docker.internal:8107",
        "native_url": "http://127.0.0.1:8107",
        "metadata": {"version": "0.1.0", "tools": ["recall"], "port": 8107, "source": "fusional"},
        "registered_at": "2026-05-31T00:00:00"
    },
    "kb-server": {
        "description": "FusionAL knowledge base search",
        "url": "http://localhost:8106",
        "internal_url": "http://host.docker.internal:8108",
        "native_url": "http://127.0.0.1:8108",
        "metadata": {"version": "0.1.0", "tools": ["search"], "rest_port": 8106, "port": 8108, "source": "fusional"},
        "registered_at": "2026-05-31T00:00:00"
    },
}


def _load_registry():
    REGISTRY.update(_SHOWCASE_SERVERS)
    try:
        if os.path.exists(REGISTRY_FILE):
            with open(REGISTRY_FILE, "r", encoding="utf-8") as f:
                REGISTRY.update(json.load(f))
    except Exception as exc:  # noqa: BLE001 -- registry file may be missing/corrupt; fall back to showcase defaults
        LOGGER.warning("Failed loading registry file %s: %s", REGISTRY_FILE, exc)


def _save_registry():
    try:
        with open(REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(REGISTRY, f, indent=2)
    except Exception as exc:  # noqa: BLE001 -- best-effort persistence; any I/O failure is logged, not fatal
        LOGGER.warning("Failed saving registry file %s: %s", REGISTRY_FILE, exc)


_load_registry()


_SAFE_SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")


def _slugify_server_name(prompt: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", prompt.lower()).strip("-")
    if not slug:
        slug = "generated-server"
    if not slug.endswith("-mcp"):
        slug = f"{slug}-mcp"
    return slug[:80]


_GENERATED_NETWORK_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")


def _generated_network_name() -> str:
    name = os.getenv("FUSIONAL_GENERATED_NETWORK", "fusional-generated")
    if not _GENERATED_NETWORK_RE.fullmatch(name):
        raise RuntimeError("Invalid FUSIONAL_GENERATED_NETWORK")
    return name


async def _docker(*args: str, timeout: float = 15) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"docker {args[0]} timed out")
    return proc.returncode, out.decode(errors="ignore").strip(), err.decode(errors="ignore").strip()


async def _ensure_generated_network() -> str:
    """Return the sandbox network name, creating it as --internal if missing.

    Refuses to run if a network with that name exists but is not internal,
    so generated code never gets a route to the internet or the LAN.
    """
    name = _generated_network_name()
    rc, out, _ = await _docker("network", "inspect", "-f", "{{.Internal}}", name)
    if rc != 0:
        rc, _, err = await _docker("network", "create", "--driver", "bridge", "--internal", name)
        if rc != 0:
            raise RuntimeError(f"Could not create sandbox network: {err[:300]}")
        rc, out, _ = await _docker("network", "inspect", "-f", "{{.Internal}}", name)
    if rc != 0 or out != "true":
        raise RuntimeError(f"Sandbox network {name!r} exists but is not internal; refusing to start")
    return name


async def _generated_container_ip(container_name: str, network: str) -> str:
    import ipaddress

    fmt = "{{(index .NetworkSettings.Networks \"" + network + "\").IPAddress}}"
    rc, out, err = await _docker("inspect", "-f", fmt, container_name)
    if rc != 0:
        raise RuntimeError(f"Could not inspect sandbox container: {err[:300]}")
    return str(ipaddress.ip_address(out))


def _find_available_port(start: int = 8200, end: int = 8299) -> int:
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            in_use = sock.connect_ex(("127.0.0.1", port)) == 0
            if not in_use:
                return port
    raise RuntimeError(f"No available ports in range {start}-{end}")


def _extract_tools_from_code(code: str) -> list[str]:
    tools: list[str] = []
    for match in re.finditer(r"@mcp\\.tool\\((.*?)\\)", code, flags=re.DOTALL):
        args_text = match.group(1)
        name_match = re.search(r"name\\s*=\\s*[\"']([^\"']+)[\"']", args_text)
        if name_match:
            tools.append(name_match.group(1))

    if tools:
        return sorted(set(tools))

    for match in re.finditer(r"def\\s+([a-zA-Z_][a-zA-Z0-9_]*)\\s*\\(", code):
        fn_name = match.group(1)
        if not fn_name.startswith("_"):
            tools.append(fn_name)

    return sorted(set(tools))[:20]


def _generate_local_server_code(server_name: str, user_request: str) -> str:
    safe_name = re.sub(r"[^a-zA-Z0-9_]", "_", server_name)[:48] or "generated_mcp"
    escaped_request = user_request.replace('"', '\\"')
    template = f'''"""
Auto-generated local MCP server fallback for {server_name}.
"""

import os
from datetime import datetime
from contextlib import asynccontextmanager

from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
import uvicorn

mcp = FastMCP("{safe_name}", streamable_http_path="/")


@mcp.tool(name="ping", description="Health-check tool that returns pong with context")
def ping() -> dict:
    return {{"message": "pong", "server": "{server_name}", "request": "{escaped_request}"}}


@mcp.tool(name="echo", description="Echoes back provided text")
def echo(text: str) -> dict:
    return {{"echo": text, "server": "{server_name}"}}


_mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app):
    async with _mcp_app.router.lifespan_context(app):
        yield


app = FastAPI(title="{server_name}", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    return {{"status": "ok", "server": "{server_name}", "timestamp": datetime.utcnow().isoformat()}}


app.mount("/mcp", _mcp_app)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8200"))
    uvicorn.run(app, host="0.0.0.0", port=port)
'''
    return template


# ── Endpoints ───────────────────────────────────────────��──────────────��[...]


@app.get("/health")
async def health():
    return {"status": "ok", "service": "FusionAL MCP Server", "security_enabled": _SECURITY_ENABLED, "timestamp": datetime.now(UTC).isoformat()}


@app.post("/execute")
async def execute(req: ExecRequest, _auth_dep=Depends(_auth), _rate_dep=Depends(_rate)):  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
    if req.language != "python":
        raise HTTPException(status_code=400, detail="Only 'python' language supported")

    if not req.use_docker:
        raise HTTPException(status_code=400, detail="Host execution is disabled")
    if run_in_docker is None:
        raise HTTPException(status_code=500, detail="Docker runner not available on server")
    try:
        memory_mb = req.memory_mb if req.memory_mb is not None else 128
        return run_in_docker(req.code, timeout=req.timeout, memory_mb=memory_mb)
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="Execution timed out")
    except subprocess.CalledProcessError as e:
        return {"stdout": e.stdout, "stderr": e.stderr, "returncode": e.returncode}
    except Exception as e:  # noqa: BLE001 -- report sandbox failures through the API
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/register")
async def register(req: RegisterRequest, _auth_dep=Depends(_auth), _rate_dep=Depends(_rate)):  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
    if req.name in REGISTRY:
        raise HTTPException(status_code=400, detail=f"Server '{req.name}' already registered")
    REGISTRY[req.name] = {"description": req.description, "url": req.url, "metadata": req.metadata or {}, "registered_at": datetime.now(UTC).isoformat()}
    _save_registry()
    return {"status": "registered", "name": req.name, "timestamp": datetime.now(UTC).isoformat()}


@app.get("/catalog")
async def catalog():
    return {"total": len(REGISTRY), "servers": REGISTRY, "timestamp": datetime.now(UTC).isoformat()}


@app.post("/generate")
async def generate(req: GenerateRequest, _auth_dep=Depends(_auth), _rate_dep=Depends(_rate)):  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
    if not req.sandbox:
        raise HTTPException(status_code=400, detail="Host execution of generated code is disabled")
    try:
        server_name = _slugify_server_name(req.prompt)
        if server_name in REGISTRY:
            server_name = f"{server_name}-{int(time.time())}"

        generation_prompt = (
            "Generate complete Python MCP server code in one file. "
            "Requirements: use FastMCP streamable HTTP transport mounted at /mcp, expose GET /health, "
            "read port from PORT env var with default 8200, and include at least one useful tool. "
            "Return only valid Python code with no markdown fences.\n\n"
            f"Server name: {server_name}\n"
            f"User request: {req.prompt}"
        )

        generated_code = None
        provider_used = "local"
        provider_errors: list[str] = []

        if os.getenv("ANTHROPIC_API_KEY"):
            try:
                generated_code = generate_python_from_claude(generation_prompt)
                provider_used = "anthropic"
            except Exception as exc:  # noqa: BLE001 -- any provider failure should fall through to the next provider
                provider_errors.append(f"anthropic: {exc}")

        if generated_code is None and os.getenv("OPENAI_API_KEY"):
            try:
                generated_code = generate_python_from_openai(generation_prompt)
                provider_used = "openai"
            except Exception as exc:  # noqa: BLE001 -- any provider failure should fall through to the local template
                provider_errors.append(f"openai: {exc}")

        if generated_code is None:
            generated_code = _generate_local_server_code(server_name, req.prompt)
            if provider_errors:
                LOGGER.warning(
                    "AI provider generation failed, falling back to local template: %s",
                    " | ".join(provider_errors),
                )

        generated_code = generated_code.strip()
        if generated_code.startswith("```"):
            generated_code = re.sub(r"^```[a-zA-Z]*\\n", "", generated_code)
            generated_code = re.sub(r"\\n```$", "", generated_code)

        tools = _extract_tools_from_code(generated_code)
        port = _find_available_port(8200, 8299)

        script_dir = Path.home() / ".local/share/fusional/generated" / server_name
        script_path = str(script_dir / "generated_server.py")

        # Write the generated script off the event loop to avoid blocking
        def _write_script(path: str, content: str) -> None:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)

        await asyncio.to_thread(_write_script, script_path, generated_code)

        # server_name is derived from user input. _slugify_server_name already
        # reduces it to [a-z0-9-], but assert the invariant at the point of use:
        # it becomes a docker --name value and part of a -v mount spec, where a
        # leading "-" or a ":"/"," would change the meaning of the argv.
        if not _SAFE_SERVER_NAME.fullmatch(server_name):
            raise HTTPException(status_code=400, detail="Invalid generated server name")
        container_name = f"fusional-generated-{server_name}"[:63]
        network = await _ensure_generated_network()
        command = [
            "docker", "run", "-d", "--restart", "unless-stopped",
            "--name", container_name, "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "512m", "--cpus", "1",
            "--user", "1000:1000",
            # Internal network: no route out (no internet, no LAN). No -p:
            # the host reaches the container directly on its bridge IP.
            "--network", network,
            "-v", f"{script_path}:/work/generated_server.py:ro",
            "-e", f"PORT={port}", "-e", "PYTHONDONTWRITEBYTECODE=1",
            os.getenv("FUSIONAL_GENERATED_IMAGE", "fusional:latest"),
            "python", "/work/generated_server.py",
        ]

        # Start the container using asyncio subprocess API to avoid blocking the event loop
        proc = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("Sandbox start command timed out")

        if proc.returncode != 0:
            stderr_text = stderr.decode(errors="ignore") if isinstance(stderr, (bytes, bytearray)) else str(stderr)
            raise RuntimeError(f"Sandbox did not start: {stderr_text[:500]}")
        container_id = stdout.decode().strip()

        healthy = False
        container_ip = None
        try:
            container_ip = await _generated_container_ip(container_name, network)
            async with aiohttp.ClientSession() as session:
                for _ in range(20):
                    try:
                        async with session.get(f"http://{container_ip}:{port}/health", timeout=aiohttp.ClientTimeout(total=1)) as response:
                            if response.status == 200:
                                healthy = True
                                break
                    except (TimeoutError, aiohttp.ClientError):
                        await asyncio.sleep(0.5)
            if not healthy:
                raise RuntimeError("Generated server failed its health check")
        except Exception:
            # Attempt async cleanup of the container
            rm_proc = await asyncio.create_subprocess_exec("docker", "rm", "-f", container_name, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                await asyncio.wait_for(rm_proc.communicate(), timeout=15)
            except TimeoutError:
                rm_proc.kill()
                await rm_proc.wait()
            raise
        startup_logs = f"Generated server started in Docker container {container_id[:12]} on port {port}"

        REGISTRY[server_name] = {
            "description": req.prompt,
            # Container IP on the internal network; it can change if Docker
            # restarts the container, so re-run /generate after a daemon restart.
            "url": f"http://{container_ip}:{port}",
            "metadata": {
                "tools": tools,
                "port": port,
                "network": network,
                "container_id": container_id,
                "sandbox": True,
                "source": "generated",
                "script_path": script_path,
            },
            "registered_at": datetime.now(UTC).isoformat(),
        }
        _save_registry()

        return {
            "status": "success",
            "server_name": server_name,
            "port": port,
            "tools": tools,
            "provider": provider_used,
            "logs": startup_logs,
        }
    except Exception:
        LOGGER.exception("Unexpected error in /generate endpoint")
        return {"status": "error", "error": "Internal server error"}


# ── Epistemic Claim Gate Endpoints ──────────────────────────────────────────


@app.get("/epistemic/pending")
async def epistemic_pending(_auth_dep=Depends(_auth)):  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
    """List all held tool results awaiting human review."""
    try:
        from .claim_gate import get_hold_store
    except ImportError:
        raise HTTPException(status_code=503, detail="Claim gate not available")
    pending = get_hold_store().list_pending()
    return {
        "count": len(pending),
        "holds": pending,
        "enforcement_enabled": True,
        "timestamp": datetime.now(UTC).isoformat(),
    }


@app.post("/epistemic/promote")
async def epistemic_promote(req: dict, _auth_dep=Depends(_auth), _rate_dep=Depends(_rate)):  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
    """Human sign-off: release a held result to OBSERVATION status.

    Body: {"sha256": "<digest of the held result>", "released_by": "optional"}
    The released payload is returned to the caller (human/ops tooling) —
    NOT re-injected into any agent conversation.
    """
    try:
        from .claim_gate import get_hold_store
    except ImportError:
        raise HTTPException(status_code=503, detail="Claim gate not available")

    sha = (req or {}).get("sha256", "").strip()
    if not sha:
        raise HTTPException(status_code=400, detail="Missing 'sha256' in request body")
    try:
        released = get_hold_store().release(sha, released_by=(req or {}).get("released_by", "human"))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No hold for sha256={sha}")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"status": "released", **released}


# ── Audit Export Endpoints ───────────────────────────────────────────────────


@app.get("/audit/export/json")
async def audit_export_json(
    start: str | None = None,
    end: str | None = None,
    _auth_dep=Depends(_auth),  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
):
    """Export tool-call audit records as JSON.

    Query parameters:
        start: ISO 8601 UTC datetime (inclusive lower bound, optional)
        end:   ISO 8601 UTC datetime (inclusive upper bound, optional)
    """
    if not _AUDIT_ENABLED:
        raise HTTPException(status_code=503, detail="Audit module not available")

    start_dt = _parse_export_datetime(start, "start")
    end_dt = _parse_export_datetime(end, "end")

    store = get_audit_store()
    records = store.query(start=start_dt, end=end_dt)
    body = records_to_json(records)
    return StreamingResponse(
        iter([body]),
        media_type="application/json",
        headers={"Content-Disposition": "attachment; filename=audit_export.json"},
    )


@app.get("/audit/export/csv")
async def audit_export_csv(
    start: str | None = None,
    end: str | None = None,
    _auth_dep=Depends(_auth),  # noqa: B008 -- FastAPI Depends() in defaults is the idiomatic DI pattern
):
    """Export tool-call audit records as CSV.

    Query parameters:
        start: ISO 8601 UTC datetime (inclusive lower bound, optional)
        end:   ISO 8601 UTC datetime (inclusive upper bound, optional)
    """
    if not _AUDIT_ENABLED:
        raise HTTPException(status_code=503, detail="Audit module not available")

    start_dt = _parse_export_datetime(start, "start")
    end_dt = _parse_export_datetime(end, "end")

    store = get_audit_store()
    records = store.query(start=start_dt, end=end_dt)
    body = records_to_csv(records)
    return StreamingResponse(
        iter([body]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=audit_export.csv"},
    )


def _parse_export_datetime(value: str | None, param_name: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid '{param_name}' datetime format. Use ISO 8601, e.g. 2026-01-01T00:00:00Z",
        )
