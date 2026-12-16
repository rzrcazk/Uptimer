"""Synchronize one published Uptimer release and run its existing deployment Action."""

import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

from github_util import ancestor, git, report, request

ROOT = Path(__file__).resolve().parent
PROJECT = json.loads((ROOT / "project.json").read_text())
UPSTREAM = PROJECT["upstream"]
REPOSITORY = PROJECT["repository"]
BRANCH = PROJECT["releaseBranch"]
WORKFLOW = f"/repos/{REPOSITORY}/actions/workflows/{PROJECT['workflow']}"
STATE_BRANCH = "automation-state"
GITHUB_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
SSH_REPOSITORY = f"ssh://git@ssh.github.com:443/{REPOSITORY}.git"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def latest_release(token=None):
    release = request(f"/repos/{UPSTREAM}/releases/latest", token, optional=True)
    if release is None:
        request(f"/repos/{UPSTREAM}", token)
        return None
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise RuntimeError("The GitHub latest Release is not a published formal release.")
    tag = release["tag_name"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", tag):
        raise RuntimeError("The release tag contains unsupported characters.")
    return tag


def release_revision(directory, tag):
    upstream = f"https://github.com/{UPSTREAM}.git"
    git(directory, "init", "--bare", "--quiet")
    git(
        directory, "fetch", "--quiet", "--no-tags", upstream,
        f"refs/heads/{PROJECT['upstreamBranch']}:refs/heads/upstream",
        f"refs/tags/{tag}:refs/tags/{tag}",
    )
    revision = git(directory, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    if not SHA.fullmatch(revision) or not ancestor(directory, revision, "refs/heads/upstream"):
        raise RuntimeError("The official release is not on the configured upstream branch.")
    return revision


def release_head(token):
    branch = request(f"/repos/{REPOSITORY}/branches/{quote(BRANCH, safe='')}", token, optional=True)
    return branch["commit"]["sha"] if branch else None


def ssh_environment(directory, private_key):
    key = Path(directory) / "deploy-key"
    key.touch(mode=0o600)
    key.write_text(private_key.rstrip() + "\n")
    known_hosts = Path(directory) / "known_hosts"
    known_hosts.write_text(f"[ssh.github.com]:443 {GITHUB_KEY}\n")
    return {
        "GIT_SSH_COMMAND": shlex.join([
            "ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", "ConnectTimeout=15", "-i", str(key),
        ])
    }


def sync_release(directory, revision, token, ssh):
    current = release_head(token)
    if current == revision:
        return
    repository_url = f"https://github.com/{REPOSITORY}.git"
    if current:
        git(directory, "fetch", "--quiet", "--no-tags", repository_url, f"refs/heads/{BRANCH}")
        if not ancestor(directory, current, revision):
            raise RuntimeError("The Uptimer release branch cannot be fast-forwarded.")
    git(directory, "push", "--porcelain", SSH_REPOSITORY, f"{revision}:refs/heads/{BRANCH}", env=ssh)
    if release_head(token) != revision:
        raise RuntimeError("The Uptimer release branch did not settle on the selected commit.")


class State:
    def __init__(self, repository, token):
        if not repository or not token:
            raise RuntimeError("Deployment requires the Uptimer Actions runner and its workflow token.")
        self.path = f"/repos/{repository}/contents/uptimer.json"
        self.token = token
        request(f"/repos/{repository}/branches/{STATE_BRANCH}", token)
        response = request(f"{self.path}?ref={STATE_BRANCH}", token, optional=True)
        self.file_sha = response["sha"] if response else None
        self.data = json.loads(base64.b64decode(response["content"])) if response else {
            "lastVerified": PROJECT["verifiedRevision"],
            "lastApplyRun": PROJECT["verifiedApply"],
            "activeApply": None,
        }

    def save(self):
        data = {
            "branch": STATE_BRANCH,
            "message": "Record Uptimer release state",
            "content": base64.b64encode((json.dumps(self.data, indent=2) + "\n").encode()).decode(),
        }
        if self.file_sha:
            data["sha"] = self.file_sha
        response = request(self.path, self.token, method="PUT", body=data)
        self.file_sha = response["content"]["sha"]


def dispatch(token, action, plan_run=None, plan_hash=None):
    inputs = {"release_action": action, "operation": "upgrade", "deploy_mode": "auto"}
    if action == "apply":
        inputs.update({"plan_run": str(plan_run), "plan_hash": plan_hash})
    response = request(
        f"{WORKFLOW}/dispatches", token, method="POST",
        body={"ref": BRANCH, "inputs": inputs},
    )
    run_id = response.get("workflow_run_id")
    if not isinstance(run_id, int) or run_id < 1:
        raise RuntimeError("GitHub did not return a workflow run ID.")
    report(f"[Uptimer {action.title()} #{run_id}](https://github.com/{REPOSITORY}/actions/runs/{run_id})")
    return run_id


def wait_for_run(token, run_id, revision):
    deadline = time.monotonic() + 65 * 60
    run_path = f"/repos/{REPOSITORY}/actions/runs/{run_id}"
    while time.monotonic() < deadline:
        run = request(run_path, token, optional=True)
        if run:
            if (
                run.get("head_sha") != revision
                or run.get("head_branch") != BRANCH
                or run.get("event") != "workflow_dispatch"
                or run.get("path") != f".github/workflows/{PROJECT['workflow']}"
                or run.get("head_repository", {}).get("full_name") != REPOSITORY
            ):
                raise RuntimeError(f"Unexpected workflow provenance for Uptimer run #{run_id}.")
            if run["status"] == "completed":
                if run["conclusion"] != "success":
                    raise RuntimeError(
                        f"Uptimer run #{run_id} concluded with {run['conclusion']}. "
                        f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
                    )
                return run["run_attempt"]
        time.sleep(20)
    raise RuntimeError(f"Timed out waiting for Uptimer run #{run_id}.")


def artifact(token, run_id, name, *files):
    path = f"/repos/{REPOSITORY}/actions"
    response = request(f"{path}/runs/{run_id}/artifacts?name={quote(name)}", token)
    matches = [
        item for item in response["artifacts"] if item["name"] == name and not item["expired"]
    ]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one current {name} artifact from run #{run_id}.")
    data = request(f"{path}/artifacts/{matches[0]['id']}/zip", token, binary=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return [json.loads(archive.read(file)) for file in files]


def validate_plan(plan, revision):
    configured_target = os.environ.get("UPTIMER_RELEASE_TARGET")
    if not configured_target:
        raise RuntimeError("The enrolled Uptimer production target is unavailable.")
    production = json.loads(configured_target)
    if (
        plan.get("format") != 1
        or plan.get("repository") != REPOSITORY
        or plan.get("sourceSha") != revision
        or not DIGEST.fullmatch(plan.get("hash", ""))
        or plan.get("checks", {}).get("remoteMutations") != 0
    ):
        raise RuntimeError("Uptimer Plan did not match the candidate revision and read-only contract.")
    if plan.get("blockers") != []:
        raise RuntimeError("Uptimer Plan reported blockers. Review the Plan run before proceeding.")
    target = plan["target"]
    if any(target.get(key) != value for key, value in production["target"].items()):
        raise RuntimeError("Uptimer Plan differs from the enrolled production target.")
    pages = plan["before"]["pages"]
    if (
        pages.get("projectId") != production["pagesProjectId"]
        or pages.get("productionBranch") != production["pagesProductionBranch"]
    ):
        raise RuntimeError("The existing Cloudflare Pages project or production branch differs.")
    live_revision = plan["before"]["worker"]["sourceSha"]
    if not SHA.fullmatch(live_revision):
        raise RuntimeError("Uptimer Plan could not identify the live Worker revision.")
    report(f"Pending D1 migrations in the approved workflow: {len(plan['steps']['pendingMigrations'])}.")
    return live_revision


def finish_apply(state, token):
    pending = state.data["activeApply"]
    run_id = pending["runId"]
    if run_id is None:
        raise RuntimeError("An Apply dispatch has an unknown outcome. Reconcile it before retrying.")
    revision = pending["revision"]
    attempt = wait_for_run(token, run_id, revision)
    name = "uptimer-release-receipt" if attempt == 1 else f"uptimer-release-receipt-attempt-{attempt}"
    checkpoint, verification = artifact(
        token, run_id, name, "checkpoint.json", "verification.json"
    )
    if (
        verification.get("passed") is not True
        or checkpoint.get("sourceSha") != revision
        or checkpoint.get("planHash") != pending["planHash"]
        or checkpoint["after"]["worker"].get("sourceSha") != revision
        or checkpoint["after"]["pages"].get("sourceSha") != revision
    ):
        raise RuntimeError("Uptimer Apply receipt did not verify the exact deployed revision.")
    state.data.update(lastVerified=revision, lastApplyRun=run_id, activeApply=None)
    state.save()
    report(f"Verified Cloudflare deployment at `{revision}`.")


def release_read_token():
    if token := os.environ.get("GH_TOKEN"):
        return token
    if not os.environ.get("GITHUB_ACTIONS") and shutil.which("gh"):
        credential = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            capture_output=True, text=True, timeout=10,
        )
        if credential.returncode == 0:
            return credential.stdout.strip()
    return None


def require_deployment(token):
    if not token:
        raise RuntimeError("The Uptimer workflow token is unavailable.")
    if request(WORKFLOW, token)["state"] != "active":
        raise RuntimeError("The existing Uptimer deployment workflow is disabled.")


def deployment_ssh(directory):
    key = os.environ.get("UPTIMER_DEPLOY_KEY")
    if not key:
        raise RuntimeError("The Uptimer repository deploy key is unavailable.")
    return ssh_environment(directory, key)


def verify_baseline(token):
    require_deployment(token)
    state = State(REPOSITORY, token)
    revision = state.data["lastVerified"]
    if state.data["activeApply"]:
        raise RuntimeError("An Uptimer Apply is pending. Reconcile it before verifying the baseline.")
    with tempfile.TemporaryDirectory(prefix="uptimer-baseline-") as directory:
        git(directory, "init", "--bare", "--quiet")
        git(directory, "fetch", "--quiet", "--no-tags", f"https://github.com/{REPOSITORY}.git", revision)
        ssh = deployment_ssh(directory)
        sync_release(directory, revision, token, ssh)
        git(directory, "push", "--dry-run", SSH_REPOSITORY, f"{revision}:refs/heads/{BRANCH}", env=ssh)
    plan_run = dispatch(token, "plan")
    wait_for_run(token, plan_run, revision)
    (plan,) = artifact(token, plan_run, "uptimer-release-package", "plan.json")
    if validate_plan(plan, revision) != revision:
        raise RuntimeError("The currently deployed Worker differs from the recorded baseline.")
    if not state.file_sha:
        state.save()
    report(f"Verified the deployed baseline `{revision}` with a read-only Plan.")


def run():
    token = os.environ.get("GH_TOKEN")
    enabled = os.environ.get("UPTIMER_AUTOMATION_ENABLED", "").lower() == "true"
    mode = os.environ.get("UPTIMER_RUN_MODE", "check")
    if mode == "deploy" and not enabled:
        raise RuntimeError("Automatic deployment is disabled in Uptimer repository variables.")
    execute = mode in {"scheduled", "deploy"} and enabled
    if mode == "verify":
        verify_baseline(token)
        return
    state = None
    if execute:
        require_deployment(token)
        state = State(REPOSITORY, token)
        if state.data["activeApply"]:
            finish_apply(state, token)
    tag = latest_release(release_read_token())
    if tag is None:
        report("Uptimer has no published formal Release. No sync or deployment is due.")
        return
    with tempfile.TemporaryDirectory(prefix="uptimer-release-") as directory:
        revision = release_revision(directory, tag)
        report(f"Official Uptimer release: `{tag}` at `{revision}`.")
        if not execute:
            report("Release check completed.")
            return
        last_verified = state.data["lastVerified"]
        if ancestor(directory, revision, last_verified):
            report("This release is already deployed or older than the last verified deployment.")
            return
        if not ancestor(directory, last_verified, revision):
            raise RuntimeError("The selected release diverges from the last verified deployment.")
        sync_release(directory, revision, token, deployment_ssh(directory))
        plan_run = dispatch(token, "plan")
        wait_for_run(token, plan_run, revision)
        (plan,) = artifact(token, plan_run, "uptimer-release-package", "plan.json")
        live_revision = validate_plan(plan, revision)
        if not ancestor(directory, live_revision, revision):
            raise RuntimeError("The candidate cannot safely advance the live Worker revision.")
        if latest_release(token) != tag or release_head(token) != revision:
            raise RuntimeError("The published release or Uptimer release branch changed while preparing Apply.")
        pending = {
            "revision": revision, "planRun": plan_run, "planHash": plan["hash"], "runId": None,
        }
        state.data["activeApply"] = pending
        state.save()
        pending["runId"] = dispatch(token, "apply", plan_run, plan["hash"])
        state.save()
        finish_apply(state, token)


if __name__ == "__main__":
    try:
        run()
    except (RuntimeError, KeyError, TypeError, ValueError, zipfile.BadZipFile, subprocess.TimeoutExpired) as error:
        report(f"Uptimer automation stopped: {error}")
        sys.exit(1)
