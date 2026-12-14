"""Command line for the SIS server: `fju-sis-mcp login | status | logout | serve`."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys

import httpx

from fju_mcp_servers.common import tls
from fju_mcp_servers.common.envfile import env, load_env
from fju_mcp_servers.common.httpauth import BearerGate
from fju_mcp_servers.sis.client import AuthError, SisClient, SisError
from fju_mcp_servers.sis.server import build_server, settings_from_env


async def _login(student_id: str | None) -> int:
    settings = settings_from_env()
    student_id = student_id or settings.student_id or input("Student ID (學號): ").strip()
    password = settings.password or getpass.getpass("LDAP password (not stored): ")
    client = SisClient(settings)
    try:
        session = await client.login(student_id, password)
    except (AuthError, SisError) as exc:
        print(f"Login failed: {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"Login failed: could not reach the school server ({exc}). Try `fju-sis-mcp tls-check`.", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    print(
        json.dumps({"signed_in": True, **session.summary(), "saved_to": str(settings.store.path)}, ensure_ascii=False)
    )
    return 0


def _status() -> int:
    settings = settings_from_env()
    session = settings.store.load()
    out = {"session_file": str(settings.store.path), "credentials_configured": settings.credentials_configured}
    out.update(session.summary() if session else {"signed_in": False})
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _tls_check() -> int:
    settings = settings_from_env()
    ok = True
    for base in (settings.api_base, settings.leave_api_base):
        host = httpx.URL(base).host
        try:
            report = tls.repair_chain(host).as_dict()
        except OSError as exc:
            report = {"host": host, "verified_after": False, "error": f"could not connect: {exc}"}
        ok = ok and bool(report.get("verified_after"))
        print(json.dumps(report, ensure_ascii=False))
    return 0 if ok else 1


def _startup_sign_in_note() -> str | None:
    """One line on stderr at startup when the server can't act as the student yet."""
    settings = settings_from_env()
    if settings.credentials_configured:
        return None
    session = settings.store.load()
    if session is None:
        return (
            f"fju-sis: no saved sign-in at {settings.store.path} and no FJU_STUDENT_ID/FJU_PASSWORD set; "
            "only the public course search will work until you run `fju-sis-mcp login`."
        )
    if session.is_expired(skew=0) and not session.refresh_token:
        return f"fju-sis: the saved sign-in at {settings.store.path} has expired; run `fju-sis-mcp login` again."
    return None


def _serve(args: argparse.Namespace) -> int:
    note = _startup_sign_in_note()
    if note:
        print(note, file=sys.stderr)
    allowed = [h.strip() for h in (env("FJU_MCP_ALLOWED_HOSTS") or "").split(",") if h.strip()]
    if args.transport not in ("http", "stdio"):
        print(f"Unknown transport {args.transport!r}; use http or stdio.", file=sys.stderr)
        return 2
    if args.transport == "stdio":
        build_server().run("stdio")
        return 0

    secret = env("FJU_MCP_HTTP_TOKEN") or ""
    if not secret and env("FJU_MCP_ALLOW_NO_AUTH") != "1":
        print(
            "Refusing to serve HTTP without FJU_MCP_HTTP_TOKEN: this server returns grades and other "
            "personal records. Set the token, or FJU_MCP_ALLOW_NO_AUTH=1 if something in front of it "
            "already does authentication.",
            file=sys.stderr,
        )
        return 2
    import uvicorn

    mcp = build_server(host=args.host, allowed_hosts=allowed or None)
    app = mcp.streamable_http_app()
    if secret:
        app = BearerGate(app, secret)
    print(f"fju-sis MCP listening on http://{args.host}:{args.port}/mcp", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", proxy_headers=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = argparse.ArgumentParser(prog="fju-sis-mcp", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_login = sub.add_parser("login", help="Sign in with the LDAP account and save tokens (not the password)")
    p_login.add_argument("--student-id")
    sub.add_parser("status", help="Show the saved session, without tokens")
    sub.add_parser("logout", help="Delete the saved session")
    sub.add_parser("tls-check", help="Check the school servers' certificates and fetch missing intermediates")
    p_serve = sub.add_parser("serve", help="Run the MCP server")
    p_serve.add_argument(
        "--transport",
        choices=["http", "stdio"],
        default=env("FJU_MCP_TRANSPORT", "http"),
        help="http (default, Streamable HTTP at /mcp) or stdio",
    )
    p_serve.add_argument("--host", default=env("FJU_MCP_HOST", "127.0.0.1"))
    p_serve.add_argument("--port", type=int, default=int(env("FJU_MCP_PORT", "8000")))
    args = parser.parse_args(argv)

    if args.cmd == "login":
        return asyncio.run(_login(args.student_id))
    if args.cmd == "status":
        return _status()
    if args.cmd == "tls-check":
        return _tls_check()
    if args.cmd == "logout":
        settings_from_env().store.clear()
        print("Saved session deleted.")
        return 0
    return _serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
