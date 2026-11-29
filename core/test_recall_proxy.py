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
    monkeypatch.setenv("FUSIONAL_BI_ORIGIN", "http://127.0.0.1:8101")
    monkeypatch.setenv("FUSIONAL_BI_READ_KEY", "showcase-key")
    for n in [n for n in mt.mcp._tool_manager._tools if n.startswith(("recall_", "bi_", "api_", "github_"))]:
        del mt.mcp._tool_manager._tools[n]
    yield
    for n in [n for n in mt.mcp._tool_manager._tools if n.startswith(("recall_", "bi_", "api_", "github_"))]:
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
    assert bi.follow_redirects is False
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
         "http://127.0.0.1:8101/mcp/": ["nl_query"]},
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
    assert "authorization" not in by_url["http://127.0.0.1:8101/mcp/"]


def test_registration_hides_write_tools_without_write_credentials(monkeypatch):
    monkeypatch.setenv("FUSIONAL_API_ORIGIN", "http://127.0.0.1:8102")
    monkeypatch.setenv("FUSIONAL_API_READ_KEY", "api-read-synthetic")
    monkeypatch.delenv("FUSIONAL_API_WRITE_KEY", raising=False)
    monkeypatch.setenv("FUSIONAL_GITHUB_ORIGIN", "http://127.0.0.1:8105")
    monkeypatch.setenv("FUSIONAL_GITHUB_READ_KEY", "github-read-synthetic")
    monkeypatch.delenv("FUSIONAL_GITHUB_WRITE_KEY", raising=False)
    seen = []
    _patch_upstream(
        monkeypatch,
        {
            "http://127.0.0.1:8102/mcp/": ["slack_send", "github_create_issue", "stripe_customer_lookup"],
            "http://127.0.0.1:8105/mcp/": ["list_issues", "bulk_analyze_issues", "get_rate_limit_status", "create_issue"],
        },
        seen,
    )
    registry = {
        "api-integration-hub": {"native_url": "http://127.0.0.1:8102"},
        "github-mcp-safe": {"native_url": "http://127.0.0.1:8105"},
    }
    asyncio.run(mt.register_downstream_tools(registry))
    names = set(mt.mcp._tool_manager._tools)
    assert {"api_stripe_customer_lookup", "github_list_issues", "github_bulk_analyze_issues", "github_get_rate_limit_status"} <= names
    assert not {"api_slack_send", "api_github_create_issue", "github_create_issue"} & names


def test_proxy_fn_refuses_non_allowlisted_recall_tool():
    fn = mt._make_proxy_fn(RECALL_URL, "remember", "recall_remember", "fusional-recall")
    with pytest.raises(PermissionError):
        asyncio.run(fn(text="x"))


def test_showcase_origin_must_match_explicit_approval(monkeypatch):
    monkeypatch.setenv("FUSIONAL_BI_ORIGIN", "http://127.0.0.1:8101")
    monkeypatch.setenv("FUSIONAL_BI_READ_KEY", KEY)
    with pytest.raises(RuntimeError, match="origin is not approved"):
        mt._downstream_client("business-intelligence-mcp", 5.0, "http://evil.example:8101/mcp")
    with pytest.raises(RuntimeError, match="origin is not approved"):
        mt._downstream_client("business-intelligence-mcp", 5.0, "http://127.0.0.1:8101.evil/mcp")
    monkeypatch.setenv("FUSIONAL_BI_ORIGIN", "http://bad host:8101")
    with pytest.raises(RuntimeError, match="origin is not approved"):
        mt._downstream_client("business-intelligence-mcp", 5.0, "http://bad host:8101/mcp")
    monkeypatch.setenv("FUSIONAL_BI_ORIGIN", "http://127.0.0.1:8101/unreviewed-path")
    with pytest.raises(RuntimeError, match="must be an origin"):
        mt._downstream_client("business-intelligence-mcp", 5.0, "http://127.0.0.1:8101/mcp")


def test_read_key_cannot_be_selected_for_write_and_unknown_tools_are_denied(monkeypatch):
    monkeypatch.setenv("FUSIONAL_API_ORIGIN", "http://127.0.0.1:8102")
    monkeypatch.setenv("FUSIONAL_API_READ_KEY", "read-only-synthetic")
    monkeypatch.delenv("FUSIONAL_API_WRITE_KEY", raising=False)
    with pytest.raises(RuntimeError, match="FUSIONAL_API_WRITE_KEY is required"):
        mt._downstream_client("api-integration-hub", 5.0, "http://127.0.0.1:8102/mcp", "write")
    assert mt._tool_access("api-integration-hub", "stripe_customer_lookup") == "read"
    assert mt._tool_access("api-integration-hub", "slack_send") == "write"
    with pytest.raises(PermissionError, match="no approved access role"):
        mt._tool_access("api-integration-hub", "future_mutating_tool")


def test_write_tool_uses_separate_write_key(monkeypatch):
    monkeypatch.setenv("FUSIONAL_API_ORIGIN", "http://127.0.0.1:8102")
    monkeypatch.setenv("FUSIONAL_API_WRITE_KEY", "write-only-synthetic")
    client = mt._downstream_client("api-integration-hub", 5.0, "http://127.0.0.1:8102/mcp", "write")
    try:
        assert client.headers["x-api-key"] == "write-only-synthetic"
        assert client.follow_redirects is False
    finally:
        asyncio.run(client.aclose())


def test_intelligence_research_tools_are_explicit_read_only(monkeypatch):
    monkeypatch.setenv("FUSIONAL_INTELLIGENCE_ORIGIN", "http://127.0.0.1:8104")
    monkeypatch.setenv("FUSIONAL_INTELLIGENCE_READ_KEY", "intelligence-read-synthetic")
    client = mt._downstream_client("intelligence-mcp", 5.0, "http://127.0.0.1:8104/mcp")
    try:
        assert client.headers["x-api-key"] == "intelligence-read-synthetic"
        assert client.follow_redirects is False
    finally:
        asyncio.run(client.aclose())
    for name in (
        "intelligence_get_hot_topics", "intelligence_find_business_leads",
        "intelligence_get_trending_repos", "intelligence_daily_pulse",
    ):
        assert mt._tool_access("intelligence-mcp", name) == "read"
    with pytest.raises(PermissionError):
        mt._tool_access("intelligence-mcp", "future_tool")
