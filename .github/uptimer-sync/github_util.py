"""Git and GitHub operations shared by the project workflows."""

import io
import json
import os
import re
import subprocess
import zipfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def report(message):
    print(message, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(message + "\n\n")


def request(path, token=None, *, method="GET", body=None, optional=False, binary=False):
    req = Request(
        "https://api.github.com" + path,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        },
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
    )
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urlopen(req, timeout=60) as response:
            if binary:
                return response.read()
            return json.load(response)
    except HTTPError as error:
        if optional and error.code == 404:
            return None
        raise RuntimeError(f"GitHub returned HTTP {error.code} for {method} {path}") from None
    except (TimeoutError, URLError) as error:
        detail = error.reason if isinstance(error, URLError) else "timeout"
        raise RuntimeError(f"GitHub connection failed for {method} {path}: {detail}") from None


def git(directory, *args, token=None, allow_status_one=False, env=None):
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    command = ["git", "-C", directory]
    if token:
        environment["GH_TOKEN"] = token
        command += ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    result = subprocess.run(
        [*command, *args], env=environment, capture_output=True, text=True, errors="replace", timeout=300
    )
    if allow_status_one and result.returncode == 1:
        return None
    if result.returncode:
        # Git HTTP errors can echo user credential configuration. Keep CI output to the operation.
        raise RuntimeError(f"Git {args[0]} failed (exit {result.returncode}).")
    return result.stdout.strip()


def ancestor(directory, older, newer):
    return git(directory, "merge-base", "--is-ancestor", older, newer, allow_status_one=True) is not None


def worker_version_from_run_logs(data, worker):
    uploaded = re.compile(rb"\b(?:Uploaded|Deployed) " + re.escape(worker.encode()) + rb"\s")
    version = re.compile(rb"Current Version ID:\s*([0-9a-fA-F-]{36})")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if name.endswith(".txt"):
                log = archive.read(name)
                match = version.search(log)
                if match and uploaded.search(log):
                    return match[1].decode()
    raise RuntimeError("The workflow logs did not identify a deployment to the enrolled Worker.")
