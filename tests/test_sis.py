from __future__ import annotations

import base64
import json
import stat
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from fju_mcp_servers.common.output import REDACTED, guard, redact
from fju_mcp_servers.common.semester import current_term
from fju_mcp_servers.common.tokenstore import NAME_CLAIM, Session, TokenStore
from fju_mcp_servers.sis.client import (
    DEFAULT_API_BASE,
    DEFAULT_LEAVE_API_BASE,
    NotLoggedIn,
    SisClient,
    SisSettings,
)
from fju_mcp_servers.sis.server import build_server

API = DEFAULT_API_BASE
LEAVE = DEFAULT_LEAVE_API_BASE


def make_jwt(exp_in: float = 3600, name: str = "測試學生") -> str:
    def b64(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{b64({'alg': 'none'})}.{b64({'exp': int(time.time() + exp_in), NAME_CLAIM: name})}.sig"


def login_ok(token: str | None = None, refresh: str = "r1") -> httpx.Response:
    return httpx.Response(200, json={"result": {"auth_token": token or make_jwt(), "refresh_token": refresh}})


@pytest.fixture
def store(tmp_path):
    return TokenStore(tmp_path / "cfg" / "sis-session.json")


@pytest.fixture
def settings(store):
    return SisSettings(store=store)


# ---- output shaping -------------------------------------------------------


def test_redact_keys_and_national_id():
    data = {
        "stuNo": "410999999",
        "idNo": "A123456789",
        "birthday": "2004-01-01",
        "homeAddress": "somewhere",
        "mobilePhone": "0912000000",
        "tel": "02-0000",
        "title": "keep",
        "credit": 3,
        "note": "ID A123456789 here",
        "items": [{"auth_token": "x", "courseName": "資料庫"}],
    }
    out = redact(data)
    for key in ("idNo", "birthday", "homeAddress", "mobilePhone", "tel"):
        assert out[key] == REDACTED
    assert out["title"] == "keep" and out["credit"] == 3 and out["stuNo"] == "410999999"
    assert "A123456789" not in out["note"]
    assert out["items"][0]["auth_token"] == REDACTED
    assert out["items"][0]["courseName"] == "資料庫"


def test_guard_trims_long_lists():
    big = [{"n": i, "pad": "x" * 200} for i in range(1000)]
    out = guard(big, max_chars=5_000)
    assert out["truncated"] is True and out["total_items"] == 1000
    assert len(json.dumps(out)) <= 5_500


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (datetime(2026, 12, 14), (115, 1)),
        (datetime(2027, 1, 20), (115, 1)),
        (datetime(2027, 3, 1), (115, 2)),
        (datetime(2027, 8, 1), (116, 1)),
    ],
)
def test_current_term(when, expected):
    assert current_term(when.replace(tzinfo=ZoneInfo("Asia/Taipei"))) == expected


# ---- token store ----------------------------------------------------------


def test_token_store_is_private_and_has_no_password(store):
    store.save(Session(student_id="410999999", auth_token=make_jwt(), refresh_token="r"))
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode == 0o600
    assert "password" not in store.path.read_text()
    loaded = store.load()
    assert loaded and loaded.display_name == "測試學生" and not loaded.is_expired()


# ---- client ---------------------------------------------------------------


@respx.mock
async def test_login_saves_session(settings):
    route = respx.post(f"{API}/FjuBase/api/Account/LdapLogin").mock(return_value=login_ok())
    client = SisClient(settings)
    session = await client.login("410999999", "pw")
    body = json.loads(route.calls.last.request.content)
    assert body == {"empNo": "410999999", "password": "pw", "systemSn": 31}
    assert settings.store.load().auth_token == session.auth_token
    await client.aclose()


@respx.mock
async def test_401_triggers_refresh_then_retry(settings):
    settings.store.save(Session(student_id="410999999", auth_token=make_jwt(), refresh_token="r1"))
    new_token = make_jwt()
    respx.post(f"{API}/FjuBase/api/Account/RefreshToken").mock(return_value=login_ok(new_token, "r2"))
    grades = respx.get(f"{API}/Score/api/GradesInquiry/Grades").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json={"result": [{"courseName": "統計學"}]})]
    )
    client = SisClient(settings)
    result = await client.grades()
    assert result == [{"courseName": "統計學"}]
    assert grades.calls.last.request.headers["authorization"] == f"Bearer {new_token}"
    assert settings.store.load().refresh_token == "r2"
    await client.aclose()


@respx.mock
async def test_expired_session_relogs_in_with_credentials(store):
    store.save(Session(student_id="410999999", auth_token=make_jwt(exp_in=-10), refresh_token=""))
    settings = SisSettings(store=store, student_id="410999999", password="pw")
    respx.post(f"{API}/FjuBase/api/Account/LdapLogin").mock(return_value=login_ok())
    respx.get(f"{API}/Register/api/NotFile/Info").mock(
        return_value=httpx.Response(200, json={"result": {"hy": 115, "ht": 1, "registerStatus": 1}})
    )
    client = SisClient(settings)
    out = await client.registration_status()
    assert out["registered"] is True and out["source"] == "registration page"
    await client.aclose()


async def test_not_logged_in_without_session_or_credentials(settings):
    client = SisClient(settings)
    with pytest.raises(NotLoggedIn):
        await client.ensure_session()
    await client.aclose()


@respx.mock
async def test_course_search_works_signed_out(settings):
    route = respx.get(f"{API}/FjuCourse/api/CourseStudent/CourseStudentQueryByBasics").mock(
        return_value=httpx.Response(200, json={"result": {"items": []}})
    )
    client = SisClient(settings)
    await client.search_courses(keyword="資料庫", year=115, term=2)
    req = route.calls.last.request
    assert "authorization" not in req.headers
    params = req.url.params
    # Mirrors the request the public search page sends (captured live 2026-12-14).
    assert params["CouCna"] == "資料庫" and params["Hy"] == "115" and params["Ht"] == "2"
    assert params["ScoTyp"] == "100"
    assert params["lcid"] == "1028"
    assert params["page"] == params["pageNumber"] == "1"
    assert params["rowsPerPage"] == params["pageSize"] == "25"
    assert "TchCna" not in params
    await client.aclose()


def test_forbidden_paths():
    assert SisClient.path_forbidden("/StuLeave/123/Confirm")
    assert SisClient.path_forbidden("/FjuBase/api/Account/LdapLogin")
    assert not SisClient.path_forbidden("/StuLeave/Stat")


# ---- server ---------------------------------------------------------------


async def test_toolsets(settings):
    public = {t.name for t in await build_server(settings, toolset="public").list_tools()}
    student = {t.name for t in await build_server(settings, toolset="student").list_tools()}
    assert public == {"server_info", "search_courses", "search_general_ed_courses", "list_general_ed_subgroups"}
    assert {"list_grades", "leave_stats", "raw_api", "auth_status"} <= student
    assert not any("submit" in n or "confirm" in n or "apply" in n for n in student)


def _payload(result):
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


@respx.mock
async def test_list_grades_tool_redacts(settings):
    settings.store.save(Session(student_id="410999999", auth_token=make_jwt(), refresh_token="r"))
    respx.get(f"{API}/Score/api/GradesInquiry/Grades").mock(
        return_value=httpx.Response(200, json={"result": [{"courseName": "會計學", "score": 88, "idNo": "A123456789"}]})
    )
    server = build_server(settings, toolset="student")
    data = _payload(await server.call_tool("list_grades", {}))
    assert data["count"] == 1
    assert data["items"][0]["score"] == 88 and data["items"][0]["idNo"] == REDACTED


@respx.mock
async def test_raw_api_blocks_writes_and_confirm(settings):
    settings.store.save(Session(student_id="410999999", auth_token=make_jwt(), refresh_token="r"))
    server = build_server(settings, toolset="student", raw_writes=False)
    out = _payload(await server.call_tool("raw_api", {"path": "/StuLeave", "service": "leave", "method": "POST"}))
    assert "GET-only" in out["error"]
    server_w = build_server(settings, toolset="student", raw_writes=True)
    out = _payload(
        await server_w.call_tool("raw_api", {"path": "/StuLeave/9/Confirm", "service": "leave", "method": "PUT"})
    )
    assert "blocked" in out["error"]


@respx.mock
async def test_leave_stats_uses_leave_api(settings):
    settings.store.save(Session(student_id="410999999", auth_token=make_jwt(), refresh_token="r"))
    route = respx.get(f"{LEAVE}/StuLeave/Stat").mock(return_value=httpx.Response(200, json={"result": []}))
    server = build_server(settings, toolset="student")
    await server.call_tool("leave_stats", {"year": 115, "term": 1})
    assert route.calls.last.request.url.params["StuNo"] == "410999999"


async def test_tool_returns_error_when_signed_out(settings):
    server = build_server(settings, toolset="student")
    data = _payload(await server.call_tool("list_grades", {}))
    assert data["kind"] == "NotLoggedIn"


def test_serve_defaults_to_http_and_needs_token(monkeypatch, capsys):
    from fju_mcp_servers.sis import __main__ as cli

    for var in ("FJU_MCP_HTTP_TOKEN", "FJU_MCP_ALLOW_NO_AUTH", "FJU_MCP_TRANSPORT"):
        monkeypatch.delenv(var, raising=False)
    assert cli.main(["serve"]) == 2
    assert "FJU_MCP_HTTP_TOKEN" in capsys.readouterr().err


def test_serve_stdio_still_available(monkeypatch):
    from fju_mcp_servers.sis import __main__ as cli

    ran = {}

    class FakeServer:
        def run(self, transport):
            ran["transport"] = transport

    monkeypatch.setattr(cli, "build_server", lambda **_: FakeServer())
    assert cli.main(["serve", "--transport", "stdio"]) == 0
    assert ran["transport"] == "stdio"


def test_env_file_loads_and_real_env_wins(tmp_path, monkeypatch):
    from fju_mcp_servers.common.envfile import env, load_env

    f = tmp_path / ".env"
    f.write_text("FJU_SIS_LANG=en   # comment\nFJU_MCP_PORT=9100\nFJU_VERIFY_TLS=\nFJU_TEST_ONLY_A=from-file\n")
    for k in ("FJU_SIS_LANG", "FJU_MCP_PORT", "FJU_VERIFY_TLS", "FJU_TEST_ONLY_A"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FJU_MCP_PORT", "8123")
    assert load_env(f) == f
    assert env("FJU_SIS_LANG") == "en"
    assert env("FJU_MCP_PORT") == "8123"  # real environment wins
    assert env("FJU_VERIFY_TLS", "default") == "default"  # empty means unset
    from fju_mcp_servers.sis.server import settings_from_env

    s = settings_from_env()
    assert s.verify_tls is True
    assert s.lcid == 1033


def test_env_file_found_from_working_directory(tmp_path, monkeypatch):
    from fju_mcp_servers.common.envfile import find_env_file

    (tmp_path / ".env").write_text("X=1\n")
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    monkeypatch.delenv("FJU_ENV_FILE", raising=False)
    assert find_env_file() == tmp_path / ".env"


async def test_client_reopens_after_close(tmp_path):
    import httpx

    from fju_mcp_servers.common.tokenstore import TokenStore
    from fju_mcp_servers.sis.client import SisClient, SisSettings

    client = SisClient(
        SisSettings(store=TokenStore(tmp_path / "s.json")),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"result": []})),
    )
    await client.aclose()
    assert await client.search_courses(keyword="x") == []


GDPT = f"{API}/FjuCourse/api/CourseStudent/CourseStudentQueryByGDPT"


@respx.mock
async def test_general_ed_search_sends_the_pages_params(settings):
    route = respx.get(GDPT).mock(return_value=httpx.Response(200, json={"result": {"result": []}}))
    client = SisClient(settings)
    await client.search_general_ed("人文藝術", year=115, term=1, sub_group="pta8", open_only=True)
    params = route.calls.last.request.url.params
    assert params["GDptGroup"] == "PT" and params["GDptNo"] == "PTA8"
    assert params["DayNgt"] == "D" and params["ACTFlag"] == "true" and params["ScoTyp"] == "100"
    assert params["Hy"] == "115" and params["Ht"] == "1"
    await client.search_general_ed("nt", year=115, term=1)
    params = route.calls.last.request.url.params
    assert params["GDptGroup"] == "NT" and "GDptNo" not in params and params["ACTFlag"] == "false"
    await client.aclose()


@respx.mock
async def test_general_ed_rejects_unknown_area_instead_of_returning_everything(settings):
    route = respx.get(GDPT).mock(return_value=httpx.Response(200, json={"result": {"result": []}}))
    server = build_server(settings, toolset="public")
    data = _payload(await server.call_tool("search_general_ed_courses", {"group": "1"}))
    assert "error" in data and "NT" in data["error"]
    data = _payload(await server.call_tool("search_general_ed_courses", {"group": "PT", "sub_group": "NTA1"}))
    assert "error" in data
    assert not route.called


@respx.mock
async def test_registration_falls_back_to_enrollment_record(settings):
    settings.store.save(Session(student_id="410999999", auth_token=make_jwt(), refresh_token="r"))
    respx.get(f"{API}/Register/api/NotFile/Info").mock(
        return_value=httpx.Response(200, json={"result": {"hy": 115, "ht": 1, "registerStatus": None}})
    )
    respx.get(f"{API}/Education/api/OnlineStuStatusCertApply/GetStuInfo").mock(
        return_value=httpx.Response(
            200,
            json={
                "result": {
                    "hisStuStatusInfo": [
                        {"hy": 114, "ht": 2, "isReg": True, "isCurrent": False},
                        {"hy": 115, "ht": 1, "isReg": True, "isCurrent": True},
                    ]
                }
            },
        )
    )
    client = SisClient(settings)
    out = await client.registration_status()
    assert out["registered"] is True
    assert "115-1" in out["status_text"] and out["source"].startswith("enrollment record")
    assert out["registration_page"]["registerStatus"] is None
    await client.aclose()


@respx.mock
async def test_failed_refresh_is_explained(settings):
    settings.store.save(Session(student_id="410999999", auth_token=make_jwt(exp_in=-10), refresh_token="old"))
    respx.post(f"{API}/FjuBase/api/Account/RefreshToken").mock(
        return_value=httpx.Response(401, json={"message": "refresh token expired"})
    )
    server = build_server(settings, toolset="student")
    data = _payload(await server.call_tool("auth_status", {}))
    assert data["signed_in"] is False
    assert data["session_file_exists"] is True
    assert "refresh" in data["last_renew_error"].lower()
    assert "FJU_PASSWORD" in data["error"]
