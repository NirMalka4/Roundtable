from __future__ import annotations

import http.client
import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from roundtable.github import GitHubClient, GitHubError


class Response(io.BytesIO):
    def __init__(self, body, url, headers=None):
        super().__init__(json.dumps(body).encode())
        self.url, self.headers = url, headers or {}

    def geturl(self):
        return self.url


def transport(responses):
    calls, sleeps = [], []

    def open(request, **kwargs):
        calls.append((request, kwargs))
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        body, headers = item
        return Response(body, request.full_url, headers)

    client = GitHubClient(
        token_resolver=lambda: "secret-token",
        opener=SimpleNamespace(open=open),
        sleep=sleeps.append,
    )
    return client, calls, sleeps


def http_error(code):
    return urllib.error.HTTPError(
        "https://api.github.com/repos/contoso/repo",
        code,
        "secret-token",
        {
            "X-GitHub-Request-Id": "TEST:ID",
            "X-RateLimit-Remaining": "0",
            "Retry-After": "60",
        },
        io.BytesIO(b"secret-token response"),
    )


def test_explicit_headers_and_complete_pagination():
    path = "/repos/contoso/repo/issues/7/comments?per_page=100"
    next_url = "https://api.github.com" + path + "&page=2"
    client, calls, _ = transport(
        [
            ([{"id": 1}], {"Link": f'<{next_url}>; rel="next"'}),
            ([{"id": 2}], {}),
        ]
    )
    assert client.paginate(path) == [{"id": 1}, {"id": 2}]
    assert [c[0].full_url for c in calls] == ["https://api.github.com" + path, next_url]
    headers = {k.lower(): v for k, v in calls[0][0].header_items()}
    assert headers["authorization"] == "Bearer secret-token"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert headers["accept"] == "application/vnd.github+json"
    assert calls[0][1] == {"timeout": 20}


@pytest.mark.parametrize(
    "destination",
    [
        "https://evil.example/comments?page=2",
        "http://api.github.com/comments?page=2",
        "https://api.github.com:443/comments?page=2",
        "https://secret@api.github.com/comments?page=2",
        "https://api.github.com/other-resource?page=2",
        "//evil.example/comments?page=2",
    ],
)
def test_pagination_never_forwards_credentials_to_unsafe_next(destination):
    client, calls, _ = transport([([], {"Link": f'<{destination}>; rel="next"'})])
    with pytest.raises(GitHubError, match=r"Unsafe|changed resource"):
        client.paginate("/comments?per_page=100")
    assert len(calls) == 1


def test_pagination_loop_is_not_a_complete_inventory():
    url = "https://api.github.com/comments?page=1"
    client, calls, _ = transport([([], {"Link": f'<{url}>; rel="next"'})])
    with pytest.raises(GitHubError, match="loop"):
        client.paginate("/comments?page=1")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "query", ["page=2&since=2026-01-01", "page=0", "page=2&page=3", "page=２", ""]
)
def test_pagination_cannot_silently_filter_inventory(query):
    client, calls, _ = transport(
        [([], {"Link": f'<https://api.github.com/comments?{query}>; rel="next"'})]
    )
    with pytest.raises(GitHubError, match="changed query"):
        client.paginate("/comments")
    assert len(calls) == 1


@pytest.mark.parametrize("status", [301, 302, 307, 308, 401, 403, 404, 422, 429, 500])
def test_error_statuses_are_typed_sanitized_and_not_blindly_retried(status):
    client, calls, _ = transport([http_error(status)])
    with pytest.raises(GitHubError) as error:
        client.post("/comments", {"body": "synthetic"})
    assert error.value.status == status
    assert error.value.ambiguous == (status >= 500)
    assert "secret-token" not in str(error.value)
    assert "TEST:ID" in str(error.value)
    assert "Retry-After=60" in str(error.value)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: http_error(502),
        lambda: http_error(503),
        lambda: http_error(504),
        lambda: TimeoutError("secret-token"),
        lambda: http.client.IncompleteRead(b"private response"),
        lambda: http.client.RemoteDisconnected("secret-token"),
    ],
)
def test_safe_reads_have_bounded_retries(error_factory):
    client, calls, sleeps = transport([error_factory(), error_factory(), ({"id": 1}, {})])
    assert client.get("/user") == {"id": 1}
    assert len(calls) == 3 and sleeps == [0.25, 0.5]


@pytest.mark.parametrize(
    ("method", "statuses", "succeeds", "backoff"),
    [
        ("GET", [403], False, []),
        ("GET", [503], True, [0.25]),
        ("GET", [502, 503, 504], False, [0.25, 0.5]),
        ("POST", [503], False, []),
    ],
)
def test_http_error_streams_close_before_retry_or_return_to_caller(
    method,
    statuses,
    succeeds,
    backoff,
):
    failures = [http_error(status) for status in statuses]
    streams = [error.fp for error in failures]
    calls, sleeps = [], []

    def open(request, **kwargs):
        assert all(stream.closed for stream in streams[: len(calls)])
        calls.append(request)
        if len(calls) <= len(failures):
            raise failures[len(calls) - 1]
        return Response({"id": 7}, request.full_url)

    client = GitHubClient(
        token_resolver=lambda: "secret-token",
        opener=SimpleNamespace(open=open),
        sleep=sleeps.append,
    )
    if succeeds:
        assert client.get("/user") == {"id": 7}
    else:
        with pytest.raises(GitHubError) as error:
            if method == "POST":
                client.post("/comments", {"body": "synthetic"})
            else:
                client.get("/user")
        assert error.value.status == statuses[-1]
        assert error.value.ambiguous == (method == "POST")
        assert "TEST:ID" in str(error.value) and "Retry-After=60" in str(error.value)
        assert "secret-token" not in str(error.value)
    assert all(stream.closed for stream in streams)
    assert len(calls) == len(failures) + int(succeeds)
    assert sleeps == backoff


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("secret-token"),
        http.client.IncompleteRead(b"private response"),
        http.client.RemoteDisconnected("secret-token"),
    ],
)
def test_post_timeout_is_ambiguous_never_retried(failure):
    client, calls, sleeps = transport([failure])
    with pytest.raises(GitHubError) as error:
        client.post("/comments", {"body": "synthetic"})
    assert error.value.ambiguous is True
    assert "secret-token" not in str(error.value)
    assert len(calls) == 1 and sleeps == []


@pytest.mark.parametrize("relation", ['rel = "next"', "rel=next", 'rel="next prev"'])
def test_valid_link_variations_do_not_hide_remaining_comments(relation):
    client, calls, _ = transport(
        [
            ([{"id": 1}], {"Link": f"<https://api.github.com/comments?page=2>; {relation}"}),
            ([{"id": 2}], {}),
        ]
    )
    assert client.paginate("/comments") == [{"id": 1}, {"id": 2}]
    assert len(calls) == 2


@pytest.mark.parametrize(
    "link",
    [
        'https://api.github.com/comments?page=2; rel="next"',
        '<https://api.github.com/comments?page=2>; rel="next"; unexpected=1',
        '<https://api.github.com/comments?page=2>; rel="next", <https://api.github.com/comments?page=3>; rel="next"',
    ],
)
def test_malformed_pagination_is_not_complete_inventory(link):
    client, calls, _ = transport([([], {"Link": link})])
    with pytest.raises(GitHubError, match="pagination is invalid"):
        client.paginate("/comments")
    assert len(calls) == 1


@pytest.mark.parametrize("body", [[], {}, {"id": True}, {"id": 0}, {"id": -1}])
def test_missing_valid_write_id_requires_reconciliation(body):
    client, calls, _ = transport([(body, {})])
    with pytest.raises(GitHubError, match="reconcile") as error:
        client.post("/comments", {"body": "synthetic"})
    assert error.value.ambiguous
    assert len(calls) == 1


def test_builtin_opener_disallows_redirect_before_second_request(monkeypatch):
    from roundtable.github.client import _NoRedirect

    assert (
        _NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://evil.example")
        is None
    )


@pytest.mark.parametrize(
    "url",
    ["https://evil.example/user", "http://api.github.com/user", "https://api.github.com:443/user"],
)
def test_invalid_first_destination_is_rejected_before_token_resolution(url):
    client = GitHubClient(token_resolver=lambda: pytest.fail("token must not be resolved"))
    with pytest.raises(GitHubError, match="Unsafe"):
        client.get(url)
