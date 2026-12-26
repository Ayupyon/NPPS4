"""Fail-closed checks for publishing an image for a newly created version tag."""

import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSION = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")


class GuardError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def event_details(event: dict, env: dict) -> tuple[str, str, str]:
    ref = env.get("GITHUB_REF", "")
    if env.get("GITHUB_EVENT_NAME") != "push" or not ref.startswith("refs/tags/"):
        raise GuardError("Publication requires a tag push")
    tag = ref.removeprefix("refs/tags/")
    if not VERSION.fullmatch(tag) or event.get("ref") != ref or env.get("GITHUB_REF_NAME") != tag:
        raise GuardError("Invalid version tag or inconsistent event ref")
    if event.get("created") is not True or event.get("deleted") is not False or event.get("forced") is not False:
        raise GuardError("Publication requires a new, non-forced tag")
    if event.get("before") != "0" * 40:
        raise GuardError("The tag existed before this push")
    after = event.get("after", "")
    head = event.get("head_commit")
    commit = head.get("id", "") if isinstance(head, dict) else ""
    if (
        not isinstance(after, str)
        or not SHA.fullmatch(after)
        or not isinstance(commit, str)
        or not SHA.fullmatch(commit)
    ):
        raise GuardError("Missing tag object or commit SHA")
    if env.get("GITHUB_SHA") not in (after, commit):
        raise GuardError("Workflow SHA does not match the tag push")
    return tag, after, commit


def request_with_headers(url: str, headers: dict, method: str = "GET") -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, data=b"" if method == "POST" else None, headers=headers, method=method)
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=30) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, error.read(), dict(error.headers)
    except (OSError, ValueError) as error:
        raise GuardError("A remote verification request failed") from error


def request(url: str, headers: dict, method: str = "GET") -> tuple[int, bytes]:
    status, body, _ = request_with_headers(url, headers, method)
    return status, body


def json_request(url: str, headers: dict) -> dict:
    status, body = request(url, headers)
    if status != 200:
        raise GuardError(f"Remote verification returned HTTP {status}")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise GuardError("Remote verification returned invalid JSON") from error
    if not isinstance(data, dict):
        raise GuardError("Remote verification returned an invalid object")
    return data


def check_tag(repo: str, tag: str, after: str, commit: str, token: str) -> None:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    root = f"https://api.github.com/repos/{repo}"
    ref = json_request(f"{root}/git/ref/tags/{tag}", headers)
    obj = ref.get("object")
    if not isinstance(obj, dict) or obj.get("sha") != after:
        raise GuardError("The version tag was moved or no longer exists")
    for _ in range(8):
        kind, sha = obj.get("type"), obj.get("sha")
        if kind == "commit" and sha == commit:
            return
        if kind != "tag" or not isinstance(sha, str) or not SHA.fullmatch(sha):
            break
        obj = json_request(f"{root}/git/tags/{sha}", headers).get("object")
        if not isinstance(obj, dict):
            break
    raise GuardError("The version tag does not resolve to the verified commit")


def check_registry(repo: str, tag: str, actor: str, token: str) -> None:
    image = repo.lower()
    credentials = base64.b64encode(f"{actor}:{token}".encode()).decode()
    query = urllib.parse.urlencode({"service": "ghcr.io", "scope": f"repository:{image}:pull,push"})
    auth = json_request(f"https://ghcr.io/token?{query}", {"Authorization": f"Basic {credentials}"})
    registry_token = auth.get("token")
    if not isinstance(registry_token, str) or not registry_token:
        raise GuardError("GHCR did not provide a registry token")
    headers = {"Authorization": f"Bearer {registry_token}"}
    headers["Accept"] = ", ".join(
        (
            "application/vnd.oci.image.index.v1+json",
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.list.v2+json",
            "application/vnd.docker.distribution.manifest.v2+json",
        )
    )
    status, body = request(f"https://ghcr.io/v2/{image}/manifests/{tag}", headers)
    if status == 200:
        raise GuardError("The GHCR version already exists")
    if status != 404:
        raise GuardError(f"Cannot verify whether the GHCR version exists (HTTP {status})")
    try:
        errors = json.loads(body).get("errors")
    except (ValueError, AttributeError, UnicodeDecodeError) as error:
        raise GuardError("GHCR returned an invalid missing-manifest response") from error
    if (
        not isinstance(errors, list)
        or not errors
        or any(
            not isinstance(error, dict) or error.get("code") not in ("NAME_UNKNOWN", "MANIFEST_UNKNOWN")
            for error in errors
        )
    ):
        raise GuardError("GHCR did not confirm that the version is missing")

    upload_url = f"https://ghcr.io/v2/{image}/blobs/uploads/"
    status, _, response_headers = request_with_headers(upload_url, headers, method="POST")
    if status != 202:
        raise GuardError(f"Cannot confirm GHCR push permission (HTTP {status})")
    location = next((value for name, value in response_headers.items() if name.lower() == "location"), "")
    resolved = urllib.parse.urljoin(upload_url, location)
    parsed = urllib.parse.urlsplit(resolved)
    prefixes = (f"/v2/{image}/blobs/uploads/", f"/v2/{image}/blobs/upload/")
    valid_path = any(parsed.path.startswith(prefix) and len(parsed.path) > len(prefix) for prefix in prefixes)
    if parsed.scheme != "https" or parsed.netloc != "ghcr.io" or not valid_path or parsed.fragment:
        raise GuardError("GHCR returned an unsafe upload session location")
    status, _ = request(resolved, headers, method="DELETE")
    if status not in (202, 204):
        raise GuardError(f"Cannot cancel the GHCR upload permission probe (HTTP {status})")


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in ("tag", "publish"):
        raise GuardError("Expected tag or publish check")
    env = os.environ
    repo, token = env.get("GITHUB_REPOSITORY", ""), env.get("GH_TOKEN", "")
    if not REPOSITORY.fullmatch(repo) or not token:
        raise GuardError("Missing or invalid repository credentials")
    with pathlib.Path(env["GITHUB_EVENT_PATH"]).open(encoding="utf-8") as stream:
        event = json.load(stream)
    tag, after, commit = event_details(event, env)
    checked_out = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if checked_out != commit:
        raise GuardError("Checked-out commit does not match the tag push")
    check_tag(repo, tag, after, commit, token)
    if sys.argv[1] == "publish":
        actor = env.get("GITHUB_ACTOR", "")
        if not actor:
            raise GuardError("Missing registry actor")
        check_registry(repo, tag, actor, token)
    print(f"Release checks passed for {tag}")


if __name__ == "__main__":
    try:
        main()
    except (GuardError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"Release check failed: {error}", file=sys.stderr)
        sys.exit(1)
