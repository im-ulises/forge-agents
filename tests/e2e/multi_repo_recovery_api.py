"""Real-stack checks that need no browser: idempotent retries, immutable binding, legacy continuation.

Not part of CI. Talks to the deployed gateway (127.0.0.1:18791); sends a few trivial messages so a real
director answers (cheap). Prints a JSON report. Usage: multi_repo_recovery_api.py <label-dir>
"""
import http.cookiejar, json, sqlite3, sys, time, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = "http://127.0.0.1:18791"
HOME = Path.home() / "forge-agents"
PASSWORD = (HOME / "chat/initial-password.txt").read_text().strip()
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(method, path, body=None):
    req = urllib.request.Request(BASE + path, json.dumps(body).encode() if body is not None else None,
                                 {"Content-Type": "application/json"}, method=method)
    try:
        with opener.open(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def jobs_of(mission):
    db = sqlite3.connect(f"file:{HOME / 'data/forge.sqlite3'}?mode=ro", uri=True)
    rows = [(i, t, s, json.loads(p or "{}")) for i, t, s, p in db.execute("select id,type,status,payload from jobs")]
    return [(i, t, s, p.get("repository"), p.get("work_branch")) for i, t, s, p in rows if p.get("mission_id") == mission]


def wait_done(mission, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        status, detail = call("GET", f"/api/chat/missions/{mission}")
        if status == 200 and detail["state"] in ("completed", "failed", "halted", "interrupted"):
            return detail
        time.sleep(4)
    raise AssertionError("mission did not finish")


def stamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


report = {}
assert call("POST", "/api/chat/login", {"password": PASSWORD})[0] == 200
TEXT = "Responde solo con la palabra OK y no delegues a nadie. No modifiques nada."
repo = "example-org/beta-os"
body = {"text": TEXT, "client_id": "recovery-" + str(int(time.time())), "client_at": stamp(), "repository": repo}

# 1. the same send twice (double tap / lost response): one mission, one message, one director job
s1, r1 = call("POST", "/api/chat/missions", body)
s2, r2 = call("POST", "/api/chat/missions", body)
mission = r1["mission_id"]
report["double_send"] = {"status": [s1, s2], "same_mission": r1["mission_id"] == r2["mission_id"],
                         "queued": [r1.get("queued"), r2.get("queued")]}
detail = wait_done(mission)
owner_msgs = [m for m in detail["messages"] if m["author"] == "owner"]
report["double_send"].update(owner_messages=len(owner_msgs), jobs=[(j[1], j[2]) for j in jobs_of(mission)])
assert report["double_send"]["same_mission"] and len(owner_msgs) == 1 and len(jobs_of(mission)) == 1, report

# 2. the same client id naming ANOTHER repository must not move the mission
s3, r3 = call("POST", "/api/chat/missions", dict(body, repository="example-org/client-ops"))
report["rebind_attempt_same_client_id"] = {"status": s3, "error": r3.get("error")}
assert s3 == 409, (s3, r3)

# 3. a continuation (no repository field in the API) and one that tries to smuggle another repository
follow = {"text": TEXT, "client_id": "recovery-follow-" + str(int(time.time())), "client_at": stamp()}
s4, _ = call("POST", f"/api/chat/missions/{mission}/messages", dict(follow, repository="example-org/client-ops"))
wait_done(mission)
bound = {(j[3], j[4]) for j in jobs_of(mission)}
report["continuation_with_smuggled_repository"] = {"status": s4, "bound_pairs_seen_in_jobs": sorted(bound)}
assert bound == {(repo, detail["work_branch"])}, bound
status, again = call("GET", f"/api/chat/missions/{mission}")
assert again["repository"] == repo and again["work_branch"] == detail["work_branch"]

# 4. an unlisted repository and a malformed one are refused before any job exists
for bad in ("someone-else/private", "../etc", "", 42):
    s, r = call("POST", "/api/chat/missions", dict(body, client_id="bad-" + str(abs(hash(str(bad)))), repository=bad))
    report.setdefault("refused", []).append({"repository": bad, "status": s})
    assert s in (400, 409), (bad, s, r)

# 5. continue a conversation created before the feature: it stays on the legacy workspace
s, missions = call("GET", "/api/chat/missions")
legacy = next(m for m in missions["missions"] if m["repository"] is None and m["state"] == "completed")
before = len(jobs_of(legacy["id"]))
s5, _ = call("POST", f"/api/chat/missions/{legacy['id']}/messages",
             {"text": TEXT, "client_id": "legacy-follow-" + str(int(time.time())), "client_at": stamp()})
time.sleep(3)
wait_done(legacy["id"])
new = jobs_of(legacy["id"])[before:]
report["legacy_continuation"] = {"mission": legacy["id"], "status": s5, "new_jobs": [(j[1], j[2], j[3], j[4]) for j in new]}
assert new and all(j[3] is None and j[4] is None for j in new), new
assert call("GET", f"/api/chat/missions/{legacy['id']}")[1]["work_branch"] is None

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
(out / "recovery-api-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str))
print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
