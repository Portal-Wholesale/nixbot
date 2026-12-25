"""Personal API tokens.

Tokens are generated in the UI after login, shown exactly once, and
stored only as SHA-256 hashes. Optional expiry. Revocation deletes the
row and takes effect immediately. Expired rows are pruned
opportunistically. A valid token authenticates as its owner. Its
scope decides what it may do: a "control" token (the default, and every
token created before scopes existed) acts for its owner on reads and
control alike; a "read" token is refused by every state-changing
request (WebContext.refuse_read_only_writes), whatever its owner may do.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, cast

from .auth import User
from .db_gen import tokens as q

if TYPE_CHECKING:
    import asyncpg

TOKEN_PREFIX = "bnix_"  # noqa: S105

TokenScope = Literal["read", "control"]
TOKEN_SCOPES: tuple[TokenScope, ...] = ("read", "control")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class TokenInfo:
    id: int
    name: str
    created_at: datetime
    expires_at: datetime | None
    scope: TokenScope


@dataclass(frozen=True)
class AuthenticatedToken:
    user: User
    scope: TokenScope


class ApiTokenStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def create(
        self,
        user: User,
        name: str,
        expires_at: datetime | None = None,
        scope: TokenScope = "control",
    ) -> str:
        """Returns the plaintext token — the only time it is visible."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        await q.create_api_token(
            self.pool,
            user_qualified=user.qualified,
            name=name,
            token_hash=_hash(token),
            expires_at=expires_at,
            groups=list(user.groups),
            scope=scope,
        )
        return token

    async def authenticate(self, token: str) -> AuthenticatedToken | None:
        if not token.startswith(TOKEN_PREFIX):
            return None
        # No constant-time comparison needed: the row is looked up BY
        # the hash of the presented token, so a timing side channel
        # could only leak information about hashes the attacker already
        # computed themselves.
        row = await q.api_token_by_hash(self.pool, token_hash=_hash(token))
        if row is None:
            return None
        if row.expires_at is not None and row.expires_at < datetime.now(tz=UTC):
            return None
        provider, _, username = row.user_qualified.rpartition(":")
        return AuthenticatedToken(
            user=User(provider=provider, username=username, groups=tuple(row.groups)),
            scope=cast("TokenScope", row.scope),
        )

    async def list_for(self, user: User) -> list[TokenInfo]:
        rows = await q.api_tokens_for_user(self.pool, user_qualified=user.qualified)
        return [
            TokenInfo(
                id=row.id_,
                name=row.name,
                created_at=row.created_at,
                expires_at=row.expires_at,
                scope=cast("TokenScope", row.scope),
            )
            for row in rows
        ]

    async def revoke(self, user: User, token_id: int) -> bool:
        """Immediate revocation. Only the owner may revoke."""
        result = await q.revoke_api_token(
            self.pool, id_=token_id, user_qualified=user.qualified
        )
        return result is not None
