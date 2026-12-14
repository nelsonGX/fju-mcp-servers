"""MCP server for the FJU Student Information Platform (學生資訊平台).

Toolsets (FJU_SIS_TOOLSET):
  public   course search only; no sign-in needed
  student  public + the student's own records, read-only (default)

Nothing here submits a form or changes a record. raw_api is GET-only unless
FJU_SIS_RAW_WRITES=1, and some paths (final leave submission, account
endpoints) are refused whatever the setting.
"""

from __future__ import annotations

import base64
import io
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field

from fju_mcp_servers import __version__
from fju_mcp_servers.common.envfile import env
from fju_mcp_servers.common.output import shape
from fju_mcp_servers.common.tokenstore import TokenStore
from fju_mcp_servers.sis.client import (
    LCID_EN_US,
    LCID_ZH_TW,
    AuthError,
    SisClient,
    SisError,
    SisSettings,
)

CHANGELOG = [
    "0.1.0: first release. Read-only tools for profile, grades, semester rank, registration status, "
    "transcript and enrollment-certificate PDFs, course and general-ed search, leave types, leave "
    "records and leave-hour stats; GET-only raw_api; redaction of national ID, birthday, address and phone.",
]

TOOLSETS = ("public", "student")

INSTRUCTIONS = """\
Fu Jen Catholic University Student Information Platform (sis.fju.edu.tw), acting as the configured student.
Start with auth_status, then list_grades, semester_ranks, registration_status, leave_stats.
search_courses works without signing in. Years are ROC academic years (e.g. 115) and terms are 1 or 2;
omit them for the current term. Use raw_api only when no named tool covers the endpoint.
Personal identifiers (national ID, birthday, address, phone) are redacted from every result.
"""

DOC_CACHE_SECONDS = 300
CHUNK_BYTES = 512 * 1024


@dataclass
class _CachedDoc:
    data: bytes
    filename: str
    at: float = field(default_factory=time.time)


def _env_flag(name: str, default: bool = False) -> bool:
    val = env(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _read_password() -> str | None:
    path = env("FJU_PASSWORD_FILE")
    if path:
        return Path(path).expanduser().read_text("utf-8").strip() or None
    return env("FJU_PASSWORD")


def settings_from_env() -> SisSettings:
    lang = env("FJU_SIS_LANG", "zh").lower()
    return SisSettings(
        store=TokenStore(env("FJU_SIS_SESSION_FILE", "~/.config/fju-mcp/sis-session.json")),
        student_id=env("FJU_STUDENT_ID"),
        password=_read_password(),
        api_base=env("FJU_SIS_API_BASE", SisSettings.api_base).rstrip("/"),
        leave_api_base=env("FJU_SIS_LEAVE_API_BASE", SisSettings.leave_api_base).rstrip("/"),
        system_sn=int(env("FJU_SIS_SYSTEM_SN", str(SisSettings.system_sn))),
        lcid=LCID_EN_US if lang.startswith("en") else LCID_ZH_TW,
        verify_tls=_env_flag("FJU_VERIFY_TLS", True),
    )


def _pdf_text(data: bytes, max_pages: int | None = None) -> list[dict[str, Any]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = reader.pages if max_pages is None else reader.pages[:max_pages]
    return [{"page": i + 1, "text": (p.extract_text() or "").strip()} for i, p in enumerate(pages)]


def build_server(
    settings: SisSettings | None = None,
    *,
    toolset: str | None = None,
    raw_writes: bool | None = None,
    client: SisClient | None = None,
    host: str = "127.0.0.1",
    allowed_hosts: list[str] | None = None,
) -> FastMCP:
    settings = settings or settings_from_env()
    toolset = (toolset or env("FJU_SIS_TOOLSET", "student")).lower()
    if toolset not in TOOLSETS:
        raise ValueError(f"FJU_SIS_TOOLSET must be one of {', '.join(TOOLSETS)}")
    raw_writes = _env_flag("FJU_SIS_RAW_WRITES") if raw_writes is None else raw_writes
    sis = client or SisClient(settings)
    docs: dict[str, _CachedDoc] = {}

    # Over HTTP, FastMCP enters this lifespan once per MCP session, not once per process, so it must not
    # close the shared school client. The client lives as long as the process.
    @asynccontextmanager
    async def lifespan(_: FastMCP):
        yield {}

    security = None
    if allowed_hosts:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts)
    elif host not in ("127.0.0.1", "localhost", "::1"):
        # Behind a reverse proxy on a public host name; the bearer gate guards access.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    mcp = FastMCP("fju-sis", instructions=INSTRUCTIONS, lifespan=lifespan, host=host, transport_security=security)

    async def run(coro) -> Any:
        try:
            result = await coro
            if isinstance(result, list):
                result = {"count": len(result), "items": result}
            return shape(result)
        except (AuthError, SisError) as exc:
            return {"error": str(exc), "kind": type(exc).__name__}
        except httpx.HTTPError as exc:
            return {"error": f"Could not reach the school server: {exc}", "kind": type(exc).__name__}

    # ---- always on ---------------------------------------------------------

    @mcp.tool()
    async def server_info() -> dict[str, Any]:
        """Return server version, changelog, toolset and configuration status."""
        session = sis.cached_session()
        return {
            "server": "fju-sis",
            "version": __version__,
            "changelog": CHANGELOG,
            "toolset": toolset,
            "raw_api_writes": "allowed" if raw_writes else "blocked (GET only)",
            "api_base": settings.api_base,
            "leave_api_base": settings.leave_api_base,
            "language": "en" if settings.lcid == LCID_EN_US else "zh-TW",
            "credentials_configured": settings.credentials_configured,
            "session_saved": session is not None,
            "session_expired": session.is_expired(skew=0) if session else None,
            "last_renew_error": sis.last_renew_error,
            "verify_tls": settings.verify_tls,
        }

    @mcp.tool()
    async def search_courses(
        keyword: Annotated[str | None, Field(description="Course name keyword (科目名稱)")] = None,
        teacher: Annotated[str | None, Field(description="Teacher name keyword (教師姓名)")] = None,
        year: Annotated[int | None, Field(description="ROC academic year, e.g. 115. Default: current")] = None,
        term: Annotated[int | None, Field(description="1 or 2. Default: current")] = None,
        page: int = 1,
        page_size: Annotated[int, Field(ge=1, le=100)] = 25,
        course_type: Annotated[
            int, Field(description="課程類別 code (ScoTyp). 100 = 一般學期 (regular term), the default")
        ] = 100,
    ) -> Any:
        """Search course offerings (開課資料查詢) by course name and/or teacher. Works without signing in."""
        if not keyword and not teacher:
            return {"error": "Give a course keyword, a teacher, or both."}
        return await run(sis.search_courses(keyword, teacher, year, term, page, page_size, course_type))

    @mcp.tool()
    async def search_general_ed_courses(
        group: Annotated[
            str,
            Field(
                description="通識領域 code: NT 自然與科技, PT 人文藝術, ST 社會科學, DT 永續素養 "
                "(the Chinese name also works)"
            ),
        ],
        year: Annotated[int | None, Field(description="ROC academic year, e.g. 115. Default: current")] = None,
        term: Annotated[int | None, Field(description="1 or 2. Default: current")] = None,
        sub_group: Annotated[
            str | None, Field(description="通識學群 code such as PTA8; list them with list_general_ed_subgroups")
        ] = None,
        division: Annotated[str, Field(description="開課部別: D 日間部 (default), C 進修部, G 研究所, T 二年制")] = "D",
        open_only: Annotated[bool, Field(description="Only courses open for selection (開放選課條)")] = False,
        page: int = 1,
        page_size: Annotated[int, Field(ge=1, le=100)] = 25,
    ) -> Any:
        """List general-education (通識) course offerings in one area (通識課程查詢). Works without signing in."""
        return await run(sis.search_general_ed(group, year, term, page, page_size, sub_group, division, open_only))

    @mcp.tool()
    async def list_general_ed_subgroups(
        group: Annotated[str, Field(description="通識領域 code: NT, PT, ST or DT")],
    ) -> Any:
        """The 通識學群 (sub-groups) inside one general-education area, for search_general_ed_courses."""
        return await run(sis.general_ed_subgroups(group))

    if toolset == "public":
        return mcp

    # ---- the student's own records (read-only) ----------------------------

    @mcp.tool()
    async def auth_status() -> dict[str, Any]:
        """Sign in if needed and return who the server is acting as. Never returns tokens."""
        try:
            session = await sis.ensure_session()
        except AuthError as exc:
            return {
                "signed_in": False,
                "error": str(exc),
                "credentials_configured": settings.credentials_configured,
                "session_file": str(settings.store.path),
                "session_file_exists": settings.store.path.exists(),
                "last_renew_error": sis.last_renew_error,
            }
        return {"signed_in": True, **session.summary()}

    @mcp.tool()
    async def get_student_profile() -> Any:
        """Basic student record: department, class, year of study, status. Personal identifiers are redacted."""
        return await run(sis.student_info())

    @mcp.tool()
    async def list_grades(
        year: Annotated[int | None, Field(description="ROC academic year; omit for all years")] = None,
        term: Annotated[int | None, Field(description="1 or 2; omit for both terms")] = None,
    ) -> Any:
        """Per-course grades and credits (成績查詢), newest first. Omit year and term for the full history."""
        return await run(sis.grades(year, term))

    @mcp.tool()
    async def semester_ranks() -> Any:
        """Semester averages with class and department rank (學期排名)."""
        return await run(sis.semester_ranks())

    @mcp.tool()
    async def registration_status() -> Any:
        """This term's registration status (當學期註冊狀況). `registered` is true, false, or null if unknown.

        Outside the registration page's query window it falls back to the enrollment record's flag."""
        return await run(sis.registration_status())

    @mcp.tool()
    async def list_transcripts() -> Any:
        """Terms for which a digital transcript (數位成績單) can be downloaded."""
        return await run(sis.transcript_list())

    @mcp.tool()
    async def list_enrollment_cert_terms() -> Any:
        """Terms for which a digital enrollment certificate (數位在學證明) can be downloaded."""
        return await run(sis.enrollment_cert_terms())

    async def _serve_doc(key: str, fetch, mode: str, offset: int) -> Any:
        cached = docs.get(key)
        if cached is None or time.time() - cached.at > DOC_CACHE_SECONDS:
            try:
                data, name = await fetch()
            except (AuthError, SisError) as exc:
                return {"error": str(exc), "kind": type(exc).__name__}
            cached = docs[key] = _CachedDoc(data, name)
        base = {"filename": cached.filename, "size_bytes": len(cached.data)}
        if mode == "text":
            return shape({**base, "pages": _pdf_text(cached.data)})
        chunk = cached.data[offset : offset + CHUNK_BYTES]
        nxt = offset + len(chunk)
        return {
            **base,
            "offset": offset,
            "chunk_bytes": len(chunk),
            "next_offset": nxt if nxt < len(cached.data) else None,
            "base64": base64.b64encode(chunk).decode(),
        }

    @mcp.tool()
    async def get_transcript(
        year: int,
        term: Annotated[int, Field(ge=1, le=2)],
        include_ranking: bool = True,
        mode: Annotated[
            Literal["text", "base64"], Field(description="text: page text; base64: raw PDF bytes")
        ] = "text",
        offset: Annotated[int, Field(ge=0, description="Byte offset for base64 chunks")] = 0,
    ) -> Any:
        """Download one term's official digital transcript PDF, as page text or base64 chunks."""
        key = f"transcript:{year}:{term}:{include_ranking}"
        return await _serve_doc(key, lambda: sis.transcript_pdf(year, term, include_ranking), mode, offset)

    @mcp.tool()
    async def get_enrollment_cert(
        year: int,
        term: Annotated[int, Field(ge=1, le=2)],
        english: bool = False,
        mode: Annotated[
            Literal["text", "base64"], Field(description="text: page text; base64: raw PDF bytes")
        ] = "text",
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> Any:
        """Download the digital enrollment certificate PDF for a term (Chinese or English)."""
        key = f"cert:{year}:{term}:{english}"
        return await _serve_doc(key, lambda: sis.enrollment_cert_pdf(year, term, english), mode, offset)

    @mcp.tool()
    async def list_leave_types() -> Any:
        """Leave categories (假別) the platform accepts, e.g. sick or personal leave."""
        return await run(sis.leave_types())

    @mcp.tool()
    async def list_class_periods() -> Any:
        """Class periods (節次) with their start and end times."""
        return await run(sis.class_periods())

    @mcp.tool()
    async def list_leave_records(
        year: int | None = None,
        term: int | None = None,
        page: int = 1,
        page_size: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> Any:
        """The student's leave applications (請假紀錄) and their approval state, for a term."""
        return await run(sis.leave_records(year, term, page, page_size))

    @mcp.tool()
    async def leave_stats(year: int | None = None, term: int | None = None) -> Any:
        """Leave hours per course for a term, to see how close each course is to the absence limit."""
        return await run(sis.leave_stats(year, term))

    @mcp.tool()
    async def raw_api(
        path: Annotated[str, Field(description="Path under the API host, e.g. /Score/api/GradesInquiry/Grades")],
        service: Literal["sis", "leave"] = "sis",
        params: dict[str, Any] | None = None,
        method: Literal["GET", "POST", "PUT", "DELETE"] = "GET",
        body: Any = None,
    ) -> Any:
        """Call a platform endpoint no named tool covers. GET only unless the server allows writes."""
        if sis.path_forbidden(path):
            return {"error": "This path is blocked on this server (account or final-submission endpoint)."}
        if method != "GET" and not raw_writes:
            return {"error": "raw_api is GET-only on this server."}
        resp = None
        try:
            resp = await sis.request(method, path, service=service, params=params, json_body=body)
        except (AuthError, SisError) as exc:
            return {"error": str(exc), "kind": type(exc).__name__}
        ctype = resp.headers.get("content-type", "")
        out: dict[str, Any] = {"status": resp.status_code, "content_type": ctype}
        if "json" in ctype:
            try:
                out["json"] = resp.json()
            except ValueError:
                out["text"] = resp.text
        elif ctype.startswith("text/"):
            out["text"] = resp.text
        else:
            out["size_bytes"] = len(resp.content)
            out["note"] = "Binary response not shown."
        return shape(out)

    return mcp
