"""Bounded HTTP transport for web.* tools (phase 5).

Every web tool passes its connection target through the session NetworkGuard
before dialing (policy.network). This module owns only the transport:
bounded bodies, httpx error mapping to tool error codes, and the
DuckDuckGo HTML search endpoint (keyless, no extra dependency).

`client_factory` is the test seam: an object with an httpx.Client interface
(production: real client; tests: httpx.MockTransport).
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin

import httpx

USER_AGENT = "Rinari/0.1 CLI (web tools)"
DEFAULT_TIMEOUT_S = 15.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# web.download writes to disk as it arrives; the cap is for the file, not the
# page cap above (a 10 s video was cut at 2 MiB, plan 0.4.0 #48).
DOWNLOAD_MAX_BYTES = 1024 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 256 * 1024
# Bytes que se miran para decidir si un cuerpo es texto.
BINARY_SNIFF_BYTES = 8192
_BINARY_SIGNATURES = (
    b"\x1f\x8b",  # gzip
    b"PK\x03\x04",  # zip / docx / xlsx
    b"\x89PNG",
    b"\xff\xd8\xff",  # jpeg
    b"GIF8",
    b"%PDF",
    b"\x28\xb5\x2f\xfd",  # zstd
    b"BZh",
    b"\xfd7zXZ",
    b"7z\xbc\xaf",
    b"RIFF",
    b"OggS",
)
SEARCH_ENDPOINT = "https://html.duckduckgo.com/html/"
SEARCH_MAX_RESULTS_DEFAULT = 10
SEARCH_MAX_RESULTS_LIMIT = 50


class WebRequestError(Exception):
    """Structured web transport failure (maps to ToolError codes)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status: int | None = None,
        uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status = status
        # The request may have reached its target before the failure: its
        # outcome is unknown (tools.outcome), and it is never retryable.
        self.uncertain = uncertain


@dataclass(frozen=True, slots=True)
class Fetched:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    truncated: bool
    elapsed_ms: float

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()


def looks_binary(body: bytes) -> bool:
    """`True` if `body` (already decompressed) is not readable text.

    Checks well-known binary signatures, a NUL byte, and the share of control
    characters in the first few KiB; text with a few stray controls passes.
    """
    head = body[:BINARY_SNIFF_BYTES]
    if not head:
        return False
    if head.startswith(_BINARY_SIGNATURES) or b"\x00" in head:
        return True
    controls = sum(1 for byte in head if byte < 32 and byte not in (9, 10, 12, 13, 27))
    return controls / len(head) > 0.1


def default_client_factory(timeout_s: float, home=None) -> httpx.Client:
    from rinari.net import client as net_client

    # Tools carry no Rinari home: the default one (RINARI_HOME or ~/.rinari).
    return net_client(
        home,
        timeout=httpx.Timeout(timeout_s),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )


def map_status(status: int) -> WebRequestError | None:
    if status < 400:
        return None
    if status == 404:
        return WebRequestError("NOT_FOUND", "HTTP 404 (not found)", status=status)
    if status in (401, 403):
        return WebRequestError(
            "PERMISSION_DENIED", f"HTTP {status} (authentication/forbidden)", status=status
        )
    if status == 429:
        return WebRequestError(
            "RATE_LIMITED", "HTTP 429 (rate limited)", retryable=True, status=status
        )
    if status >= 500:
        return WebRequestError(
            "NETWORK_ERROR", f"HTTP {status} (server error)", retryable=True, status=status
        )
    return WebRequestError("NOT_FOUND", f"HTTP {status}", status=status)


def fetch(
    url: str,
    *,
    client_factory: Any = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> Fetched:
    """GET `url` with a bounded body; redirect-following is transport-level."""
    client = client_factory() if client_factory is not None else default_client_factory(timeout_s)
    started = time.monotonic()
    try:
        response, body, truncated = _read_bounded(client, url)
    except httpx.TimeoutException as exc:
        raise WebRequestError(
            "TIMEOUT",
            f"Request timed out after {timeout_s:.0f}s: {exc.__class__.__name__}",
            retryable=True,
        ) from exc
    except httpx.ConnectError as exc:
        raise WebRequestError(
            "NETWORK_ERROR", f"Connection failed: {exc.__class__.__name__}", retryable=True
        ) from exc
    except WebRequestError:
        raise
    except httpx.HTTPError as exc:
        raise WebRequestError(
            "NETWORK_ERROR", f"Request failed: {exc.__class__.__name__}", retryable=True
        ) from exc
    finally:
        client.close()
    return Fetched(
        url=url,
        final_url=str(response.url),
        status=response.status_code,
        content_type=response.headers.get("content-type", ""),
        body=bytes(body),
        truncated=truncated,
        elapsed_ms=(time.monotonic() - started) * 1000,
    )


@dataclass(frozen=True, slots=True)
class Downloaded:
    url: str
    final_url: str
    status: int
    content_type: str
    path: Path
    bytes: int
    sha256: str
    elapsed_ms: float
    #: The file name the server gave (Content-Disposition), if any.
    filename: str = ""


def disposition_name(header: str) -> str:
    """The file name of a Content-Disposition header (`filename*` first), or ""."""
    from email.message import Message

    if not header:
        return ""
    message = Message()
    message["content-disposition"] = header
    name = message.get_filename() or ""
    return name.replace("\\", "/").rsplit("/", 1)[-1].strip()


def download_to(
    url: str,
    directory: Path,
    name_for: Callable[[str, str], str],
    *,
    client_factory: Any = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = DOWNLOAD_MAX_BYTES,
    is_cancelled: Callable[[], bool] | None = None,
) -> Downloaded:
    """Stream `url` into a file in `directory`, never holding it in memory.

    The body is decoded (Content-Encoding undone) and hashed as it is
    written. Past `max_bytes` the partial file is removed and the error says
    the limit. `name_for(final_url, sha256)` names the finished file.
    """
    client = client_factory() if client_factory is not None else default_client_factory(timeout_s)
    started = time.monotonic()
    directory.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with client.stream("GET", url) as response:
            error = map_status(response.status_code)
            if error is not None:
                raise error
            digest = hashlib.sha256()
            size = 0
            with tempfile.NamedTemporaryFile(
                dir=directory, prefix=".download-", delete=False
            ) as handle:
                temporary = Path(handle.name)
                for chunk in response.iter_bytes(DOWNLOAD_CHUNK_BYTES):
                    if is_cancelled is not None and is_cancelled():
                        raise WebRequestError("CANCELLED", "Download cancelled")
                    size += len(chunk)
                    if size > max_bytes:
                        raise WebRequestError(
                            "RESOURCE_EXHAUSTED",
                            f"Download is larger than the {max_bytes // (1024 * 1024)} MiB limit; "
                            "nothing was kept.",
                        )
                    digest.update(chunk)
                    handle.write(chunk)
            sha256 = digest.hexdigest()
            target = directory / name_for(str(response.url), sha256)
            os.replace(temporary, target)
            temporary = None
            return Downloaded(
                url=url,
                final_url=str(response.url),
                status=response.status_code,
                content_type=response.headers.get("content-type", ""),
                path=target,
                bytes=size,
                sha256=sha256,
                elapsed_ms=(time.monotonic() - started) * 1000,
                filename=disposition_name(response.headers.get("content-disposition", "")),
            )
    except httpx.TimeoutException as exc:
        raise WebRequestError(
            "TIMEOUT",
            f"Download timed out after {timeout_s:.0f}s without data: {exc.__class__.__name__}",
            retryable=True,
        ) from exc
    except httpx.HTTPError as exc:
        raise WebRequestError(
            "NETWORK_ERROR", f"Download failed: {exc.__class__.__name__}", retryable=True
        ) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        client.close()


def _read_bounded(client: httpx.Client, url: str) -> tuple[httpx.Response, bytes, bool]:
    """Stream the decoded body, capping at MAX_RESPONSE_BYTES.

    `iter_bytes` undoes the Content-Encoding (gzip, deflate, and br/zstd when
    their decoders are installed), so the cap applies to what the tool reads.
    A compression bomb stops at the cap too: decoding is per network chunk.

    NOTE: 4xx/5xx are mapped by the caller after the read; error pages are
    small in practice, so the cap behavior is identical for both paths.
    """
    error: WebRequestError | None
    with client.stream("GET", url) as response:
        error = map_status(response.status_code)
        if error is not None:
            raise error
        if response.is_stream_consumed:
            raw = response.content
            return response, raw[:MAX_RESPONSE_BYTES], len(raw) > MAX_RESPONSE_BYTES
        body = bytearray()
        truncated = False
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                truncated = True
                break
    return response, bytes(body[:MAX_RESPONSE_BYTES]), truncated


# -- search --------------------------------------------------------------------


class _SearchParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self._current: dict | None = None
        self._field: str | None = None
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag != "a":
            return
        attr = dict(attrs)
        classes = attr.get("class") or ""
        if "result__a" in classes:
            self._flush()
            self._current = {"href": attr.get("href") or "", "title": [], "snippet": []}
            self._field = "title"
            self._buffer = []
        elif "result__snippet" in classes and self._current is not None:
            self._field = "snippet"
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._field is None:
            return
        text = " ".join("".join(self._buffer).split())
        if self._current is not None and text:
            self._current[self._field].append(text)
        if self._field == "snippet":
            self._flush()
        self._field = None

    def handle_data(self, data: str) -> None:
        if self._field is not None:
            self._buffer.append(data)

    def _flush(self) -> None:
        if self._current is not None:
            self.results.append(self._current)
            self._current = None

    def close(self) -> None:
        super().close()
        self._flush()


_SEARCH_UDDG_RE = re.compile(r"uddg=([^&]+)")


def _result_url(href: str) -> str:
    href = _result_url_base(href)
    match = _SEARCH_UDDG_RE.search(href)
    if match:
        href = unquote(match.group(1))
    return href if href.startswith(("http://", "https://")) else ""


def _result_url_base(href: str) -> str:
    if href.startswith(("http://", "https://")):
        return href
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        return urljoin(SEARCH_ENDPOINT, href)
    return href


def search(
    query: str,
    *,
    client_factory: Any = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_results: int = SEARCH_MAX_RESULTS_DEFAULT,
) -> list[dict]:
    """Keyless DuckDuckGo HTML search; returns bounded {title,url,snippet}."""
    max_results = max(1, min(int(max_results), SEARCH_MAX_RESULTS_LIMIT))
    client = client_factory() if client_factory is not None else default_client_factory(timeout_s)
    try:
        response = client.get(SEARCH_ENDPOINT, params={"q": query})
    except httpx.TimeoutException as exc:
        raise WebRequestError(
            "TIMEOUT", f"Search timed out: {exc.__class__.__name__}", retryable=True
        ) from exc
    except httpx.ConnectError as exc:
        raise WebRequestError(
            "NETWORK_ERROR", f"Connection failed: {exc.__class__.__name__}", retryable=True
        ) from exc
    except httpx.HTTPError as exc:
        raise WebRequestError(
            "NETWORK_ERROR", f"Search failed: {exc.__class__.__name__}", retryable=True
        ) from exc
    finally:
        client.close()
    error = map_status(response.status_code)
    if error is not None:
        raise error
    parser = _SearchParser()
    parser.feed(response.text)
    parser.close()
    results: list[dict] = []
    for entry in parser.results:
        href = _result_url(entry["href"].strip())
        if not href:
            continue
        title = " ".join(" ".join(entry["title"]).split()) if entry["title"] else ""
        snippet = " ".join(" ".join(entry["snippet"]).split()) if entry["snippet"] else ""
        results.append({"title": title, "url": href, "snippet": snippet[:300]})
        if len(results) >= max_results:
            break
    return results


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "MAX_RESPONSE_BYTES",
    "SEARCH_ENDPOINT",
    "Fetched",
    "WebRequestError",
    "default_client_factory",
    "fetch",
    "map_status",
    "search",
]
