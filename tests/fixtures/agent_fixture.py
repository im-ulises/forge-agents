"""Deterministic developer/reviewer stand-in executed by the REAL delivery controller
inside its bwrap sandbox. No network, no credentials, no model.

  agent_fixture.py dev --model M --effort E     write <allowed_path>/out.txt
  agent_fixture.py review --model M --effort E  structured verdict

Mission markers: "TWO-ROUNDS:<path>" makes the reviewer request changes while
<path>/out.txt still says round=1. "SLEEP:<seconds>" delays the developer (yield tests).
Prints provider-style stream-json including a structured rate_limit_event.
"""
import glob
import json
import re
import sys
import time


def stream(result):
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "unifiedWindows": {"five_hour": {"resetsAt": 4102444800},
                                                "seven_day": {"resetsAt": 4102444800}}}}))
    print(json.dumps(dict({"type": "result", "is_error": False}, **result)))


def main():
    mode = sys.argv[1]
    prompt = json.loads(sys.stdin.read())
    mission = prompt.get("mission", "")
    if mode == "dev" and "REJECT" in mission:
        # Provider-style structured rejection; no work done.
        print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": 4102444800}}))
        print(json.dumps({"type": "result", "is_error": True, "result": "limit"}))
        sys.exit(1)
    if mode == "dev":
        sleep = re.search(r"SLEEP:([0-9.]+)", mission)
        if sleep:
            time.sleep(float(sleep.group(1)))
        path = prompt["allowed_paths"][0]
        import os
        os.makedirs(path, exist_ok=True)
        with open(f"{path}/out.txt", "w") as f:
            f.write(f"mission={prompt['mission'][:40]}\nround={prompt['round']}\n")
        stream({"result": "done"})
        return
    criteria = {c["id"]: "pass" for c in prompt["acceptance"]}
    verdict, findings = "approve", []
    marker = re.search(r"TWO-ROUNDS:([a-z]+)", mission)
    if marker:
        content = open(f"{marker.group(1)}/out.txt").read()
        if "round=1" in content:
            verdict, findings = "changes_requested", ["fixture: second round required"]
            criteria = {k: "fail" for k in criteria}
    if "complete composed delivery" in mission:
        assert sorted(glob.glob("*/out.txt")), "composition missing"
    stream({"result": json.dumps({"verdict": verdict, "findings": findings, "criteria": criteria})})


if __name__ == "__main__":
    main()
