# fju-mcp-servers

MCP servers for Fu Jen Catholic University student services, so an assistant can read your school data for you.

| Server | Service | Status |
|---|---|---|
| `fju-sis-mcp` | Student Information Platform (sis.fju.edu.tw): grades, ranks, registration, transcripts, enrollment certificates, course search, leave records | 0.1.0, built offline, **not yet checked against the live API** |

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
The password is never written to disk. The server refreshes the token on its own; if the refresh token
expires, run `login` again, or set `FJU_STUDENT_ID` and `FJU_PASSWORD_FILE` to let it re-login by itself.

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

Toolset `public` (no sign-in needed, if the school allows guest search): `server_info`, `search_courses`,
`search_general_ed_courses`.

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
