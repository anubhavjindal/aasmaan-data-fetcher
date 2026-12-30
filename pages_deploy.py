#!/usr/bin/env python3
"""Deploy a static directory to Cloudflare Pages via Direct Upload.

Implements the same REST flow as `wrangler pages deploy`:
  1. resolve the account id
  2. ensure the Pages project exists (create if missing)
  3. fetch a short-lived upload JWT
  4. hash every file (wrangler-compatible: blake3 of base64(bytes)+extension,
     hex, 32 chars), ask which hashes are missing, upload the
     missing ones as base64 to /pages/assets/upload
  5. create the deployment with a {"/path": hash} manifest
  6. poll the deployment until it succeeds or fails

Usage:
    pages_deploy.py --directory DIR --project NAME [--commit-message MSG]

Auth: CLOUDFLARE_API_TOKEN environment variable (Pages Edit scope). The upload JWT is a
short-lived token issued by Cloudflare's own API and is only ever sent back
to api.cloudflare.com, exactly as wrangler does.
"""

import argparse
import base64
import json
import mimetypes
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

import blake3

# Owned-infra version: token from environment (GitHub Actions secret).
def add_surrogate_to_request(req, cred=None, allowed_hosts=None):
    tok = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    if not tok:
        raise SystemExit("CLOUDFLARE_API_TOKEN env var is required")
    req.add_header("Authorization", "Bearer " + tok)
def read_json_response(resp):
    return json.loads(resp.read().decode("utf-8"))
def read_response_body(resp):
    return resp.read()

API_BASE = "https://api.cloudflare.com/client/v4"
CRED_NAME = "custom.cloudflare"
ALLOWED_HOSTS = ["api.cloudflare.com"]
MAX_ASSET_SIZE = 25 * 1024 * 1024  # Pages per-file limit


class CloudflareError(RuntimeError):
    pass


def _urlopen_with_retries(req, timeout, attempts=4):
    """urlopen with backoff for transient proxy/tunnel failures."""
    last = None
    for i in range(attempts):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # noqa: BLE001 - transient network errors
            last = exc
            time.sleep(5 * (i + 1))
    raise CloudflareError(f"network error after {attempts} attempts: {last}")


def _api_error(method, path, payload):
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if errors:
        detail = "; ".join(
            str(e.get("message", e)) for e in errors if isinstance(e, dict)
        )
    else:
        detail = json.dumps(payload)[:500]
    return CloudflareError(f"Cloudflare API {method} {path} failed: {detail}")


def api(method, path, body=None, raw_bytes=None, content_type=None, timeout=60):
    """Authenticated request to api.cloudflare.com using the stored credential."""
    data = raw_bytes
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(
        API_BASE + path, data=data, headers=headers, method=method
    )
    add_surrogate_to_request(req, CRED_NAME, allowed_hosts=ALLOWED_HOSTS)
    try:
        resp = _urlopen_with_retries(req, timeout)
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(
                read_response_body(exc).decode("utf-8", "replace")
            )
        except Exception:
            payload = {"errors": [{"message": f"HTTP {exc.code}"}]}
        raise _api_error(method, path, payload) from None
    result = read_json_response(resp)
    if not result.get("success", False):
        raise _api_error(method, path, result)
    return result.get("result")


def jwt_api(method, path, body, jwt, timeout=120):
    """Request to api.cloudflare.com authenticated with a short-lived upload JWT."""
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4" + path,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {jwt}",
        },
        method=method,
    )
    try:
        resp = _urlopen_with_retries(req, timeout)
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(
                read_response_body(exc).decode("utf-8", "replace")
            )
        except Exception:
            payload = {"errors": [{"message": f"HTTP {exc.code}"}]}
        raise _api_error(method, path, payload) from None
    result = read_json_response(resp)
    if isinstance(result, dict) and "success" in result and not result["success"]:
        raise _api_error(method, path, result)
    return result.get("result", result)


def hash_file(path, name):
    """Wrangler-compatible asset hash.

    Matches @cloudflare/deploy-helpers hashFile exactly:
    blake3(base64(file_bytes) + extension), hex digest, first 32 chars.
    Using any other hash (e.g. sha256) makes Pages serve HTTP 500 because
    the manifest references asset keys that don't exist in the asset store.
    """
    with open(path, "rb") as fh:
        raw = fh.read()
    b64 = base64.b64encode(raw).decode("ascii")
    ext = os.path.splitext(name)[1].lstrip(".")
    return blake3.blake3((b64 + ext).encode("ascii")).hexdigest()[:32]


def collect_files(directory):
    files = []
    for root, dirs, names in os.walk(directory):
        # prune ignored dirs in place
        dirs[:] = [
            d
            for d in dirs
            if d not in ("node_modules", ".git", ".wrangler", "functions")
            and not d.startswith("_worker")
        ]
        for name in names:
            # _headers and _redirects are Pages-native: they must be uploaded
            # for Pages to process them (they are not served as static assets).
            if name in ("_routes.json", ".DS_Store"):
                continue
            full = os.path.join(root, name)
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            rel = os.path.relpath(full, directory).replace(os.sep, "/")
            size = os.path.getsize(full)
            if size > MAX_ASSET_SIZE:
                raise CloudflareError(
                    f"{rel} is larger than the 25 MiB Pages file limit"
                )
            file_hash = hash_file(full, name)
            content_type, _ = mimetypes.guess_type(name)
            files.append(
                {
                    "rel": rel,
                    "path": full,
                    "hash": file_hash,
                    "size": size,
                    "content_type": content_type or "application/octet-stream",
                }
            )
    if not files:
        raise CloudflareError(f"no files found under {directory}")
    return files


def get_upload_jwt(account_id, project):
    path = f"/accounts/{account_id}/pages/projects/{project}/upload-token"
    try:
        return api("GET", path)["jwt"]
    except CloudflareError:
        # some API versions expect POST here
        return api("POST", path)["jwt"]


def encode_multipart(fields):
    boundary = "----hatchpages" + secrets.token_hex(8)
    body = b""
    for name, value in fields.items():
        body += f"--{boundary}\r\n".encode("utf-8")
        body += (
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(
                "utf-8"
            )
        )
        body += value.encode("utf-8") + b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def poll_deployment(account_id, project, deployment_id, timeout_s=300):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        dep = api(
            "GET",
            f"/accounts/{account_id}/pages/projects/{project}"
            f"/deployments/{deployment_id}",
        )
        stage = dep.get("latest_stage") or {}
        if stage.get("name") == "deploy" and stage.get("status") in (
            "success",
            "failure",
        ):
            return dep
        time.sleep(5)
    raise CloudflareError("timed out waiting for the deployment to finish")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--commit-message", default="Deploy via Hatch")
    parser.add_argument(
        "--account-id",
        default=os.environ.get("CLOUDFLARE_ACCOUNT_ID") or None,
        help=(
            "Cloudflare account id. Needed when the token is scoped to "
            "Pages-only, because such tokens cannot list /accounts."
        ),
    )
    args = parser.parse_args()

    directory = os.path.abspath(os.path.expanduser(args.directory))
    project = args.project

    if args.account_id:
        account_id = args.account_id
        # light check that the token can see this account's Pages projects
        api(
            "GET",
            f"/accounts/{account_id}/pages/projects?per_page=1",
        )
        print(f"using account {account_id}", file=sys.stderr)
    else:
        accounts = api("GET", "/accounts")
        if not accounts:
            raise CloudflareError("no Cloudflare accounts found for this token")
        account_id = accounts[0]["id"]

    try:
        api("GET", f"/accounts/{account_id}/pages/projects/{project}")
        print(f"using existing Pages project '{project}'", file=sys.stderr)
    except CloudflareError as exc:
        if "8000007" not in str(exc):
            raise
        api(
            "POST",
            f"/accounts/{account_id}/pages/projects",
            {"name": project, "production_branch": "main"},
        )
        print(f"created Pages project '{project}'", file=sys.stderr)

    jwt = get_upload_jwt(account_id, project)

    files = collect_files(directory)
    hashes = [f["hash"] for f in files]
    print(f"{len(files)} file(s), checking which need upload…", file=sys.stderr)
    missing = set(
        jwt_api("POST", "/pages/assets/check-missing", {"hashes": hashes}, jwt)
        or []
    )
    to_upload = [f for f in files if f["hash"] in missing]
    print(f"uploading {len(to_upload)} file(s)…", file=sys.stderr)
    for f in to_upload:
        with open(f["path"], "rb") as fh:
            value = base64.b64encode(fh.read()).decode("ascii")
        jwt_api(
            "POST",
            "/pages/assets/upload",
            [
                {
                    "key": f["hash"],
                    "value": value,
                    "metadata": {"contentType": f["content_type"]},
                    "base64": True,
                }
            ],
            jwt,
            timeout=300,
        )
    try:
        jwt_api(
            "POST", "/pages/assets/upsert-hashes", {"hashes": hashes}, jwt
        )
    except CloudflareError as exc:
        print(f"warning: upsert-hashes failed ({exc})", file=sys.stderr)

    manifest = {"/" + f["rel"]: f["hash"] for f in files}
    fields = {
        "manifest": json.dumps(manifest),
        "commit_message": args.commit_message[:384],
    }
    body, content_type = encode_multipart(fields)
    deployment = api(
        "POST",
        f"/accounts/{account_id}/pages/projects/{project}/deployments",
        raw_bytes=body,
        content_type=content_type,
        timeout=120,
    )
    deployment_id = deployment["id"]
    print(f"deployment {deployment_id} created, waiting…", file=sys.stderr)
    final = poll_deployment(account_id, project, deployment_id)

    aliases = final.get("aliases") or []
    pages_dev = next((a for a in aliases if a.endswith(".pages.dev")), None)
    print(
        json.dumps(
            {
                "project": project,
                "deployment_id": deployment_id,
                "environment": final.get("environment"),
                "url": final.get("url"),
                "pages_dev_alias": pages_dev,
                "status": (final.get("latest_stage") or {}).get("status"),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except CloudflareError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
