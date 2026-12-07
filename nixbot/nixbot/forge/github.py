"""GitHub App auth and discovery. App JWTs are signed via openssl
with the operator-supplied private key. Short-lived installation
tokens are minted per installation and reused only while they have
TOKEN_MIN_LIFETIME left. Private-repo fetches get per-fetch credentials through the
gitrepo CredentialsProvider interface (netrc with x-access-token)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from nixbot.gitrepo import FetchCredentials, netrc_file

from .base import DiscoveredRepo, ForgeError, paginate_link, paginate_link_pages
from .retry import make_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"

# Installation tokens last 60 minutes. A cached token is handed out only
# with at least this much left, so a git command (fetch, or a merge with
# lazy promisor fetches) started with it does not outlive it.
TOKEN_MIN_LIFETIME = timedelta(minutes=15)
TOKEN_DEFAULT_LIFETIME = timedelta(minutes=60)


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


async def generate_app_jwt(
    app_id: int, private_key_file: Path, lifetime: timedelta = timedelta(minutes=10)
) -> tuple[str, datetime]:
    """RS256-signed GitHub App JWT, signed via openssl (port of
    github/jwt_token.py)."""
    now = datetime.now(tz=UTC)
    iat = now - timedelta(seconds=60)
    exp = iat + lifetime
    payload = {
        "iat": int(iat.timestamp()),
        "exp": int(exp.timestamp()),
        "iss": str(app_id),
    }
    header = {"alg": "RS256", "typ": "JWT"}
    signing_input = (
        f"{_base64url(json.dumps(header).encode())}."
        f"{_base64url(json.dumps(payload).encode())}"
    )
    proc = await asyncio.create_subprocess_exec(
        "openssl",
        "dgst",
        "-binary",
        "-sha256",
        "-sign",
        str(private_key_file),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=os.environ.get("CREDENTIALS_DIRECTORY"),
    )
    stdout, stderr = await proc.communicate(signing_input.encode())
    if proc.returncode != 0:
        msg = f"failed to sign GitHub App JWT: {stderr.decode(errors='replace')}"
        raise ForgeError(msg)
    return f"{signing_input}.{_base64url(stdout)}", exp


@dataclass
class _CachedToken:
    token: str
    expires: datetime


def _fresh(cached: _CachedToken) -> bool:
    return cached.expires - datetime.now(tz=UTC) >= TOKEN_MIN_LIFETIME


def _token_expiry(expires_at: str | None, requested_at: datetime) -> datetime:
    """GitHub's `expires_at`, or the documented lifetime counted from
    before the request when it is missing or unparsable."""
    if expires_at:
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(expires_at)
    return requested_at + TOKEN_DEFAULT_LIFETIME


class GitHubAppClient:
    """GitHub App API client with per-installation token cache."""

    def __init__(
        self,
        app_id: int,
        private_key_file: Path,
        http: httpx.AsyncClient | None = None,
        api_url: str = GITHUB_API,
    ) -> None:
        self.app_id = app_id
        self.private_key_file = private_key_file
        self.api_url = api_url
        self.http = http or make_client()
        self._jwt: _CachedToken | None = None
        # Keyed by (installation id, repo scope); None = installation-wide.
        self._installation_tokens: dict[
            tuple[int, tuple[str, ...] | None], _CachedToken
        ] = {}
        # Per-key mint locks so concurrent misses collapse into one API call.
        self._token_locks: dict[tuple[int, tuple[str, ...] | None], asyncio.Lock] = {}
        # owner/repo (lowercase) -> installation id. Filled by discovery.
        self.repo_installations: dict[str, int] = {}

    async def _app_jwt(self) -> str:
        if self._jwt is None or self._jwt.expires - datetime.now(tz=UTC) < timedelta(
            minutes=2
        ):
            token, expires = await generate_app_jwt(self.app_id, self.private_key_file)
            self._jwt = _CachedToken(token, expires)
        return self._jwt.token

    async def installation_token(
        self, installation_id: int, repositories: tuple[str, ...] | None = None
    ) -> str:
        """Mint (or reuse) an installation token. `repositories` limits
        the token to those repo names. Pass it for any token that can
        leak into PR-controlled paths (e.g. fetch credentials)."""
        cache_key = (installation_id, repositories)
        cached = self._installation_tokens.get(cache_key)
        if cached is not None and _fresh(cached):
            return cached.token
        lock = self._token_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            # Re-check: another waiter may have minted while we blocked.
            cached = self._installation_tokens.get(cache_key)
            if cached is not None and _fresh(cached):
                return cached.token
            return await self._mint_installation_token(
                cache_key, installation_id, repositories
            )

    async def _mint_installation_token(
        self,
        cache_key: tuple[int, tuple[str, ...] | None],
        installation_id: int,
        repositories: tuple[str, ...] | None,
    ) -> str:
        requested_at = datetime.now(tz=UTC)
        response = await self.http.post(
            f"{self.api_url}/app/installations/{installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {await self._app_jwt()}"},
            json={"repositories": list(repositories)} if repositories else None,
        )
        if response.status_code >= 400:  # noqa: PLR2004
            msg = f"failed to mint installation token: {response.status_code} {response.text}"
            raise ForgeError(msg, status_code=response.status_code)
        body = response.json()
        token = body["token"]
        self._installation_tokens[cache_key] = _CachedToken(
            token, _token_expiry(body.get("expires_at"), requested_at)
        )
        return token

    async def paginated(
        self, url: str, token: str, subkey: str | None = None
    ) -> list[dict[str, Any]]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        return await paginate_link(self.http, url, headers, "GitHub", subkey=subkey)

    def paginated_pages(
        self, url: str, token: str
    ) -> AsyncIterator[list[dict[str, Any]]]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        return paginate_link_pages(self.http, url, headers, "GitHub")

    async def check_app_webhook(self, base_url: str) -> list[str]:
        """Return problems with the GitHub App's webhook configuration.

        All events arrive via the App-level webhook (no per-repo hooks),
        so a missing URL or event subscription silently disables CI.
        """
        expected = f"{base_url.rstrip('/')}/webhooks/github"
        legacy = f"{base_url.rstrip('/')}/change_hook/github"
        jwt = await self._app_jwt()
        headers = {
            "Authorization": f"Bearer {jwt}",
            "Accept": "application/vnd.github+json",
        }
        problems: list[str] = []
        response = await self.http.get(
            f"{self.api_url}/app/hook/config", headers=headers
        )
        if response.status_code >= 400:  # noqa: PLR2004
            msg = f"failed to fetch app webhook config: {response.status_code} {response.text}"
            raise ForgeError(msg, status_code=response.status_code)
        url = response.json().get("url") or ""
        if url not in (expected, legacy):
            problems.append(
                f"GitHub App webhook URL is {url!r}, expected {expected!r}; "
                "set it in the app settings and mark the webhook Active"
            )
        response = await self.http.get(f"{self.api_url}/app", headers=headers)
        if response.status_code >= 400:  # noqa: PLR2004
            msg = (
                f"failed to fetch app metadata: {response.status_code} {response.text}"
            )
            raise ForgeError(msg, status_code=response.status_code)
        events = set(response.json().get("events") or [])
        problems.extend(
            f"GitHub App is not subscribed to the {required!r} event; "
            "enable it under the app's 'Permissions & events' settings"
            for required in (
                "push",
                "pull_request",
                "check_run",
                "check_suite",
                "issue_comment",
            )
            if required not in events
        )
        return problems

    async def installation_for_repo(self, name: str) -> int | None:
        """Installation id for owner/repo, looked up on demand when
        discovery has not filled the map yet (webhooks are served
        before the initial discovery finishes)."""
        cached = self.repo_installations.get(name.lower())
        if cached is not None:
            return cached
        response = await self.http.get(
            f"{self.api_url}/repos/{name}/installation",
            headers={
                "Authorization": f"Bearer {await self._app_jwt()}",
                "Accept": "application/vnd.github+json",
            },
        )
        if response.status_code >= 400:  # noqa: PLR2004
            logger.warning(
                "no GitHub installation found for repo",
                extra={"repo": name, "status": response.status_code},
            )
            return None
        installation_id = int(response.json()["id"])
        self.repo_installations[name.lower()] = installation_id
        return installation_id

    async def list_installations(self) -> list[int]:
        installations = await self.paginated(
            f"{self.api_url}/app/installations?per_page=100", await self._app_jwt()
        )
        return [installation["id"] for installation in installations]

    async def discover_repos(self) -> list[DiscoveredRepo]:
        repos: list[DiscoveredRepo] = []
        for installation_id in await self.list_installations():
            try:
                repos.extend(await self._discover_installation(installation_id))
            except (ForgeError, httpx.HTTPError):
                # e.g. suspended installation. Keep discovering the rest.
                logger.exception(
                    "repo discovery failed for installation %s", installation_id
                )
        return repos

    async def _discover_installation(
        self, installation_id: int
    ) -> list[DiscoveredRepo]:
        repos: list[DiscoveredRepo] = []
        token = await self.installation_token(installation_id)
        for repo in await self.paginated(
            f"{self.api_url}/installation/repositories?per_page=100",
            token,
            subkey="repositories",
        ):
            discovered = DiscoveredRepo(
                forge="github",
                forge_repo_id=str(repo["id"]),
                owner=repo["owner"]["login"],
                repo=repo["name"],
                default_branch=repo.get("default_branch") or "main",
                clone_url=repo["clone_url"],
                private=repo.get("private", False),
                topics=tuple(repo.get("topics", [])),
            )
            repos.append(discovered)
            self.repo_installations[discovered.name.lower()] = installation_id
        return repos


class GitHubFetchCredentialsProvider:
    """Per-fetch short-lived installation tokens for private repos
    (plugs into the gitrepo CredentialsProvider interface)."""

    def __init__(self, client: GitHubAppClient, host: str = "github.com") -> None:
        self.client = client
        self.host = host

    @contextlib.asynccontextmanager
    async def scoped(self, repo_url: str) -> AsyncIterator[FetchCredentials]:
        name = _repo_name_from_url(repo_url)
        installation_id = (
            None if name is None else await self.client.installation_for_repo(name)
        )
        if name is None or installation_id is None:
            yield FetchCredentials()
            return
        # Fetch credentials reach PR-controlled paths (submodule
        # fetches), so the token must not cover the whole installation.
        repo_name = name.split("/")[-1]
        token = await self.client.installation_token(
            installation_id, repositories=(repo_name,)
        )
        # GitHub Enterprise: match the host git actually fetches from.
        host = urlparse(repo_url).hostname or self.host
        with netrc_file(_netrc_entry(host, token)) as netrc:
            credentials = FetchCredentials(
                netrc_file=netrc, token=token, repo_scoped=True
            )

            async def refresh() -> None:
                # Cheap while the cached token has TOKEN_MIN_LIFETIME
                # left. Rewritten in place, not replaced: eval sandboxes
                # bind-mount this file and git's HOME symlinks to it.
                fresh = await self.client.installation_token(
                    installation_id, repositories=(repo_name,)
                )
                if fresh != credentials.token:
                    netrc.write_text(_netrc_entry(host, fresh))
                    credentials.token = fresh

            credentials.refresh = refresh
            yield credentials


def _netrc_entry(host: str, token: str) -> str:
    return f"machine {host} login x-access-token password {token}\n"


def _repo_name_from_url(repo_url: str) -> str | None:
    # https://github.com/owner/repo(.git)
    parts = repo_url.rstrip("/").removesuffix(".git").split("/")
    if len(parts) < 2:  # noqa: PLR2004
        return None
    return f"{parts[-2]}/{parts[-1]}"
