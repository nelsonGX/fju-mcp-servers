"""Keep a login session on disk, readable only by its owner.

Only tokens and the student ID are stored, never the password.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

NAME_CLAIM = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name"


def jwt_claims(token: str) -> dict[str, Any]:
    """Read a JWT's claims without checking its signature (display only)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return data if isinstance(data, dict) else {}
    except (IndexError, ValueError):
        return {}


@dataclass
class Session:
    student_id: str
    auth_token: str
    refresh_token: str = ""
    saved_at: float = field(default_factory=time.time)

    @property
    def expires_at(self) -> float | None:
        exp = jwt_claims(self.auth_token).get("exp")
        return float(exp) if isinstance(exp, (int, float)) else None

    @property
    def display_name(self) -> str | None:
        claims = jwt_claims(self.auth_token)
        name = claims.get(NAME_CLAIM) or claims.get("name") or claims.get("unique_name")
        return str(name) if name else None

    def is_expired(self, skew: float = 60) -> bool:
        exp = self.expires_at
        return exp is not None and exp - skew <= time.time()

    def summary(self) -> dict[str, Any]:
        """Safe to show: no tokens."""
        exp = self.expires_at
        return {
            "student_id": self.student_id,
            "name": self.display_name,
            "token_expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)) if exp else None,
            "token_expired": self.is_expired(skew=0),
            "has_refresh_token": bool(self.refresh_token),
        }


class TokenStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser()

    def load(self) -> Session | None:
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("auth_token") or not data.get("student_id"):
            return None
        return Session(
            student_id=str(data["student_id"]),
            auth_token=str(data["auth_token"]),
            refresh_token=str(data.get("refresh_token") or ""),
            saved_at=float(data.get("saved_at") or 0),
        )

    def save(self, session: Session) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".session-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(session), fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)
