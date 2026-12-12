"""Fetch one reviewed, CI-verified n8n ingress source into staging custody."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


REPO = "Publimage/trainingpeaks-mcp"
BRANCH = "ops/ironman-prefect-staging-access"
CI_WORKFLOW_ID = 385407236
INSTALLATION_ID = 189678026
SOURCE_PATH = "deploy/prefect_staging_n8n_ingress.py"
CONFIG = Path("/etc/ironman-release/n8n-readback/intake.json")
MAX_SOURCE = 128 * 1024
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def protected_file(path):
    for entry in (path, *path.parents):
        mode = entry.lstat()
        require(mode.st_uid == 0 and not stat.S_ISLNK(mode.st_mode)
                and not mode.st_mode & 0o022, "Untrusted release configuration path")
    meta = path.lstat()
    require(stat.S_ISREG(meta.st_mode) and not meta.st_mode & 0o077
            and 0 < meta.st_size <= 16384, "Unsafe release configuration file")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_api(token, endpoint, *, method="GET", body=None):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(
        "https://api.github.com" + endpoint, method=method,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                 "User-Agent": "ironman-prefect-staging-release"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    with opener.open(request, timeout=8) as response:
        payload = response.read(2_000_001)
    require(len(payload) <= 2_000_000, "GitHub response exceeds the release limit")
    return json.loads(payload) if payload else None


def jwt_for_app(app_id, encrypted_key):
    protected_file(encrypted_key)
    now = int(time.time())

    def segment(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    message = b".".join(segment(json.dumps(obj).encode()) for obj in (
        {"alg": "RS256", "typ": "JWT"},
        {"iat": now - 60, "exp": now + 240, "iss": app_id},
    ))
    key = subprocess.run(
        ["/usr/bin/systemd-creds", "--name=github-app.pem", "decrypt", str(encrypted_key), "-"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8,
    ).stdout
    with os.fdopen(os.memfd_create("github-release-key", os.MFD_CLOEXEC), "wb") as file:
        file.write(key)
        file.flush()
        os.lseek(file.fileno(), 0, os.SEEK_SET)
        signed = subprocess.run(
            ["/usr/bin/openssl", "dgst", "-sha256", "-sign", f"/proc/self/fd/{file.fileno()}"],
            input=message, pass_fds=(file.fileno(),), check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8,
        ).stdout
    return (message + b"." + segment(signed)).decode("ascii")


def verified_source(api, pr, head_sha, target_sha):
    require(type(pr) is int and pr > 0 and COMMIT.fullmatch(head_sha)
            and DIGEST.fullmatch(target_sha), "Invalid artifact identity")
    prefix = f"/repos/{REPO}"
    pull = api(f"{prefix}/pulls/{pr}")
    head, base = pull["head"], pull["base"]
    merged = pull["merge_commit_sha"]
    require(pull["merged"] is True and base["ref"] == BRANCH
            and base["repo"]["full_name"] == REPO and head["repo"]["full_name"] == REPO
            and head["sha"] == head_sha and bool(COMMIT.fullmatch(merged or "")),
            "Pull request is outside the merged staging release scope")
    compare = api(f"{prefix}/compare/{merged}...{quote(BRANCH, safe='')}")
    require(compare["status"] in ("ahead", "identical")
            and compare["merge_base_commit"]["sha"] == merged,
            "Approved merge is absent from the current staging branch")

    query = urlencode({"head_sha": head_sha, "per_page": 30})
    runs = api(f"{prefix}/actions/workflows/{CI_WORKFLOW_ID}/runs?{query}")["workflow_runs"]
    matching = [run for run in runs if run["head_sha"] == head_sha
                and run["workflow_id"] == CI_WORKFLOW_ID
                and run["event"] in ("push", "pull_request")]
    latest = max(matching, key=lambda run: run["run_number"], default=None)
    require(latest is not None and latest["status"] == "completed"
            and latest["conclusion"] == "success", "Exact source revision has no passing CI")

    def read_at(commit):
        blob = api(f"{prefix}/contents/{SOURCE_PATH}?ref={commit}")
        require(blob["type"] == "file" and blob["path"] == SOURCE_PATH
                and blob["encoding"] == "base64" and 0 < blob["size"] <= MAX_SOURCE,
                "Invalid listener artifact")
        data = base64.b64decode("".join(blob["content"].splitlines()), validate=True)
        require(len(data) == blob["size"] and hashlib.sha256(data).hexdigest() == target_sha,
                "Listener bytes do not match approved SHA-256")
        return data

    source = read_at(head_sha)
    require(source == read_at(merged), "Source differs from the merged artifact")
    compile(source, SOURCE_PATH, "exec")
    return source, latest["id"]


def download_approved_source(pr, head_sha, target_sha):
    protected_file(CONFIG)
    config = json.loads(CONFIG.read_bytes())
    require(set(config) == {"app_id", "encrypted_key"}
            and isinstance(config["app_id"], str)
            and bool(re.fullmatch(r"[A-Za-z0-9_]{1,50}", config["app_id"])),
            "Invalid intake configuration")
    key_path = Path(config["encrypted_key"])
    require(key_path.is_absolute() and ".." not in key_path.parts
            and key_path.parent == CONFIG.parent.parent, "Key must remain in staging custody")
    auth = jwt_for_app(config["app_id"], key_path)
    token_response = github_api(
        auth, f"/app/installations/{INSTALLATION_ID}/access_tokens", method="POST",
        body={"repositories": [REPO.split("/")[-1]],
              "permissions": {"actions": "read", "contents": "read", "pull_requests": "read"}},
    )
    token = token_response["token"]
    try:
        return verified_source(lambda endpoint: github_api(token, endpoint), pr, head_sha, target_sha)
    finally:
        github_api(token, "/installation/token", method="DELETE")
