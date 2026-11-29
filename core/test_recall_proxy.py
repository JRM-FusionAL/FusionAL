import asyncio
import contextlib
import logging
from types import SimpleNamespace

import pytest

from core import mcp_transport as mt

KEY = "recall-secret-key-123"
RECALL_URL = "http://127.0.0.1:8107/mcp"


def _tool(name):
    return SimpleNamespace(name=name, description=name, inputSchema={"type": "object", "properties": {}})


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(mt, "_recall_key_warned", False)
    monkeypatch.setenv("SHOWCASE_MCP_API_KEY", "showcase-key")
    for n in [n for n in mt.mcp._tool_manager._tools if n.startswith(("recall_", "bi_"))]:
        del mt.mcp._tool_manager._tools[n]
    yield
    for n in [n for n in mt.mcp._tool_manager._tools if n.startswith(("recall_", "bi_"))]:
        del mt.mcp._tool_manager._tools[n]


def test_recall_gets_bearer_only_on_exact_origin(monkeypatch):
    monkeypatch.setenv("RECALL_API_KEY", KEY)
    c = mt._downstream_client("fusional-recall", 5.0, RECALL_URL)
    assert c.headers["authorization"] == f"Bearer {KEY}"
    assert c.follow_redirects is False
    # changed origin / unknown url / port: no credential
    for url in ("http://evil.example:8107/mcp", "http://127.0.0.1:9999/mcp", "https://127.0.0.1:8107/mcp", None):
        assert "authorization" not in mt._downstream_client("fusional-recall", 5.0, url).headers


def test_other_servers_do_not_get_recall_key(monkeypatch):
    monkeypatch.setenv("RECALL_API_KEY", KEY)
    bi = mt._downstream_client("business-intelligence-mcp", 5.0, "http://127.0.0.1:8101/mcp")
    assert "authorization" not in bi.headers
    assert bi.headers["x-api-key"] == "showcase-key"
    kb = mt._downstream_client("kb-server", 5.0, "http://127.0.0.1:8108/mcp")
    assert "authorization" not in kb.headers and "x-api-key" not in kb.headers


def test_missing_key_sends_nothing_and_warns_once(monkeypatch, caplog):
    monkeypatch.delenv("RECALL_API_KEY", raising=False)
    with caplog.at_level(logging.WARNING, logger="fusional.proxy"):
        for _ in range(3):
            assert "authorization" not in mt._downstream_client("fusional-recall", 5.0, RECALL_URL).headers
    warnings = [r for r in caplog.records if "RECALL_API_KEY" in r.getMessage()]
    assert len(warnings) == 1


def test_key_never_logged(monkeypatch, caplog):
    monkeypatch.setenv("RECALL_API_KEY", KEY)
    with caplog.at_level(logging.DEBUG):
        mt._downstream_client("fusional-recall", 5.0, RECALL_URL)
        mt._downstream_client("fusional-recall", 5.0, "http://evil.example:8107/mcp")
        monkeypatch.delenv("RECALL_API_KEY")
        mt._downstream_client("fusional-recall", 5.0, RECALL_URL)
    assert KEY not in caplog.text


def _patch_upstream(monkeypatch, tools_by_url, seen_clients):
    @contextlib.asynccontextmanager
    async def fake_http(url, http_client=None):
        seen_clients.append((url, dict(http_client.headers)))
        yield (url, None, None)

    class FakeSession:
        def __init__(self, read, write):
            self.url = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def initialize(self):
            pass

        async def list_tools(self):
            return SimpleNamespace(tools=[_tool(n) for n in tools_by_url[self.url]])

    monkeypatch.setattr(mt, "streamable_http_client", fake_http)
    monkeypatch.setattr(mt, "ClientSession", FakeSession)


def test_registered_recall_tools_exclude_remember_and_unknown(monkeypatch):
    monkeypatch.setenv("RECALL_API_KEY", KEY)
    seen = []
    _patch_upstream(
        monkeypatch,
        {RECALL_URL: ["recall", "get", "list_recent", "verify", "remember", "forget_all"],
         "http://127.0.0.1:8101/mcp": ["nl_query"]},
        seen,
    )
    registry = {
        "fusional-recall": {"native_url": "http://127.0.0.1:8107"},
        "business-intelligence-mcp": {"native_url": "http://127.0.0.1:8101"},
    }
    asyncio.run(mt.register_downstream_tools(registry))
    names = set(mt.mcp._tool_manager._tools)
    assert {"recall_recall", "recall_get", "recall_list_recent", "recall_verify", "bi_nl_query"} <= names
    assert "recall_remember" not in names
    assert "recall_forget_all" not in names
    by_url = dict(seen)
    assert by_url[RECALL_URL]["authorization"] == f"Bearer {KEY}"
    assert "authorization" not in by_url["http://127.0.0.1:8101/mcp"]


def test_proxy_fn_refuses_non_allowlisted_recall_tool():
    fn = mt._make_proxy_fn(RECALL_URL, "remember", "recall_remember", "fusional-recall")
    with pytest.raises(PermissionError):
        asyncio.run(fn(text="x"))


def test_github_stage_binds_reader_to_receiver_and_preserves_other_clients(monkeypatch):
    origin = "http://127.0.0.1:8105"
    url = origin + "/mcp/"
    monkeypatch.setenv("FUSIONAL_GITHUB_ORIGIN", origin)
    monkeypatch.setenv("FUSIONAL_GITHUB_READ_KEY", "github-reader-fixture")
    client = mt._downstream_client("github-mcp-safe", 5.0, url)
    try:
        assert client.headers["x-api-key"] == "github-reader-fixture"
        assert not client.follow_redirects
        assert not client.trust_env
    finally:
        asyncio.run(client.aclose())
    with pytest.raises(RuntimeError, match="not approved"):
        mt._downstream_client("github-mcp-safe", 5.0, "http://127.0.0.1:8101/mcp/")
    monkeypatch.delenv("FUSIONAL_GITHUB_READ_KEY")
    with pytest.raises(RuntimeError, match="FUSIONAL_GITHUB_READ_KEY"):
        mt._downstream_client("github-mcp-safe", 5.0, url)


def test_github_stage_only_registers_reviewed_reads(monkeypatch):
    origin = "http://127.0.0.1:8105"
    monkeypatch.setenv("FUSIONAL_GITHUB_ORIGIN", origin)
    monkeypatch.setenv("FUSIONAL_GITHUB_READ_KEY", "github-reader-fixture")
    seen = []
    reads = ["list_issues", "bulk_analyze_issues", "get_rate_limit_status"]
    _patch_upstream(monkeypatch, {origin + "/mcp/": reads + ["create_issue", "future_tool"]}, seen)
    asyncio.run(mt.register_downstream_tools({"github-mcp-safe": {"native_url": origin}}))
    assert {n for n in mt.mcp._tool_manager._tools if n.startswith("github_")} == {"github_" + n for n in reads}
    assert dict(seen)[origin + "/mcp/"]["x-api-key"] == "github-reader-fixture"
    fn = mt._make_proxy_fn(origin + "/mcp/", "create_issue", "github_create_issue", "github-mcp-safe")
    with pytest.raises(PermissionError):
        asyncio.run(fn())


def test_intelligence_reader_cannot_use_other_receivers_or_shared_key(monkeypatch):
    origin = "http://127.0.0.1:8104"
    monkeypatch.setenv("FUSIONAL_INTELLIGENCE_ORIGIN", origin)
    monkeypatch.setenv("FUSIONAL_INTELLIGENCE_READ_KEY", "intel-reader-fixture")
    client = mt._downstream_client("intelligence-mcp", 5, origin + "/mcp/")
    try:
        assert client.headers["x-api-key"] == "intel-reader-fixture"
        assert not client.follow_redirects and not client.trust_env
    finally:
        asyncio.run(client.aclose())
    with pytest.raises(RuntimeError, match="not approved"):
        mt._downstream_client("intelligence-mcp", 5, "http://127.0.0.1:8105/mcp/")
    monkeypatch.delenv("FUSIONAL_INTELLIGENCE_READ_KEY")
    with pytest.raises(RuntimeError, match="FUSIONAL_INTELLIGENCE_READ_KEY"):
        mt._downstream_client("intelligence-mcp", 5, origin + "/mcp/")
    assert not mt._tool_allowed("intelligence-mcp", "future_tool")
