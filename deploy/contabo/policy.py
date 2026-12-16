"""Release provenance and CI checks. This module runs from the owner-installed copy."""

import json
import re
import subprocess

REPO = "example-org/forge-link"
REMOTE = f"https://github.com/{REPO}.git"
SHA = re.compile(r"[0-9a-f]{40}")
WORKFLOW = ".github/workflows/ci.yml"
REQUIRED = frozenset({"tests (3.11)", "tests (3.12)", "chat-ui-browser"})
WORKER_SCRIPTS = frozenset({
    "scripts/agent_runner.py", "scripts/agent_capabilities.py", "scripts/agent_sandbox.py",
    "scripts/egress_bridge.py", "scripts/egress_policy.py", "scripts/egress_proxy.py",
})


class Hold(RuntimeError):
    """The timer can try again without changing the live release."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


def release_sha(value):
    require(isinstance(value, str) and SHA.fullmatch(value), "invalid full Git SHA")
    return value


def positive(value):
    return type(value) is int and value > 0


def api(endpoint, *, pages=False, optional=False):
    args = ["/usr/bin/gh", "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github+json"]
    if pages:
        args += ["--paginate", "--slurp"]
    result = subprocess.run([*args, f"repos/{REPO}/{endpoint}"], capture_output=True, timeout=40)
    if optional and result.returncode and b"(HTTP 404)" in result.stderr:
        return {}
    require(result.returncode == 0, "GitHub API unavailable")
    return json.loads(result.stdout)


def verify_main(target, commits, get=api):
    branch = get("branches/main")
    require(branch.get("protected") is True, "GitHub main is not protected")
    require(branch.get("commit", {}).get("sha") == target, "main changed during release selection")

    # Include requirements from both active rulesets and classic protection.
    rules = [item for page in get("rules/branches/main", pages=True) for item in page]
    protection = get("branches/main/protection", optional=True)
    classic = protection.get("required_status_checks") or {}
    required = {(check["context"], check.get("app_id")) for check in classic.get("checks", [])}
    required |= {(name, None) for name in classic.get("contexts", [])
                 if name not in {context for context, _ in required}}
    for rule in rules:
        if rule["type"] == "required_status_checks":
            required.update((check["context"], check.get("integration_id"))
                            for check in rule["parameters"]["required_status_checks"])
    require(REQUIRED <= {name for name, _ in required}, "main protection lacks the three canonical CI checks")
    require("pull_request" in {rule["type"] for rule in rules}
            or bool(protection.get("required_pull_request_reviews")),
            "main protection does not require pull requests")

    # Each first-parent step must be a merge result. A later PR cannot bless a
    # direct push that would otherwise be silently picked up in the same release.
    for commit in commits:
        release_sha(commit)
        pulls = get(f"commits/{commit}/pulls?per_page=100", pages=True)
        require(any(pr.get("merged_at") and pr.get("merge_commit_sha") == commit
                    and pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == REPO
                    for page in pulls for pr in page), "main history contains a commit without a merged PR")
    return required


def verify_ci(target, required, get=api):
    release_sha(target)
    # GitHub returns newest runs first. Only the latest attempt of this exact
    # push workflow can satisfy the gate; a PR run or a previous attempt cannot.
    runs = get(f"actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={target}&per_page=1")
    require(bool(runs["workflow_runs"]), "main push CI has not started")
    run = runs["workflow_runs"][0]
    require((run["path"], run["head_branch"], run["event"], run["head_sha"], run["head_repository"]["full_name"])
            == (WORKFLOW, "main", "push", target, REPO), "unexpected CI workflow origin")
    require(run["status"] == "completed" and run["conclusion"] == "success", "latest main push CI is not green")
    run_id, attempt = run["id"], run["run_attempt"]
    require(positive(run_id) and positive(attempt), "invalid CI attempt")
    jobs = [job for page in get(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", pages=True)
            for job in page["jobs"]]
    names = [job["name"] for job in jobs]
    require(all(names.count(name) == 1 for name in REQUIRED), "required job missing from latest CI attempt")
    require(all((job["run_id"], job["run_attempt"], job["head_sha"], job["status"], job["conclusion"])
                == (run_id, attempt, target, "completed", "success") for job in jobs),
            "a job in the latest CI attempt is not green")

    checks = [check for page in get(f"commits/{target}/check-runs?filter=latest&per_page=100", pages=True)
              for check in page["check_runs"]]
    statuses = get(f"commits/{target}/status?per_page=100", pages=True)
    latest = {}
    for page in statuses:
        for status in page["statuses"]:
            latest.setdefault(status["context"], status["state"])
    require(all(check["head_sha"] == target and check["status"] == "completed" and check["conclusion"] == "success"
                for check in checks) and all(state == "success" for state in latest.values()),
            "a check run or commit status is not green")

    for name in REQUIRED:
        job = jobs[names.index(name)]
        require(any(check["name"] == name and check["url"] == job["check_run_url"]
                    and check["app"]["slug"] == "github-actions" for check in checks),
                "canonical CI job does not match its GitHub check run")
    for name, app in required:
        matched = [check for check in checks if check["name"] == name
                   and (app in (None, -1) or check["app"]["id"] == app)]
        legacy = name in latest and app in (None, -1)
        require(bool(matched) or legacy, "a check required by branch protection is missing")


def classify(paths):
    """Plan changes against the live code, never against the timer script's revision."""
    affected = set()
    for path in paths:
        if path.startswith("chat/"):
            affected.add("ui")
        elif path.startswith(("tests/", "docs/", "review/", ".github/")) or path in {"README.md", ".gitignore"}:
            continue
        elif path.startswith("deploy/"):
            # Platform installation files are not sourced or installed by a release.
            # The user units in deploy/contabo only update through owner installation.
            if not path.startswith("deploy/contabo/") and path.endswith((".service", ".timer", ".sh")):
                affected.add("operator")
        elif path.startswith("requirements") or path in {"pyproject.toml", "setup.py", "setup.cfg"}:
            affected.add("operator")
        elif path in {"forge_chat.py", "forge_chat_deploy_health.py"}:
            affected.add("chat")
        elif path in WORKER_SCRIPTS:
            affected.add("workers")
        elif path.startswith("static/") or path.startswith("multi_agent_") and path != "multi_agent_agents.py":
            affected.add("controller")
        else:
            # forge_link.py is the controller and worker entry point. Shared
            # modules, bundled configuration and unknown runtime paths are conservative.
            affected.update(("controller", "workers"))
    return affected
