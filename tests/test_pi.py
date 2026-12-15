"""The memory library running on its own (the Pi): cloud models only, memory tools only, file-based token."""

import stat

import httpx
from mcp import Client

from mcp_proxy import server as server_mod
from mcp_proxy.config import DEFAULTS, _deep_merge
from mcp_proxy.memory import Memory
from mcp_proxy.memory.librarian import build_librarian_backend
from mcp_proxy.screen import build_memory_screener
from mcp_proxy.server import MemoryServer, build_http_app, ensure_token, file_token


def cfg_for(tmp_path, **memory):
    return _deep_merge(DEFAULTS, {
        "memory": {"path": str(tmp_path / "lib"), **memory},
        "auth": {"token_env": "TEST_NO_SUCH_TOKEN", "keychain_service": None,
                 "token_file": str(tmp_path / "token")},
    })


def test_every_librarian_part_defaults_to_hackclub(tmp_path, monkeypatch):
    monkeypatch.setenv("HCAI_KEY", "test-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cfg = cfg_for(tmp_path)
    librarian = build_librarian_backend(cfg)
    assert librarian.name == "hackclub-librarian" and not librarian.private
    assert librarian.base_url.startswith("https://ai.hackclub.com") and librarian.api_key == "test-key"
    screen = build_memory_screener(cfg)
    assert screen is not None and screen.backend.base_url.startswith("https://ai.hackclub.com")
    assert screen.model == "openai/gpt-oss-safeguard-20b"


def test_no_key_means_no_ollama_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("HCAI_KEY", raising=False)
    monkeypatch.setattr("mcp_proxy.llm.resolve_secret", lambda *a: None)
    cfg = cfg_for(tmp_path)
    librarian = build_librarian_backend(cfg)
    assert librarian.name == "hackclub-librarian" and "11434" not in librarian.base_url
    assert build_memory_screener(cfg) is None  # posts and lookups are refused, not run unscreened


def test_openrouter_key_alone_runs_the_library(tmp_path, monkeypatch):
    monkeypatch.delenv("HCAI_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    cfg = _deep_merge(cfg_for(tmp_path), {"backends": {"hackclub": {"keychain_service": None},
                                                       "openrouter": {"keychain_service": None}}})
    librarian = build_librarian_backend(cfg)
    assert librarian.name == "openrouter-librarian" and librarian.api_key == "or-key"
    assert librarian.base_url == "https://openrouter.ai/api/v1"
    screen = build_memory_screener(cfg)
    assert screen is not None and screen.backend.base_url == "https://openrouter.ai/api/v1"
    assert screen.backend.api_key == "or-key" and screen.model == "openai/gpt-oss-safeguard-20b"


def test_ollama_is_opt_in(tmp_path):
    backend = build_librarian_backend(cfg_for(tmp_path, librarian={"backend": "ollama"}))
    assert backend.private and "localhost" in backend.base_url


async def test_memory_only_server(tmp_path, monkeypatch):
    def no_discovery(*a, **k):
        raise AssertionError("the memory-only server must not look for MCP servers")

    monkeypatch.setattr(server_mod, "discover", no_discovery)
    monkeypatch.setattr(server_mod, "build_backends", no_discovery)
    cfg = cfg_for(tmp_path)

    class Allow:
        model = "fake"

        async def check(self, *a, **k):
            from mcp_proxy.screen import ScreenResult
            return ScreenResult(True, "ok")

    class NoModel:
        name, model, private = "fake", "fake", False

        async def chat_with_retry(self, *a, **k):
            from mcp_proxy.llm import BackendError
            raise BackendError("offline")

    srv = MemoryServer(cfg, memory=Memory(cfg, backend=NoModel(), screener=Allow()))
    async with Client(srv.mcp) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"memory_post", "memory_recall", "memory_read"}
        out = await client.call_tool("memory_post", {"content": "I'm 5'8\"", "source": "cloud"})
        assert "Saved as post" in out.content[0].text

    app = build_http_app(srv.mcp, cfg, "s3cret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as c:
        assert (await c.post("/mcp")).status_code == 401
        assert (await c.get("/healthz")).status_code == 200


def test_file_token_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod.sys, "platform", "linux")
    cfg = cfg_for(tmp_path)
    token = ensure_token(cfg)
    path = tmp_path / "token"
    assert len(token) > 30 and path.read_text().strip() == token
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert ensure_token(cfg) == token == file_token(path)
