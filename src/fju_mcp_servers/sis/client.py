"""Async client for the FJU Student Information Platform (sis.fju.edu.tw).

The web app at sis.fju.edu.tw is a single-page app. It signs in with the LDAP
account (student ID + password, no CAPTCHA on that path), gets a JWT plus a
refresh token, and calls JSON APIs with `Authorization: Bearer <jwt>`.

API paths were mapped from a public third-party client and from the web app's
public pages; see docs/sis-api.md. They have not all been checked live yet.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

import httpx

from fju_mcp_servers.common import tls
from fju_mcp_servers.common.semester import resolve_term
from fju_mcp_servers.common.tokenstore import Session, TokenStore

DEFAULT_API_BASE = "https://travellerlink.fju.edu.tw"
DEFAULT_LEAVE_API_BASE = "https://explorelink.fju.edu.tw/stuLeave/api"
DEFAULT_SYSTEM_SN = 31
LCID_ZH_TW = 1028
LCID_EN_US = 1033
COURSE_TYPE_REGULAR = 100  # 課程類別 一般學期 (ScoTyp); other codes not mapped yet

# 通識領域 codes the 通識課程查詢 page offers (checked live 2026-12-14).
GEN_ED_GROUPS = {
    "NT": "自然與科技領域",
    "PT": "人文藝術領域",
    "ST": "社會科學領域",
    "DT": "永續素養領域",
}
_GEN_ED_ALIASES = {
    "自然": "NT",
    "自然與科技": "NT",
    "自然科技": "NT",
    "science": "NT",
    "natural": "NT",
    "人文": "PT",
    "人文藝術": "PT",
    "humanities": "PT",
    "arts": "PT",
    "社會": "ST",
    "社會科學": "ST",
    "social": "ST",
    "永續": "DT",
    "永續素養": "DT",
    "sustainability": "DT",
}
# 開課部別: D 日間部, C 進修部, G 研究所, T 二年制 (as listed on the page)
DIVISIONS = ("D", "C", "G", "T")


def normalize_gen_ed_group(group: str) -> str:
    raw = (group or "").strip()
    code = raw.upper()
    if code in GEN_ED_GROUPS:
        return code
    for name, alias_code in _GEN_ED_ALIASES.items():
        if raw.lower() == name.lower() or raw == GEN_ED_GROUPS.get(alias_code):
            return alias_code
    for c, label in GEN_ED_GROUPS.items():
        if raw and raw in label:
            return c
    choices = ", ".join(f"{c} ({n})" for c, n in GEN_ED_GROUPS.items())
    raise SisError(f"Unknown general-education area {group!r}. Use one of: {choices}.")


# Paths that must never be called through raw_api, whatever the settings say.
FORBIDDEN_PATH_PATTERNS = (
    re.compile(r"/StuLeave/[^/]+/Confirm", re.I),  # final leave submission
    re.compile(r"/Account/", re.I),  # login / refresh / password endpoints
)


class SisError(RuntimeError):
    """The platform answered with an error."""


class AuthError(SisError):
    """Signing in or refreshing failed."""


class NotLoggedIn(AuthError):
    """No usable session and no credentials to make one."""


@dataclass
class SisSettings:
    store: TokenStore
    student_id: str | None = None
    password: str | None = None
    api_base: str = DEFAULT_API_BASE
    leave_api_base: str = DEFAULT_LEAVE_API_BASE
    system_sn: int = DEFAULT_SYSTEM_SN
    lcid: int = LCID_ZH_TW
    verify_tls: bool = True
    timeout: float = 30.0
    max_concurrency: int = 2

    @property
    def credentials_configured(self) -> bool:
        return bool(self.student_id and self.password)


def _error_text(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        for key in ("message", "Message", "errorMessage", "error_description", "error", "title", "msg"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        errors = payload.get("errors")
        if isinstance(errors, dict):
            flat = [str(m) for msgs in errors.values() for m in (msgs if isinstance(msgs, list) else [msgs])]
            if flat:
                return "; ".join(flat)
    return fallback


def _unwrap(payload: Any) -> Any:
    if isinstance(payload, dict) and "result" in payload:
        return payload["result"]
    return payload


def _filename(resp: httpx.Response, fallback: str) -> str:
    disp = resp.headers.get("content-disposition", "")
    match = re.search(r"filename\*=UTF-8''([^;]+)", disp, re.I) or re.search(r'filename="?([^";]+)"?', disp, re.I)
    if match:
        from urllib.parse import unquote

        return unquote(match.group(1)).strip()
    return fallback


class SisClient:
    def __init__(self, settings: SisSettings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self._transport = transport
        self._http = self._make_http()
        self._tls_lock = asyncio.Lock()
        self._tls_repaired: set[str] = set()
        self._session: Session | None = None
        self._auth_lock = asyncio.Lock()
        self.last_renew_error: str | None = None
        self._slots = asyncio.Semaphore(max(1, settings.max_concurrency))

    async def aclose(self) -> None:
        await self._http.aclose()

    def _make_http(self) -> httpx.AsyncClient:
        verify: Any = False
        if self.settings.verify_tls:
            verify = tls.build_ssl_context() if self._transport is None else True
        return httpx.AsyncClient(
            timeout=self.settings.timeout,
            verify=verify,
            transport=self._transport,
            headers={"User-Agent": "fju-mcp-servers/sis"},
            follow_redirects=False,
        )

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request; if the server's certificate chain is incomplete, complete it once and retry."""
        if self._http.is_closed:  # never fail just because something closed the shared client
            self._http = self._make_http()
        try:
            return await self._http.request(method, url, **kwargs)
        except httpx.ConnectError as exc:
            host = httpx.URL(url).host
            if not (self.settings.verify_tls and self._transport is None and tls.is_issuer_error(exc)):
                raise
            async with self._tls_lock:
                if host not in self._tls_repaired:
                    report = await asyncio.to_thread(tls.repair_chain, host)
                    if not report.verified_after:
                        raise SisError(f"TLS certificate check failed for {host}: {report.error}") from exc
                    self._tls_repaired.add(host)
                    old, self._http = self._http, self._make_http()
                    await old.aclose()
            return await self._http.request(method, url, **kwargs)

    # ---- session handling -------------------------------------------------

    def cached_session(self) -> Session | None:
        if self._session is None:
            self._session = self.settings.store.load()
        return self._session

    async def login(self, student_id: str, password: str) -> Session:
        student_id = student_id.strip()
        if not student_id or not password:
            raise AuthError("Student ID and password are both required.")
        resp = await self._send(
            "POST",
            f"{self.settings.api_base}/FjuBase/api/Account/LdapLogin",
            json={"empNo": student_id, "password": password, "systemSn": self.settings.system_sn},
            headers={"Accept": "application/json"},
        )
        payload = self._json_or_none(resp)
        result = _unwrap(payload) if isinstance(payload, dict) else None
        token = str((result or {}).get("auth_token") or "").strip() if isinstance(result, dict) else ""
        if resp.status_code >= 400 or not token:
            raise AuthError(_error_text(payload, f"LDAP login failed (HTTP {resp.status_code})."))
        session = Session(
            student_id=student_id,
            auth_token=token,
            refresh_token=str(result.get("refresh_token") or "").strip(),
        )
        self.settings.store.save(session)
        self._session = session
        return session

    async def _refresh(self, session: Session) -> Session:
        if not session.refresh_token:
            raise AuthError("No refresh token saved.")
        resp = await self._send(
            "POST",
            f"{self.settings.api_base}/FjuBase/api/Account/RefreshToken",
            params={"refreshToken": session.refresh_token, "empNo": session.student_id},
            headers={"Accept": "application/json", "Authorization": f"Bearer {session.auth_token}"},
            content=b"",
        )
        payload = self._json_or_none(resp)
        result = _unwrap(payload) if isinstance(payload, dict) else None
        token = str((result or {}).get("auth_token") or "").strip() if isinstance(result, dict) else ""
        if resp.status_code >= 400 or not token:
            raise AuthError(_error_text(payload, f"Token refresh failed (HTTP {resp.status_code})."))
        renewed = Session(
            student_id=session.student_id,
            auth_token=token,
            refresh_token=str(result.get("refresh_token") or session.refresh_token).strip(),
        )
        self.settings.store.save(renewed)
        self._session = renewed
        return renewed

    async def _renew(self, stale: Session | None) -> Session:
        """Refresh, else log in again with configured credentials."""
        async with self._auth_lock:
            current = self.cached_session()
            if current is not None and stale is not None and current.auth_token != stale.auth_token:
                return current  # someone else already renewed it
            refresh_note = ""
            if current is not None and current.refresh_token:
                try:
                    session = await self._refresh(current)
                    self.last_renew_error = None
                    return session
                except (AuthError, httpx.HTTPError) as exc:
                    self.last_renew_error = f"Token refresh failed: {exc}"
                    refresh_note = f" The saved session expired and the platform refused to refresh it ({exc})."
            if self.settings.credentials_configured:
                try:
                    session = await self.login(self.settings.student_id or "", self.settings.password or "")
                except AuthError as exc:
                    self.last_renew_error = f"Automatic re-login failed: {exc}"
                    raise
                self.last_renew_error = None
                return session
            if current is None:
                msg = "Not signed in to the Student Information Platform."
            else:
                msg = "The saved sign-in has expired." + refresh_note
            self.last_renew_error = self.last_renew_error or msg
            raise NotLoggedIn(
                msg + " Run `fju-sis-mcp login` on the server, or put FJU_STUDENT_ID and FJU_PASSWORD "
                "(or FJU_PASSWORD_FILE) in the server's .env so it can sign in again by itself."
            )

    async def ensure_session(self) -> Session:
        session = self.cached_session()
        if session is None or session.is_expired():
            session = await self._renew(session)
        return session

    def logout(self) -> None:
        self.settings.store.clear()
        self._session = None

    # ---- requests ---------------------------------------------------------

    @staticmethod
    def _json_or_none(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return None

    def _url(self, service: str, path: str) -> str:
        base = self.settings.leave_api_base if service == "leave" else self.settings.api_base
        return f"{base}/{path.lstrip('/')}"

    async def request(
        self,
        method: str,
        path: str,
        *,
        service: str = "sis",
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        auth: bool = True,
        accept: str = "application/json",
    ) -> httpx.Response:
        url = self._url(service, path)
        clean = {k: str(v) for k, v in (params or {}).items() if v is not None and v != ""}
        async with self._slots:
            session = await self.ensure_session() if auth else None
            headers = {"Accept": accept}
            if session:
                headers["Authorization"] = f"Bearer {session.auth_token}"
            resp = await self._send(method, url, params=clean, json=json_body, headers=headers)
            if resp.status_code == 401 and auth:
                session = await self._renew(session)
                headers["Authorization"] = f"Bearer {session.auth_token}"
                resp = await self._send(method, url, params=clean, json=json_body, headers=headers)
            if resp.status_code == 401:
                raise AuthError("The platform rejected the session (HTTP 401).")
            return resp

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        resp = await self.request("GET", path, **kwargs)
        payload = self._json_or_none(resp)
        if resp.status_code >= 400:
            raise SisError(_error_text(payload, f"Request failed (HTTP {resp.status_code})."))
        if payload is None:
            raise SisError("The platform answered with something that isn't JSON.")
        return _unwrap(payload)

    async def get_pdf(self, path: str, fallback_name: str, **kwargs: Any) -> tuple[bytes, str]:
        resp = await self.request("GET", path, accept="application/pdf, application/octet-stream, */*", **kwargs)
        if resp.status_code >= 400:
            raise SisError(_error_text(self._json_or_none(resp), f"Download failed (HTTP {resp.status_code})."))
        if not resp.content.startswith(b"%PDF-"):
            ctype = resp.headers.get("content-type", "unknown")
            raise SisError(f"Expected a PDF but got {ctype}.")
        return resp.content, _filename(resp, fallback_name)

    # ---- profile, grades, rank -------------------------------------------

    async def student_info(self) -> Any:
        return await self.get_json("/Score/api/GradesInquiry/StuBaseInfo", params={"lcId": self.settings.lcid})

    async def grades(self, year: int | None = None, term: int | None = None) -> Any:
        params: dict[str, Any] = {"LcId": self.settings.lcid, "SortBy": "Hy", "Descending": "true"}
        if year is not None:
            params["Hy"] = year
        if term is not None:
            params["Ht"] = term
        return await self.get_json("/Score/api/GradesInquiry/Grades", params=params)

    async def semester_ranks(self) -> Any:
        return await self.get_json("/Score/api/GradesInquiry/Rank/Semester")

    async def registration_status(self) -> Any:
        """當學期註冊狀況, with a plain-language reading.

        The platform's registerStatus is 1 once registration is done and null outside the window in
        which the 註冊狀況 page answers. When it is null, the enrollment record's isReg for the same
        term is added, since that list keeps the registered flag all term.
        """
        info = await self.get_json("/Register/api/NotFile/Info", params={"lcID": self.settings.lcid})
        if not isinstance(info, dict):
            return info
        status = info.get("registerStatus")
        out: dict[str, Any] = {"registration_page": info}
        if status == 1:
            out.update(registered=True, status_text="已完成註冊 (registered)", source="registration page")
            return out
        if status is not None:
            out.update(registered=None, status_text=f"Status code {status}; see registration_page.errorFields")
            return out
        out.update(
            registered=None,
            status_text="The registration page gives no status right now "
            "(outside its query window, or not confirmed yet).",
        )
        try:
            record = await self.enrollment_cert_terms()
        except (SisError, AuthError, httpx.HTTPError):
            return out
        rows = record.get("hisStuStatusInfo") if isinstance(record, dict) else None
        hy, ht = info.get("hy"), info.get("ht")
        match = None
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            same_term = hy is not None and str(row.get("hy")) == str(hy) and str(row.get("ht")) == str(ht)
            if same_term or (match is None and row.get("isCurrent")):
                match = row
                if same_term:
                    break
        if match is not None and match.get("isReg") is not None:
            out.update(
                registered=bool(match.get("isReg")),
                status_text=("已註冊 (registered)" if match.get("isReg") else "未註冊 (not registered)")
                + f" for {match.get('hy')}-{match.get('ht')}, per the enrollment record",
                source="enrollment record (在學證明 list)",
            )
        return out

    # ---- documents --------------------------------------------------------

    async def transcript_list(self) -> Any:
        session = await self.ensure_session()
        return await self.get_json(
            "/Score/api/ServiceDeskDigitalDocProvider/GetAllRecordList",
            params={"stuNo": session.student_id, "lcId": self.settings.lcid},
        )

    async def transcript_pdf(self, year: int, term: int, ranking: bool = True) -> tuple[bytes, str]:
        session = await self.ensure_session()
        return await self.get_pdf(
            "/Score/api/ServiceDeskDigitalDocProvider/ExportSemeTranscriptFile",
            f"transcript-{year}-{term}.pdf",
            params={
                "hy": year,
                "ht": term,
                "stuNo": session.student_id,
                "lcid": self.settings.lcid,
                "isRanking": "true" if ranking else "false",
            },
        )

    async def enrollment_cert_terms(self) -> Any:
        session = await self.ensure_session()
        return await self.get_json(
            "/Education/api/OnlineStuStatusCertApply/GetStuInfo",
            params={"stuNo": session.student_id, "lcId": self.settings.lcid},
        )

    async def enrollment_cert_pdf(self, year: int, term: int, english: bool = False) -> tuple[bytes, str]:
        session = await self.ensure_session()
        return await self.get_pdf(
            "/Education/api/OnlineStuStatusCertApply/Download",
            f"enrollment-{year}-{term}-{'en' if english else 'zh'}.pdf",
            params={
                "stuNO": session.student_id,
                "entAcaYear": year,
                "entAcaTerm": term,
                "version": 2 if english else 1,
            },
        )

    # ---- course search (also works without signing in, per the web app) ---

    async def _maybe_authed(self) -> bool:
        if self.cached_session() is not None or self.settings.credentials_configured:
            try:
                await self.ensure_session()
                return True
            except AuthError:
                return False
        return False

    async def search_courses(
        self,
        keyword: str | None = None,
        teacher: str | None = None,
        year: int | None = None,
        term: int | None = None,
        page: int = 1,
        page_size: int = 25,
        course_type: int = COURSE_TYPE_REGULAR,
    ) -> Any:
        """Same request the public 開課資料查詢 page sends (captured from the live site 2026-12-14)."""
        year, term = resolve_term(year, term)
        return await self.get_json(
            "/FjuCourse/api/CourseStudent/CourseStudentQueryByBasics",
            params={
                "Hy": year,
                "ScoTyp": course_type,  # 課程類別, required: without it the API returns no rows
                "Ht": term,
                "CouCna": keyword,
                "TchCna": teacher,
                "lcid": self.settings.lcid,
                "descending": "false",
                "page": page,
                "rowsPerPage": page_size,
                "pageNumber": page,
                "pageSize": page_size,
            },
            auth=await self._maybe_authed(),
        )

    async def search_general_ed(
        self,
        group: str,
        year: int | None = None,
        term: int | None = None,
        page: int = 1,
        page_size: int = 25,
        sub_group: str | None = None,
        division: str = "D",
        open_only: bool = False,
    ) -> Any:
        """Same request the public 通識課程查詢 page sends (captured from the live site 2026-12-14).

        The API silently ignores an unknown GDptGroup and returns every course, so the code is
        checked here first.
        """
        group = normalize_gen_ed_group(group)
        if sub_group:
            sub_group = sub_group.strip().upper()
            if not sub_group.startswith(group):
                raise SisError(f"Sub-group {sub_group} is not in area {group}; see list_general_ed_subgroups.")
        division = division.strip().upper()
        if division not in DIVISIONS:
            raise SisError(f"Unknown division {division!r}; use one of {', '.join(DIVISIONS)}.")
        year, term = resolve_term(year, term)
        return await self.get_json(
            "/FjuCourse/api/CourseStudent/CourseStudentQueryByGDPT",
            params={
                "Hy": year,
                "ScoTyp": COURSE_TYPE_REGULAR,
                "GDptGroup": group,
                "GDptNo": sub_group,
                "DayNgt": division,  # 開課部別; without it other divisions' courses come back too
                "ACTFlag": "true" if open_only else "false",  # 是否開放選課條
                "Ht": term,
                "Lcid": self.settings.lcid,
                "sortBy": "",
                "descending": "false",
                "page": page,
                "rowsPerPage": page_size,
                "pageNumber": page,
                "pageSize": page_size,
            },
            auth=await self._maybe_authed(),
        )

    async def general_ed_subgroups(self, group: str) -> Any:
        """學群 list for one 通識 area, as the 通識課程查詢 page loads it."""
        return await self.get_json(
            "/FjuCourse/api/SelfLearning/SelfLearningGDptNODDL",
            params={"gdptGroup": normalize_gen_ed_group(group), "lcId": self.settings.lcid},
            auth=False,
        )

    # ---- leave (read only) -------------------------------------------------

    async def leave_types(self) -> Any:
        return await self.get_json("/RefList/RefLeave", service="leave")

    async def class_periods(self) -> Any:
        return await self.get_json("/Course/Section", service="leave")

    async def leave_records(
        self, year: int | None = None, term: int | None = None, page: int = 1, page_size: int = 20
    ) -> Any:
        session = await self.ensure_session()
        year, term = resolve_term(year, term)
        return await self.get_json(
            "/StuLeave",
            service="leave",
            params={
                "hy": year,
                "ht": term,
                "stuKeyword": session.student_id,
                "pageNumber": page,
                "pageSize": page_size,
            },
        )

    async def leave_stats(self, year: int | None = None, term: int | None = None) -> Any:
        session = await self.ensure_session()
        year, term = resolve_term(year, term)
        return await self.get_json(
            "/StuLeave/Stat", service="leave", params={"Hy": year, "Ht": term, "StuNo": session.student_id}
        )

    # ---- escape hatch ------------------------------------------------------

    @staticmethod
    def path_forbidden(path: str) -> bool:
        return any(p.search(path) for p in FORBIDDEN_PATH_PATTERNS)
