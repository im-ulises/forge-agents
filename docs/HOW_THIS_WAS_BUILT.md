# How this was built

An honest account, because "469 commits in six weeks" invites questions.

## Facts from the original history

The original private repository (not published; this repository starts from a clean snapshot) had:

- 469 commits over about six weeks (2026-11-01 to 2026-12-12), on 18 distinct days.
- Commit authors: the owner (433), Claude via Claude Code (22), and the project's own automation account "Forge Link Agents" (14). Roughly 100 commits also carry `Co-Authored-By` trailers naming Claude models and, in a few cases, the Cursor agent.
- About 18,000 lines of Python in the top-level modules and `scripts/`, and about 18,500 lines of tests (about 980 test cases at the time of this export).

## What that means

A large share of the code and tests was written by AI coding assistants (Claude Code and Codex) working from instructions, a written backlog of issues, and review feedback. Some of the later commits were produced by the very multi-agent system in this repository, under its own review and approval gates; that is the point of the project, and it is also why you should not read the commit count as hand-typed effort.

The owner's part, as reflected in the history and in the structure of the code, was deciding what to build and in what order, writing the constraints that shaped it (loopback only, outbound-only workers, human approval before merge, explicit grants, everything recorded), operating the system on real machines, and accepting or rejecting what the agents produced.

I have not tried to separate line-by-line what was typed by whom, and I would not trust anyone who claimed to.

## How the quality was kept up

- Every behavior that mattered got a test that exercises real HTTP and real SQLite rather than mocks of the controller. See `tests/`.
- Security-relevant claims were written next to the code that enforces them and the test that checks them ([SECURITY.md](SECURITY.md)).
- Independent review: pull requests were reviewed by a different model from the one that wrote them, and integrable only when review and CI agreed on the same commit (`review_gate.py`, `integration_gate.py`).
- Docs state what was *not* verified (for example the Grok egress hostnames, real Safari, Windows).

## Things I would do differently

- Split `forge_link.py` into handler, store and CLI; the layers are coupled more than the architecture diagram suggests.
- Replace the Spanish-only UI strings with a small i18n table.
- Add a minimal fuzzing pass on the HTTP parsing and JSON limits.
- Mount `/etc/alternatives` (or resolve the interpreter path) in the sandbox so it works on Debian-style layouts without manual changes.

## Redactions in this export

This repository was prepared from a private one. Client names, private repository names, personal hostnames, email addresses and home-directory paths were replaced with neutral placeholders (`client-ops`, `beta`, `example-org`, `example.com`). Raw evidence from real runs (screenshots, conversation records) and internal planning documents were removed. Identifiers in tests and docs are placeholders, so a few docs describe real runs without naming the real repositories.
