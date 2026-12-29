"""Plain HTTP and file helpers shared by the catalog and image loaders (run in worker threads)."""

from __future__ import annotations

import hashlib
import http.client
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib


def user_agent() -> str:
    try:
        from .config import VERSION
    except ImportError:
        VERSION = "dev"
    return f"Artwaita/{VERSION} (+https://github.com/TamikHui/artwaita)"


class _NoDowngrade(urllib.request.HTTPRedirectHandler):
    """urllib follows a redirect from https to http without a word; here that is an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl)).scheme
        if urllib.parse.urlsplit(req.full_url).scheme == "https" and target != "https":
            raise urllib.error.HTTPError(req.full_url, code, f"redirected from https to {target}: refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_NoDowngrade)


class TruncatedError(ConnectionError):
    """The connection ended before the whole body had arrived.

    Python hands back a short body without a word when the server hangs up after fewer bytes than its
    Content-Length promised, and a half picture can be decoded and cached for good. This is a ConnectionError, so
    everything that already treats a dropped connection as a reason to try again treats this one the same way."""


def _check_complete(declared: str, received: int) -> None:
    """`declared` is the Content-Length header as sent (bytes on the wire, before any gzip is unpacked)."""
    if declared.isdigit() and received != int(declared):
        raise TruncatedError(f"the connection ended after {received} of {declared} bytes")

MAX_BODY_BYTES = 16 << 20  # no answer of the API or the image server comes near this: a page is well under 1 MB


def fetch(
    url: str, accept: str, timeout: float, referer: str | None = None, max_bytes: int = MAX_BODY_BYTES
) -> bytes:
    """GET `url` and return the body, unpacked. Raises ValueError if the body is bigger than `max_bytes`,
    either as it arrives or once unpacked (a few kilobytes of gzip can stand for gigabytes), and TruncatedError
    (a ConnectionError) if the connection ends before the whole body has arrived."""
    ua = user_agent()
    headers = {
        "User-Agent": ua,
        "AIC-User-Agent": ua,  # courtesy header asked for by the museum API docs
        "Accept": accept,
        "Accept-Encoding": "gzip",
    }
    if referer:
        headers["Referer"] = referer
    with _opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        declared = resp.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ValueError(f"the answer is {declared} bytes, more than the {max_bytes} allowed")
        try:
            body = resp.read(max_bytes + 1)
        except http.client.IncompleteRead as exc:  # a chunked answer that stopped before its last chunk
            raise TruncatedError(f"the connection ended after {len(exc.partial)} bytes") from exc
        if len(body) > max_bytes:
            raise ValueError(f"the answer is bigger than the {max_bytes} bytes allowed")
        _check_complete(declared, len(body))
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            unpacker = zlib.decompressobj(wbits=31)  # 31: a gzip wrapper
            unpacked = unpacker.decompress(body, max_bytes + 1)
            if len(unpacked) > max_bytes or unpacker.unconsumed_tail:
                raise ValueError(f"the answer is bigger than the {max_bytes} bytes allowed once unpacked")
            if not unpacker.eof:
                raise EOFError("the compressed answer ended early")
            body = unpacked
        return body


def download(url: str, dest: str, timeout: float, max_bytes: int) -> tuple[str, int]:
    """Stream a file to `dest` without interpreting it. Returns (SHA-256 as hex, size in bytes).

    Raises ValueError as soon as the file turns out bigger than `max_bytes`, and TruncatedError if the connection
    ends before the whole file has arrived (the file at `dest` is then incomplete: the caller removes it)."""
    headers = {"User-Agent": user_agent(), "Accept": "application/octet-stream"}  # no Accept-Encoding: bytes as stored
    digest = hashlib.sha256()
    size = 0
    with _opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        declared = resp.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ValueError(f"the file is {declared} bytes, more than the {max_bytes} allowed")
        with open(dest, "wb") as out:
            while True:
                try:
                    chunk = resp.read(1 << 16)
                except http.client.IncompleteRead as exc:
                    raise TruncatedError(f"the connection ended after {size + len(exc.partial)} bytes") from exc
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError(f"the file is bigger than the {max_bytes} bytes allowed")
                digest.update(chunk)
                out.write(chunk)
        _check_complete(declared, size)
    return digest.hexdigest(), size


class Cancelled(Exception):
    """The caller asked for the download to stop."""


def download_resumable(
    url: str, dest: str, timeout: float, max_bytes: int, *, progress=None, cancelled=None
) -> tuple[str, int]:
    """Like download(), but it goes on where an earlier try stopped, and it can be stopped.

    If a file is already at `dest` it is taken for the beginning of the one that is wanted, and only the rest is
    asked for (a Range request). A server that sends the whole file again is handled too. Returns (SHA-256 of the
    whole file as hex, its size). `progress(bytes_so_far)` is called as the file arrives, `cancelled()` is asked for
    every block and Cancelled is raised if it says yes. When the connection fails the half file is left where it is, so
    that the next try can use it; only the caller knows whether it is good (a wrong checksum is for it to see)."""
    have = os.path.getsize(dest) if os.path.exists(dest) else 0
    for attempt in (0, 1):
        digest = hashlib.sha256()
        if have:
            with open(dest, "rb") as old:
                for block in iter(lambda: old.read(1 << 20), b""):
                    digest.update(block)
        headers = {"User-Agent": user_agent(), "Accept": "application/octet-stream"}
        if have:
            headers["Range"] = f"bytes={have}-"
        try:
            resp = _opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and have and attempt == 0:
                if exc.headers is not None and exc.headers.get("Content-Range", "") == f"bytes */{have}":
                    # "Nothing is left to send": the file is whole (the last try ended after the last byte but
                    # before the caller could use it). Start over only when the sizes differ.
                    if have > max_bytes:
                        raise ValueError(f"the file is {have} bytes, more than the {max_bytes} allowed")
                    if progress is not None:
                        progress(have)
                    return digest.hexdigest(), have
                have = 0  # the half file is not a part of what the server has
                os.remove(dest)
                continue
            raise
        break
    with resp:
        resume = bool(have) and getattr(resp, "status", 200) == 206 and resp.headers.get("Content-Range", "").startswith(
            f"bytes {have}-"
        )
        if have and not resume:  # the server ignored the range and sends the file from its first byte
            have = 0
            digest = hashlib.sha256()
        declared = resp.headers.get("Content-Length", "")
        if declared.isdigit() and have + int(declared) > max_bytes:
            raise ValueError(f"the file is {have + int(declared)} bytes, more than the {max_bytes} allowed")
        size = have
        with open(dest, "ab" if resume else "wb") as out:
            while True:
                if cancelled is not None and cancelled():
                    raise Cancelled()
                try:
                    chunk = resp.read(1 << 16)
                except http.client.IncompleteRead as exc:
                    out.write(exc.partial)
                    raise TruncatedError(f"the connection ended after {size + len(exc.partial)} bytes") from exc
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError(f"the file is bigger than the {max_bytes} bytes allowed")
                digest.update(chunk)
                out.write(chunk)
                if progress is not None:
                    progress(size)
        _check_complete(declared, size - have)
    return digest.hexdigest(), size


TEMP_SUFFIX = ".tmp"


def write_atomic(path: str, payload: bytes) -> None:
    """Write `path` so that nobody ever reads half of it.

    The bytes go to a temporary file of their own (mkstemp: a name no other thread or process gets), which then
    replaces `path`. Two writers of the same path, such as the prefetch and a card that scrolled into view,
    used to share one temporary name and could write into the same file at once. Raises OSError."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".", suffix=TEMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def remove_stale_temp(directory: str, older_than_s: float = 3600) -> int:
    """Delete temporary files that a crash left behind (a write takes seconds, so an hour is stale).

    Returns how many were removed."""
    removed, limit = 0, time.time() - older_than_s
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.endswith(TEMP_SUFFIX) and entry.is_file(follow_symlinks=False):
                    try:
                        if entry.stat().st_mtime < limit:
                            os.remove(entry.path)
                            removed += 1
                    except OSError:
                        pass
    except OSError:
        pass
    return removed
