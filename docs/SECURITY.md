# Security notes

This is a single-owner tool that runs code and AI agents on machines you control. These notes say what the code does, which test checks it, and where the limits are. Nothing here has been independently audited.

## Threat model

- **Trusted:** the owner and the machine the controller runs on.
- **Semi-trusted:** worker machines (they run what the owner approves) and provider CLIs (Claude, Codex, Grok) with the owner's own logins.
- **Untrusted:** the network, the browser origin, and any text the agents read (repository content, issues, web pages), which may contain prompt injection.

## Controls and where they are checked

| Control | Implementation | Test |
| --- | --- | --- |
| Credentials stored hashed, compared in constant time | `digest()` + `hmac.compare_digest` in `forge_link.py` | `tests/test_hardening.py` (`test_admin_token_rotation`, worker auth tests) |
| Admin key shown once at `init`, rotation revokes the old one | `init`, `admin-token --rotate` | `test_admin_token_rotation` |
| Browser sessions: `HttpOnly; SameSite=Strict` cookie, expiry, logout | `forge_link.py` login/logout handlers | `test_logout_and_session_expiry` |
| CSRF: cookie-authenticated mutations require exact `Origin`; Fetch-Metadata blocks cross-site calls; Bearer clients are exempt | `forge_link.py` request gate | `test_cookie_mutation_requires_exact_origin`, `test_fetch_metadata_blocks_cross_site_api_requests`, `test_login_origin_rules_keep_cli_compatibility` |
| Authentication happens before the request body is read | request handler | `test_authentication_precedes_body_reading` |
| Security headers | `forge_link.py` | `test_security_headers` |
| Malformed or hostile JSON (huge numbers, NaN, overflow) returns 400, not 500 | JSON loading | `test_non_finite_json_rejected`, `test_huge_*` tests |
| New workers can only run `system.info`; `python.run` is an explicit grant | `add_node` | `test_new_nodes_default_to_system_info_only` |
| Job ids cannot escape the work directory | worker | `test_job_id_cannot_escape_work_dir` |
| Revoked worker stops, running job is marked for review | `revoke_node`, worker | `test_revoked_worker_stops_visibly_and_keeps_receipts` |
| Data directory and SQLite files are owner-only; symlinked data/config/lock files are refused | startup checks | `test_init_creates_private_directory…`, `test_store_database_and_wal_are_owner_only`, `test_store_refuses_linked_database_and_sidecars`, `test_server_refuses_linked_config_lock_and_database` |
| Agent jobs run without host network; egress only to exact allowlisted provider hostnames on 443, IP literals and private answers refused | `scripts/agent_sandbox.py`, `egress_policy.py`, `egress_proxy.py` | `tests/test_egress.py` |
| Secret-shaped strings are redacted before results are published | `multi_agent_result.py` | `tests/test_multi_agent_result.py`, `tests/test_multi_agent_views.py` |
| The chat gateway keeps the admin token server-side and forwards only an explicit route list | `forge_chat.py` | `tests/test_forge_chat.py` (includes a check that shipped JS files never reference the token) |
| A PR is integrable only if review and CI both pass for the same commit | `review_gate.py`, `integration_gate.py` | `tests/test_review_gate.py`, `tests/test_integration_gate.py` |

## Known limits (read before deploying)

1. **Containment, not isolation, for non-sandboxed jobs.** `python.run` and profile jobs run with the worker user's permissions. The shipped systemd unit uses a *separate* unprivileged user and read-only credentials, but a malicious job can still read what that user can read. Only grant `python.run` to machines and users you trust.
2. **Agents with `--access full` can edit files and run commands** as the worker user. Use it only on a disposable or recoverable machine.
3. **Prompt injection is mitigated, not solved.** Directors are read-only and delegations are structured and validated, but a worker reading hostile repository content can still be misled. Human approval and the review/CI gates are the backstop; do not set up unattended merges you would not accept from a stranger.
4. **Egress allowlists are partly unverified.** Hostnames for Claude are the ones the client uses; Codex names come from recorded endpoints; the Grok (Cursor) names are the usual hosts and were not confirmed against a live login in tests (see the docstring in `scripts/egress_policy.py`).
5. **Bubblewrap needs the right mounts.** The sandbox mounts `/usr`, `/bin`, `/lib*` and a few `/etc` files, but not `/etc/alternatives`. On Debian/Ubuntu-style systems where `/usr/bin/python3` is a symlink into `/etc/alternatives`, the sandbox cannot execute it (`bwrap: execvp /usr/bin/python3: No such file or directory`). In a container with that layout, 14 sandbox-dependent tests fail; with `/usr/bin/python3` pointing directly at the interpreter, the same 45 tests in the five affected modules pass. GitHub's Ubuntu runners do not have this layout. Treat the sandbox as verified only on a host where those tests pass.
6. **Single owner, single admin key.** There is no role separation and no per-action audit identity beyond the credential used.
7. **Not exposed to the internet directly.** Keep the controller on loopback behind a private network or an access-controlled tunnel. See [DEPLOYMENT.md](DEPLOYMENT.md).
8. **No third-party audit, no fuzzing, no penetration test.**

## Reporting a problem

Open an issue on the repository. If it is sensitive, do not post exploit details publicly; contact the maintainer through the address on their GitHub profile.
