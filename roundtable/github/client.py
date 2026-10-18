"""Small injectable REST transport with no credential-bearing redirects or POST retries."""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .auth import resolve_token

API_ROOT = "https://api.github.com"
_MAX_RESPONSE = 16 * 1024 * 1024


class GitHubError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        ambiguous: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.ambiguous = ambiguous


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_url(value: str) -> str:
    url = API_ROOT + value if value.startswith("/") and not value.startswith("//") else value
    try:
        parts = urllib.parse.urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname != "api.github.com"
            or parts.port is not None
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
            or any(c.isspace() or ord(c) < 32 for c in url)
        ):
            raise ValueError
    except ValueError:
        raise GitHubError("Unsafe GitHub API destination refused") from None
    return url


def _diagnostic(headers: Any) -> str:
    # Only structured, restricted values from upstream may enter diagnostics.
    values = []
    for key in ("X-GitHub-Request-Id", "X-RateLimit-Remaining", "X-RateLimit-Reset", "Retry-After"):
        value = str(headers.get(key, "")) if headers else ""
        if value and re.fullmatch(r"[A-Za-z0-9: ._-]{1,100}", value):
            values.append(f"{key}={value}")
    return "; ".join(values)


def _next_link(value: str) -> str:
    next_links = []
    for item in value.split(",") if value else []:
        match = re.fullmatch(r'\s*<([^<>]+)>\s*;\s*rel\s*=\s*(?:"([^"]+)"|([A-Za-z]+))\s*', item)
        if not match:
            raise GitHubError("GitHub pagination is invalid")
        if "next" in (match[2] or match[3]).split():
            next_links.append(match[1])
    if len(next_links) > 1:
        raise GitHubError("GitHub pagination is invalid")
    return _safe_url(next_links[0]) if next_links else ""


class GitHubClient:
    def __init__(
        self,
        *,
        token_resolver: Callable[[], str] = resolve_token,
        opener: Any = None,
        timeout: float = 20,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token_resolver = token_resolver
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self._timeout = timeout
        self._sleep = sleep

    def request(self, method: str, path: str, payload: dict | None = None) -> tuple[Any, Any]:
        url = _safe_url(path)
        token = self._token_resolver()
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode() if payload is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "Roundtable",
            },
        )
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    if response.geturl() != url:
                        raise GitHubError("GitHub API redirect refused", ambiguous=method == "POST")
                    data = response.read(_MAX_RESPONSE + 1)
                    if len(data) > _MAX_RESPONSE:
                        raise GitHubError(
                            "GitHub API response exceeded safe read limit",
                            ambiguous=method == "POST",
                        )
                    return (json.loads(data) if data else None), response.headers
            except urllib.error.HTTPError as err:
                err.close()
                if err.code in {502, 503, 504} and attempt + 1 < attempts:
                    self._sleep(0.25 * (attempt + 1))
                    continue
                suffix = _diagnostic(err.headers)
                raise GitHubError(
                    f"GitHub API HTTP {err.code}" + (f" ({suffix})" if suffix else ""),
                    status=err.code,
                    ambiguous=method == "POST" and err.code >= 500,
                ) from None
            except (OSError, ValueError, http.client.HTTPException):
                if method == "GET" and attempt + 1 < attempts:
                    self._sleep(0.25 * (attempt + 1))
                    continue
                # Never include raw exception text: transports may echo headers/body.
                raise GitHubError(
                    "GitHub API transport/response failure",
                    ambiguous=method == "POST",
                ) from None
        raise AssertionError("unreachable")

    def get(self, path: str) -> Any:
        return self.request("GET", path)[0]

    def paginate(self, path: str) -> list[dict[str, Any]]:
        url = _safe_url(path)
        original = urllib.parse.urlsplit(url)
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        while url:
            if url in seen or len(seen) >= 1000:
                raise GitHubError("GitHub pagination loop or limit; complete listing unavailable")
            seen.add(url)
            body, headers = self.request("GET", url)
            if not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
                raise GitHubError("GitHub list response is invalid")
            result.extend(body)
            url = _next_link(str(headers.get("Link", "")))
            if url:
                dest = urllib.parse.urlsplit(url)
                if dest.path != original.path:
                    raise GitHubError("GitHub pagination changed resource")
                query = urllib.parse.parse_qs(dest.query, keep_blank_values=True)
                initial = urllib.parse.parse_qs(original.query, keep_blank_values=True)
                page = query.pop("page", [])
                initial.pop("page", None)
                if (
                    query != initial
                    or len(page) != 1
                    or not page[0].isascii()
                    or not page[0].isdigit()
                    or int(page[0]) < 1
                ):
                    raise GitHubError("GitHub pagination changed query or omitted a valid page")
        return result

    def post(self, path: str, payload: dict) -> dict:
        body = self.request("POST", path, payload)[0]
        if not isinstance(body, dict) or type(body.get("id")) is not int or body["id"] <= 0:
            raise GitHubError(
                "GitHub write response missing ID; reconcile before retry", ambiguous=True
            )
        return body

    def delete(self, path: str) -> None:
        self.request("DELETE", path)
