"""Read-only GitHub issue reader: bounds, failures, quota and credential hygiene. No internet."""
import http.server
import json
import threading
import unittest
from urllib.error import HTTPError
from unittest import mock

import multi_agent_github_reader as reader
from multi_agent_github_reader import GitHubReadError, fetch_issues, urllib_transport

REPO = "example-org/client-ops"
TOKEN = "ghs_" + "A1b2C3d4" * 4


def issue(number, **extra):
    return {"number": number, "title": f"Issue {number}", "body": "", "state": "open", **extra}


class FakeTransport:
    """Serves queued (status, headers, body) answers and records every URL asked for."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        status, headers, body = self.answers.pop(0)
        return status, headers, body if isinstance(body, bytes) else json.dumps(body).encode()


def ok(body):
    return 200, {}, body


class ListingTests(unittest.TestCase):
    def test_lists_open_and_closed_issues_and_drops_mixed_in_pull_requests(self):
        transport = FakeTransport(ok([issue(1), issue(2, pull_request={"url": "x"}), issue(3)]))
        found = fetch_issues(REPO, transport=transport)
        self.assertEqual([i["number"] for i in found], [1, 3])
        self.assertEqual(len(transport.urls), 1)
        self.assertIn("state=all", transport.urls[0])
        self.assertTrue(transport.urls[0].startswith(f"https://api.github.com/repos/{REPO}/issues?"))

    def test_paginates_until_a_short_page(self):
        # 100 raw items per page, but only 30 are issues: PRs do not count against the issue limit.
        page_one = [issue(n, pull_request={}) for n in range(1, 71)] + [issue(n) for n in range(71, 101)]
        transport = FakeTransport(ok(page_one), ok([issue(101)]), ok(page_one), ok([issue(101)]))
        found = fetch_issues(REPO, transport=transport, milestone=4)
        self.assertEqual(len(found), 31)
        self.assertEqual(len(transport.urls), 4)
        self.assertIn("page=2", transport.urls[1])
        self.assertIn("milestone=4", transport.urls[0])

    def test_issue_shifted_between_pages_invalidates_the_listing(self):
        before = [issue(n, pull_request={}) for n in range(1, 100)] + [issue(100)]
        after = before[1:] + [issue(101)]
        transport = FakeTransport(ok(before), ok([]), ok(after), ok([]))
        with self.assertRaisesRegex(GitHubReadError, "listing changed") as caught:
            fetch_issues(REPO, transport=transport, milestone=4)
        self.assertEqual(caught.exception.kind, "invalid")

    def test_backlog_over_the_limit_is_an_error_not_a_truncation(self):
        transport = FakeTransport(ok([issue(n) for n in range(1, 52)] + [issue(52)] * 49))
        with self.assertRaises(GitHubReadError) as caught:
            fetch_issues(REPO, transport=transport)
        self.assertEqual(caught.exception.kind, "too_large")

    def test_page_limit_is_enforced(self):
        endless = [issue(n, pull_request={}) for n in range(100)]
        transport = FakeTransport(*[ok(endless)] * reader.MAX_PAGES)
        with self.assertRaises(GitHubReadError) as caught:
            fetch_issues(REPO, transport=transport)
        self.assertEqual(caught.exception.kind, "too_large")
        self.assertEqual(len(transport.urls), reader.MAX_PAGES)

    def test_explicit_numbers_read_exactly_those_issues(self):
        transport = FakeTransport(ok(issue(7)), ok(issue(9)))
        self.assertEqual([i["number"] for i in fetch_issues(REPO, transport=transport, numbers=[7, 9])], [7, 9])
        self.assertEqual(transport.urls, [f"https://api.github.com/repos/{REPO}/issues/7",
                                          f"https://api.github.com/repos/{REPO}/issues/9"])

    def test_explicit_issue_requires_the_requested_number(self):
        with self.assertRaisesRegex(GitHubReadError, "different issue"):
            fetch_issues(REPO, transport=FakeTransport(ok(issue(9))), numbers=[7])

    def test_invalid_scope_arguments_never_reach_the_network(self):
        transport = FakeTransport()
        for kwargs in ({"numbers": []}, {"numbers": [1, 1]}, {"numbers": [True]}, {"numbers": [0]},
                       {"numbers": list(range(1, 52))}, {"numbers": "7"}, {"milestone": "1"},
                       {"milestone": 0}, {"numbers": [7], "milestone": 3}):
            with self.subTest(kwargs=kwargs), self.assertRaises(GitHubReadError):
                fetch_issues(REPO, transport=transport, **kwargs)
        for repository in ("", "../etc/passwd", "a/b/c", "owner/..", "owner/repo?x=1", "owner/re po"):
            with self.subTest(repository=repository), self.assertRaises(GitHubReadError):
                fetch_issues(repository, transport=transport)
        self.assertEqual(transport.urls, [])

    def test_only_the_github_api_host_is_ever_requested(self):
        transport = FakeTransport(ok([issue(1)]))
        fetch_issues(REPO, transport=transport)
        self.assertTrue(all(url.startswith("https://api.github.com/repos/") for url in transport.urls))


class FailureTests(unittest.TestCase):
    def kind(self, status, headers=None, body=b"{}", now=lambda: 1000.0):
        with self.assertRaises(GitHubReadError) as caught:
            fetch_issues(REPO, transport=FakeTransport((status, headers or {}, body)), now=now)
        return caught.exception

    def test_rate_limits_report_when_to_retry(self):
        by_reset = self.kind(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1090"})
        self.assertEqual((by_reset.kind, by_reset.retry_after), ("rate_limited", 90.0))
        by_header = self.kind(429, {"retry-after": "30"})
        self.assertEqual((by_header.kind, by_header.retry_after), ("rate_limited", 30.0))
        secondary = self.kind(403, {"retry-after": "5"})
        self.assertEqual(secondary.kind, "rate_limited")
        unknown = self.kind(429)
        self.assertEqual((unknown.kind, unknown.retry_after), ("rate_limited", None))

    def test_retry_hints_are_bounded_and_garbage_is_ignored(self):
        self.assertEqual(self.kind(429, {"retry-after": "99999999"}).retry_after, reader.MAX_RETRY_AFTER)
        self.assertEqual(self.kind(429, {"retry-after": "-5"}).retry_after, 1.0)
        self.assertIsNone(self.kind(429, {"retry-after": "soon"}).retry_after)
        self.assertIsNone(self.kind(429, {"retry-after": "nan"}).retry_after)

    def test_status_codes_map_to_stable_kinds(self):
        self.assertEqual(self.kind(401).kind, "denied")
        self.assertEqual(self.kind(403).kind, "denied")
        self.assertEqual(self.kind(404).kind, "not_found")
        self.assertEqual(self.kind(502).kind, "unavailable")
        self.assertEqual(self.kind(418).kind, "invalid")
        for status in (301, 302, 307, 308):
            self.assertEqual(self.kind(status, {"location": "https://api.github.com/repositories/1"}).kind,
                             "redirected")

    def test_malformed_or_oversized_bodies_are_rejected(self):
        self.assertEqual(self.kind(200, body=b"<html>").kind, "invalid")
        self.assertEqual(self.kind(200, body=b"\xff\xfe").kind, "invalid")
        self.assertEqual(self.kind(200, body=b'{"number": 1}').kind, "invalid")  # list expected
        self.assertEqual(self.kind(200, body=b"[1, 2]").kind, "invalid")
        self.assertEqual(self.kind(200, body=b"x" * (reader.MAX_RESPONSE_BYTES + 1)).kind, "too_large")
        with self.assertRaises(GitHubReadError):
            fetch_issues(REPO, transport=FakeTransport(ok([1])), numbers=[1])

    def test_a_failure_on_a_later_page_discards_the_partial_result(self):
        transport = FakeTransport(ok([issue(n, pull_request={}) for n in range(100)]), (503, {}, b""))
        with self.assertRaises(GitHubReadError) as caught:
            fetch_issues(REPO, transport=transport)
        self.assertEqual(caught.exception.kind, "unavailable")


class Handler(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):  # noqa: N802 - http.server API
        Handler.seen.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent")))
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
        elif self.path.startswith("/big"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x" * (reader.MAX_RESPONSE_BYTES + 10))
        elif self.path.startswith("/limited"):
            self.send_response(403)
            self.send_header("X-RateLimit-Remaining", "0")
            self.send_header("Retry-After", "42")
            self.end_headers()
        else:
            body = json.dumps([issue(1)]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):  # noqa: N802 - must never be used by the reader
        Handler.seen.append(("POST", None, None))
        self.send_response(500)
        self.end_headers()

    def log_message(self, *args):
        pass


class UrllibTransportTests(unittest.TestCase):
    """The real transport against a local server standing in for api.github.com."""

    def setUp(self):
        Handler.seen = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patch = mock.patch.object(reader, "API", f"http://127.0.0.1:{self.server.server_port}")
        patch.start()
        self.addCleanup(patch.stop)
        self.get = urllib_transport(TOKEN)

    def test_sends_a_bearer_token_on_get_only(self):
        status, headers, body = self.get(reader.API + "/repos/x/y/issues")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), [issue(1)])
        path, auth, agent = Handler.seen[0]
        self.assertEqual(auth, "Bearer " + TOKEN)
        self.assertEqual(agent, "forge-link-roadmap-reader")
        self.assertNotIn("POST", [seen[0] for seen in Handler.seen])

    def test_redirects_are_reported_not_followed(self):
        status, headers, _ = self.get(reader.API + "/redirect")
        self.assertEqual(status, 302)
        self.assertEqual(len(Handler.seen), 1)
        with self.assertRaises(GitHubReadError) as caught:
            fetch_issues(REPO, transport=lambda url: self.get(reader.API + "/redirect"))
        self.assertEqual(caught.exception.kind, "redirected")

    def test_body_read_is_capped_and_rate_limit_headers_survive(self):
        status, _, body = self.get(reader.API + "/big")
        self.assertEqual(len(body), reader.MAX_RESPONSE_BYTES + 1)
        status, headers, _ = self.get(reader.API + "/limited")
        self.assertEqual((status, headers["retry-after"], headers["x-ratelimit-remaining"]), (403, "42", "0"))

    def test_rate_limit_is_detected_without_reading_the_error_body(self):
        response = mock.Mock()
        response.read.side_effect = TimeoutError("delayed error body")
        with mock.patch.object(reader, "build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(reader.API, 429, "limit", {"Retry-After": "42"}, response)
            with self.assertRaises(GitHubReadError) as caught:
                fetch_issues(REPO, transport=urllib_transport(TOKEN))
        self.assertEqual((caught.exception.kind, caught.exception.retry_after), ("rate_limited", 42))
        response.read.assert_not_called()

    def test_refuses_other_hosts_and_unreachable_servers_without_leaking_the_token(self):
        with self.assertRaises(GitHubReadError):
            self.get("https://example.com/repos/x/y/issues")
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(GitHubReadError) as caught:
            self.get(reader.API + "/repos/x/y/issues")
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, repr(caught.exception.__cause__))

    def test_malformed_tokens_are_rejected_before_any_request(self):
        for token in ("", " ", "short", TOKEN + "\r\nX-Evil: 1", TOKEN + " extra", None, 5):
            with self.subTest(token=token), self.assertRaises(GitHubReadError) as caught:
                urllib_transport(token)
            self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual(Handler.seen, [])


if __name__ == "__main__":
    unittest.main()
