"""Cookie policy and the request deadline.

The library tries its cookie cache before the cookies the caller supplies, so the
guard has to accept a cache hit that belongs to the chosen browser while still
rejecting a jar that came from somewhere else. A fake client reproduces the
library's cache-first ordering without touching the network or a real browser.

The second half covers the other half of the invariant: only the browser named on
the command line is read, the library's all-browser scan is replaced, and the
store is read once per process.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gemini_web_cli import client as client_module
from gemini_web_cli.config import Settings
from gemini_web_cli.errors import ToolError

PSID_A = "psid-account-a"
PSID_B = "psid-account-b"


def _cookie(name: str, value: str) -> SimpleNamespace:
    return SimpleNamespace(name=name, value=value)


class FakeJar:
    """Domain-scoped cookie jar: `set` before init, `jar` after."""

    def __init__(self) -> None:
        self.jar: list[SimpleNamespace] = []
        self.set_calls: list[tuple[str, str, str]] = []

    def set(self, name, value, domain=None, path="/", secure=True):
        del path, secure
        self.set_calls.append((name, value, domain))
        self.jar = [c for c in self.jar if c.name != name]
        self.jar.append(_cookie(name, value))


class FakeClient:
    """Mimics the library's cache-first init, keyed on __Secure-1PSID like the real one."""

    def __init__(
        self,
        secure_1psid,
        secure_1psidts,
        *,
        source_override=None,
        psid_override=None,
        status="AVAILABLE",
    ):
        self._supplied = secure_1psid
        self._supplied_ts = secure_1psidts
        self._source_override = source_override
        self._psid_override = psid_override
        self._cookie_source = ""
        self.cookies = FakeJar()
        self.closed = False
        self.account_status = SimpleNamespace(name=status)

    async def init(self, timeout=None, auto_refresh=True):
        del timeout, auto_refresh
        cache = Path(client_module.os.environ["GEMINI_COOKIE_PATH"]) / f".cached_cookies_{self._supplied}.json"
        source = "Cache" if cache.is_file() else "Base Cookies"
        psid = self._supplied
        ts = self._supplied_ts
        if source == "Cache":
            cached = {c["name"]: c["value"] for c in json.loads(cache.read_text())}
            psid, ts = cached.get("__Secure-1PSID", psid), cached.get("__Secure-1PSIDTS", ts)
        if self._source_override:
            source = self._source_override
        if self._psid_override:
            psid = self._psid_override
        self._cookie_source = source
        self.cookies.jar = [_cookie("__Secure-1PSID", psid), _cookie("__Secure-1PSIDTS", ts)]

    async def close(self):
        self.closed = True
        cache = Path(client_module.os.environ["GEMINI_COOKIE_PATH"]) / f".cached_cookies_{self._supplied}.json"
        cache.write_text(
            json.dumps(
                [
                    {"name": "__Secure-1PSID", "value": self._supplied},
                    {"name": "__Secure-1PSIDTS", "value": self._supplied_ts},
                ]
            )
        )


@pytest.fixture
def fake_library(monkeypatch):
    """Patch the browser read and the client factory, returning the factory's call list."""
    created = []

    def install(cookies, *, source_override=None, psid_override=None, status="AVAILABLE"):
        rows = [
            {"name": name, "value": value, "domain": ".google.com", "path": "/", "expires": None}
            for name, value in cookies.items()
        ]
        monkeypatch.setattr(client_module, "_read_browser_cookies", lambda _browser: dict(cookies))
        monkeypatch.setattr(client_module, "_browser_rows", lambda _browser: list(rows))

        def factory(secure_1psid, secure_1psidts):
            instance = FakeClient(
                secure_1psid,
                secure_1psidts,
                source_override=source_override,
                psid_override=psid_override,
                status=status,
            )
            created.append(instance)
            return instance

        monkeypatch.setattr("gemini_webapi.GeminiClient", factory)

    install.created = created
    return install


def _run(settings):
    async def go():
        async with client_module.open_client(settings) as gemini:
            return gemini._cookie_source

    return asyncio.run(go())


def test_two_runs_against_one_state_dir_both_succeed(tmp_path, fake_library):
    fake_library({"__Secure-1PSID": PSID_A, "__Secure-1PSIDTS": "ts-a"})
    settings = Settings(browser="edge", home=tmp_path)

    assert _run(settings) == "Base Cookies"
    assert _run(settings) == "Cache"
    assert len(fake_library.created) == 2


def test_cache_from_another_browser_is_not_reused(tmp_path, fake_library):
    (tmp_path / "cookies").mkdir()
    (tmp_path / "cookies" / f".cached_cookies_{PSID_A}.json").write_text(
        json.dumps([{"name": "__Secure-1PSID", "value": PSID_A}])
    )
    fake_library({"__Secure-1PSID": PSID_B, "__Secure-1PSIDTS": "ts-b"})

    assert _run(Settings(browser="firefox", home=tmp_path)) == "Base Cookies"


def test_cache_for_a_different_session_is_rejected(tmp_path, fake_library):
    fake_library(
        {"__Secure-1PSID": PSID_A, "__Secure-1PSIDTS": "ts-a"},
        source_override="Cache",
        psid_override=PSID_B,
    )

    with pytest.raises(ToolError) as exc:
        _run(Settings(browser="edge", home=tmp_path))
    assert exc.value.code == "auth_failed"


def test_browser_scan_fallback_is_rejected(tmp_path, fake_library):
    fake_library({"__Secure-1PSID": PSID_A, "__Secure-1PSIDTS": "ts-a"}, source_override="Browser (firefox)")

    with pytest.raises(ToolError) as exc:
        _run(Settings(browser="edge", home=tmp_path))
    assert exc.value.code == "auth_failed"


class BrowserCookie:
    def __init__(self, name: str, value: str, expired: bool = False, domain: str = ".google.com") -> None:
        self.name = name
        self.value = value
        self.domain = domain
        self.path = "/"
        self.expires = 0
        self._expired = expired

    def is_expired(self) -> bool:
        return self._expired


@pytest.fixture
def fake_browser(monkeypatch):
    """A stand-in browser_cookie3 module that records which readers ran."""
    calls: list[str] = []

    def edge(**_kw):
        calls.append("edge")
        return [
            BrowserCookie("__Secure-1PSID", "psid"),
            BrowserCookie("__Secure-1PSIDTS", "psidts"),
            BrowserCookie("stale", "expired-value", expired=True),
        ]

    def firefox(**_kw):
        calls.append("firefox")
        return []

    module = SimpleNamespace(edge=edge, firefox=firefox)
    monkeypatch.setitem(sys.modules, "browser_cookie3", module)
    monkeypatch.setattr(client_module, "_cookie_rows", {})
    monkeypatch.setattr(client_module, "_patched_browser", None)
    # The policy patch writes to the real library module. Recording the current
    # loader lets monkeypatch put it back when the test ends.
    import gemini_webapi  # noqa: F401 - ensures the submodule is importable

    library = sys.modules["gemini_webapi.utils.get_access_token"]
    monkeypatch.setattr(library, "load_browser_cookies", library.load_browser_cookies)
    return calls


def test_cookie_store_is_read_once(fake_browser):
    calls = fake_browser
    first = client_module._read_browser_cookies("edge")
    second = client_module._read_browser_cookies("edge")
    assert first == second
    assert calls == ["edge"]
    assert "stale" not in first


def test_loader_serves_only_the_chosen_browser(fake_browser):
    calls = fake_browser
    rows = client_module._single_browser_loader("edge")()
    assert set(rows) == {"edge"}
    assert [row["name"] for row in rows["edge"]] == ["__Secure-1PSID", "__Secure-1PSIDTS"]
    assert "firefox" not in calls


@pytest.mark.usefixtures("fake_browser")
def test_patch_lands_on_the_library_module():
    import gemini_webapi  # noqa: F401 - ensures the submodule exists

    client_module._install_browser_policy("edge")
    module = sys.modules["gemini_webapi.utils.get_access_token"]
    assert module.load_browser_cookies(domain_name=".google.com").keys() == {"edge"}

    # A later command in the same process with another browser must repatch,
    # not keep serving the first one.
    client_module._install_browser_policy("firefox")
    assert module.load_browser_cookies() == {}


@pytest.mark.usefixtures("fake_browser")
def test_open_client_refuses_a_session_without_1psid(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys.modules["browser_cookie3"],
        "edge",
        lambda **_kw: [BrowserCookie("NID", "no-session-cookie")],
    )

    async def enter():
        async with client_module.open_client(Settings(home=tmp_path)):
            raise AssertionError("open_client yielded without a session cookie")

    with pytest.raises(ToolError) as excinfo:
        asyncio.run(enter())
    assert excinfo.value.code == "auth_failed"
    assert excinfo.value.exit_code == 3


def test_recent_chats_rejects_a_missing_list():
    fake = SimpleNamespace(list_chats=lambda: None, account_status=SimpleNamespace(name="UNAVAILABLE"))
    with pytest.raises(ToolError) as excinfo:
        client_module.recent_chats(fake)
    assert excinfo.value.code == "auth_failed"
    assert "UNAVAILABLE" in excinfo.value.message


def test_run_enforces_the_command_deadline():
    async def slow():
        await asyncio.sleep(5)

    with pytest.raises(ToolError) as excinfo:
        client_module.run(slow(), Settings(timeout=0.05))
    assert excinfo.value.code == "timeout"


@pytest.mark.usefixtures("fake_browser")
def test_country_aliases_and_foreign_hosts_are_dropped(monkeypatch):
    monkeypatch.setattr(
        sys.modules["browser_cookie3"],
        "edge",
        lambda **_kw: [
            BrowserCookie("__Secure-1PSID", "psid-com", domain=".google.com"),
            BrowserCookie("__Secure-1PSID", "psid-vn", domain=".google.com.vn"),
            BrowserCookie("OSID", "osid-gemini", domain="gemini.google.com"),
            BrowserCookie("OSID", "osid-mail", domain="mail.google.com"),
            BrowserCookie("NID", "nid", domain="accounts.google.com"),
        ],
    )

    rows = client_module._browser_rows("edge")
    kept = {(row["name"], row["domain"]) for row in rows}
    assert kept == {("__Secure-1PSID", ".google.com"), ("OSID", "gemini.google.com")}
    assert client_module._read_browser_cookies("edge")["__Secure-1PSID"] == "psid-com"


def test_domain_scoped_duplicates_keep_the_newest_expiry(fake_browser, monkeypatch):
    del fake_browser
    older = BrowserCookie("OSID", "osid-old", domain="gemini.google.com")
    older.expires = 100
    newer = BrowserCookie("OSID", "osid-new", domain="gemini.google.com")
    newer.expires = 200
    other_scope = BrowserCookie("OSID", "osid-myaccount", domain="myaccount.google.com")
    monkeypatch.setattr(sys.modules["browser_cookie3"], "edge", lambda **_kw: [older, newer, other_scope])
    client_module._cookie_rows.clear()

    rows = client_module._browser_rows("edge")
    assert [(row["value"], row["domain"]) for row in rows] == [("osid-new", "gemini.google.com")]


def test_open_client_carries_the_per_service_osid(tmp_path, fake_library):
    fake_library({"__Secure-1PSID": PSID_A, "__Secure-1PSIDTS": "ts-a", "OSID": "osid-gemini"})

    _run(Settings(browser="edge", home=tmp_path))

    set_calls = fake_library.created[0].cookies.set_calls
    assert ("OSID", "osid-gemini", ".google.com") in set_calls
    assert ("__Secure-1PSID", PSID_A, ".google.com") in set_calls


def test_unauthenticated_session_is_refused(tmp_path, fake_library):
    fake_library({"__Secure-1PSID": PSID_A, "__Secure-1PSIDTS": "ts-a"}, status="UNAUTHENTICATED")

    with pytest.raises(ToolError) as excinfo:
        _run(Settings(browser="edge", home=tmp_path))
    assert excinfo.value.code == "auth_failed"
    assert excinfo.value.exit_code == 3
    assert "gemini.google.com" in (excinfo.value.hint or "")
    assert fake_library.created[0].closed
