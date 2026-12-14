# fju-mcp-servers

MCP servers for Fu Jen Catholic University student services, so an assistant can read your school data for you.

| Server | Service | Status |
|---|---|---|
| `fju-sis-mcp` | Student Information Platform (sis.fju.edu.tw): grades, ranks, registration, transcripts, enrollment certificates, course search, leave records | 0.1.0, read tools checked against the live site on 2026-12-14 |

Planned next: library account (loans, holds, renewals), school news and academic calendar.

## fju-sis-mcp

Read-only by design. It can look at your leave records but has **no tool to submit a leave request**, and the
`raw_api` escape hatch refuses the final-submit and account endpoints even when writes are switched on.

### Install

```bash
uv sync
```

### Settings file

Every command reads a `.env` file from the current folder (or the nearest parent folder), so the token
and other settings can live there instead of in your shell:

```bash
cp .env.example .env && chmod 600 .env
# then set at least FJU_MCP_HTTP_TOKEN, e.g. to the output of: openssl rand -hex 32
```

Real environment variables win over `.env`, and an empty line like `FJU_MCP_PORT=` means "use the default".
`FJU_ENV_FILE=/path/to/file` points it at a different file. It warns if a `.env` holding a password or
token is readable by other users.

### Sign in once

```bash
uv run fju-sis-mcp login            # asks for student ID and password (password is not echoed)
uv run fju-sis-mcp status           # who is signed in and when the token expires
uv run fju-sis-mcp logout
```

Only the access and refresh tokens are saved, to `~/.config/fju-mcp/sis-session.json` (file mode 0600).
The password is never written to disk by `login`. The server refreshes the token on its own, but the
platform can refuse a refresh (for example after a long gap), and then every student tool answers
"not signed in" until you run `login` again.

### Stay signed in across restarts and long gaps

To have the server sign in again by itself, put your credentials in the server's `.env`:

```bash
cp .env.example .env && chmod 600 .env
# then set FJU_STUDENT_ID and FJU_PASSWORD in .env
# (or FJU_PASSWORD_FILE=/path/to/a/chmod-600/file holding just the password)
```

`credentials_configured: true` in `server_info` or `fju-sis-mcp status` confirms it was picked up. The
`.env` must sit in the folder you start the server from (or a parent of it), or be named with `FJU_ENV_FILE`.

If a tool still says you aren't signed in, `auth_status` shows the session file it looked at, whether that
file exists, and the last refresh or re-login error. `serve` also prints a one-line warning at startup
when it has neither a saved sign-in nor credentials.

### Run

HTTP is the default. It serves Streamable HTTP at `/mcp` and refuses to start without a token,
because it returns grades and other personal records:

```bash
uv run fju-sis-mcp serve                     # http://127.0.0.1:8000/mcp, token from .env
uv run fju-sis-mcp serve --host 0.0.0.0 --port 8000
```

Clients send `Authorization: Bearer <token>` (or `?key=<token>` for clients that can only set a URL).
Add it to Claude Code with:

```bash
claude mcp add --transport http fju-sis http://127.0.0.1:8000/mcp --header "Authorization: Bearer $FJU_MCP_HTTP_TOKEN"
```

When it sits behind a reverse proxy on another hostname, set `FJU_MCP_ALLOWED_HOSTS=sis-mcp.example.com`
and put TLS in front. `FJU_MCP_HOST`, `FJU_MCP_PORT` and `FJU_MCP_TRANSPORT` set the same defaults from the
environment.

stdio is still there for clients that launch the server themselves:

```json
{
  "mcpServers": {
    "fju-sis": {
      "command": "uv",
      "args": ["--directory", "/path/to/fju-mcp-servers", "run", "fju-sis-mcp", "serve", "--transport", "stdio"]
    }
  }
}
```

### Tools

Toolset `public` (no sign-in needed): `server_info`, `search_courses`, `search_general_ed_courses`,
`list_general_ed_subgroups`.

`search_general_ed_courses` takes a 通識領域 code: `NT` 自然與科技, `PT` 人文藝術, `ST` 社會科學,
`DT` 永續素養 (the Chinese name works too). Optional: `sub_group` (a 學群 code such as `PTA8`, from
`list_general_ed_subgroups`), `division` (開課部別 `D` 日間部 by default, `C` 進修部, `G` 研究所, `T` 二年制)
and `open_only` (開放選課條 only). An unknown area code is refused, because the platform would otherwise
ignore it and return every course.

`registration_status` returns `registered` (true, false or null) and `status_text`. The registration page
only answers during its query window; outside it, the answer comes from the enrollment record for the
same term, and `source` says which one was used.

Toolset `student` (default) adds: `auth_status`, `get_student_profile`, `list_grades`, `semester_ranks`,
`registration_status`, `list_transcripts`, `get_transcript`, `list_enrollment_cert_terms`,
`get_enrollment_cert`, `list_leave_types`, `list_class_periods`, `list_leave_records`, `leave_stats`, `raw_api`.

PDF tools return extracted text by default, or base64 in 512 KB chunks with `mode="base64"`.

Personal fields (national ID, birthday, address, phone, tokens and similar) are redacted from every tool
result, and results are capped at 60k characters.

### Settings

See `.env.example`. Main ones: `FJU_SIS_TOOLSET`, `FJU_SIS_LANG` (`zh` or `en`), `FJU_SIS_SESSION_FILE`,
`FJU_SIS_RAW_WRITES`.

### Certificate errors

If `login` failed with `CERTIFICATE_VERIFY_FAILED ... unable to get local issuer certificate`, the school
server is sending an incomplete certificate chain. Browsers fill the gap on their own; Python does not.
The client now does what the browser does: it downloads the missing intermediate certificate from the
address named in the server's certificate, caches it in `~/.config/fju-mcp/ca-cache/`, and retries.
Verification stays on, and the chain must still end at a trusted root.

```bash
uv run fju-sis-mcp tls-check     # shows what it fetched, or what is still missing
```

If the chain ends at a root that is not trusted here, put that root certificate in a PEM file and set
`FJU_CA_BUNDLE=/path/to/root.pem`. Do not turn off verification: these requests carry your password and tokens.

### What is not verified yet

The endpoint paths come from the browser check and public notes in `docs/sis-api.md`. Before relying on it,
sign in once and run `auth_status`, `list_grades` and `search_courses`. Field names in responses may need
small fixes after that first live run.

## Development

```bash
uv run pytest
uv run ruff check && uv run ruff format --check
```
