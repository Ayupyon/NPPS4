"""Read GitHub repository snapshots and publish atomic file changes."""

import asyncio
import base64
import contextlib
import json
import os
import re
import urllib.parse

import fastapi
import httpx

from ..config import config

from typing import Any

_COMMIT_LOCK = asyncio.Lock()


def validate_path(path: str) -> str:
    """Require a portable, relative Git tree path."""
    if ".." in path or re.search(r"[\\:\x00-\x1f\x7f]", path) or any(part in ("", ".") for part in path.split("/")):
        raise ValueError(f"Unsafe repository path {path!r}")
    return path


@contextlib.contextmanager
def github_errors():
    """Map upstream transport and response failures to API errors."""
    try:
        yield
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        raise fastapi.HTTPException(404 if status == 404 else 502, f"GitHub returned HTTP {status}") from error
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise fastapi.HTTPException(502, "GitHub request failed or returned an invalid response") from error


class GitHubRepository:
    """Client for the configured static assets repository."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        settings = config.get_static_assets_github()
        self.repo = settings.repo
        self.branch = settings.branch
        self.token = os.environ.get(settings.token_env)
        self.transport = transport

    @property
    def configured(self) -> bool:
        return bool(re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo) and self.branch)

    def require_write_access(self) -> None:
        if not self.configured or not self.token:
            raise fastapi.HTTPException(503, "Static assets GitHub repository or write token is not configured")

    def _client(self) -> httpx.AsyncClient:
        if not self.configured:
            raise fastapi.HTTPException(503, "Static assets GitHub repository is not configured")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return httpx.AsyncClient(
            base_url=f"https://api.github.com/repos/{self.repo}/",
            headers=headers,
            timeout=15,
            transport=self.transport,
        )

    @staticmethod
    async def _request(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> Any:
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    async def get_head_commit(self) -> tuple[str, str]:
        """Read the current branch commit and message."""
        async with self._client() as client:
            with github_errors():
                commit = await self._request(client, "GET", f"commits/{urllib.parse.quote(self.branch, safe='')}")
                return commit["sha"], commit["commit"]["message"]

    async def get_file_bytes(self, path: str, ref: str | None = None) -> bytes:
        """Read a raw asset at a branch or immutable commit."""
        url = f"contents/{urllib.parse.quote(validate_path(path))}"
        async with self._client() as client:
            with github_errors():
                response = await client.get(
                    url, params={"ref": ref or self.branch}, headers={"Accept": "application/vnd.github.raw+json"}
                )
                response.raise_for_status()
                return response.content

    async def get_file_json(self, path: str, ref: str | None = None) -> Any:
        """Read JSON from a file at a branch or immutable commit."""
        raw = await self.get_file_bytes(path, ref)
        with github_errors():
            value = json.loads(raw)
            if isinstance(value, dict) and value.get("encoding") == "base64" and "content" in value:
                return json.loads(base64.b64decode(value["content"]))
            return value

    async def list_directory(self, path: str, ref: str | None = None) -> list[dict[str, Any]]:
        """List directory entries at a branch or commit."""
        url = f"contents/{urllib.parse.quote(validate_path(path))}"
        async with self._client() as client:
            with github_errors():
                entries = await self._request(client, "GET", url, params={"ref": ref or self.branch})
                if not isinstance(entries, list):
                    raise TypeError("Expected a GitHub directory")
                return entries

    async def get_commit_tree_sha(self, sha: str) -> str:
        """Resolve an immutable commit to its root tree."""
        async with self._client() as client:
            with github_errors():
                commit = await self._request(client, "GET", f"git/commits/{urllib.parse.quote(sha, safe='')}")
                return commit["tree"]["sha"]

    async def get_tree(self, sha: str, recursive: bool = True) -> list[dict[str, Any]]:
        """Read tree entries, failing if GitHub returns an incomplete tree."""
        async with self._client() as client:
            with github_errors():
                tree = await self._request(
                    client,
                    "GET",
                    f"git/trees/{urllib.parse.quote(sha, safe='')}",
                    params={"recursive": "1"} if recursive else None,
                )
                if tree.get("truncated"):
                    raise fastapi.HTTPException(502, "GitHub returned a truncated repository tree")
                return tree["tree"]

    async def get_latest_workflow_run(self) -> dict[str, Any] | None:
        """Return the most recent Actions run for the configured branch."""
        async with self._client() as client:
            with github_errors():
                runs = await self._request(client, "GET", "actions/runs", params={"branch": self.branch, "per_page": 1})
                return next(iter(runs["workflow_runs"]), None)

    async def atomic_commit(
        self, base_commit_sha: str, message: str, upserts: dict[str, bytes], deletes: list[str]
    ) -> str:
        """Publish all changes in one non-forced branch update."""
        for path in (*upserts, *deletes):
            validate_path(path)
        if set(upserts).intersection(deletes):
            raise ValueError("A path cannot be uploaded and deleted in the same commit")
        self.require_write_access()
        branch = urllib.parse.quote(self.branch, safe="/")
        async with _COMMIT_LOCK, self._client() as client:
            with github_errors():
                head = await self._request(client, "GET", f"git/ref/heads/{branch}")
                if head["object"]["sha"] != base_commit_sha:
                    raise fastapi.HTTPException(409, "GitHub branch HEAD moved. Reload and retry.")
                parent = await self._request(client, "GET", f"git/commits/{base_commit_sha}")
                entries = []
                for path, content in upserts.items():
                    blob = await self._request(
                        client,
                        "POST",
                        "git/blobs",
                        json={"encoding": "base64", "content": base64.b64encode(content).decode("ascii")},
                    )
                    entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
                entries.extend({"path": path, "sha": None} for path in dict.fromkeys(deletes))
                tree = await self._request(
                    client, "POST", "git/trees", json={"base_tree": parent["tree"]["sha"], "tree": entries}
                )
                commit = await self._request(
                    client,
                    "POST",
                    "git/commits",
                    json={"message": message, "tree": tree["sha"], "parents": [base_commit_sha]},
                )
                sha = commit["sha"]
                try:
                    await self._request(client, "PATCH", f"git/refs/heads/{branch}", json={"sha": sha, "force": False})
                except httpx.HTTPStatusError as error:
                    if error.response.status_code == 422:
                        raise fastapi.HTTPException(
                            409, "GitHub rejected the branch update. Reload and retry."
                        ) from error
                    raise
                return sha
