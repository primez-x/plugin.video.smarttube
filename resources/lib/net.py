# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - stdlib HTTP/1.1 keep-alive connection pool.

    Pools persistent HTTP and HTTPS connections per host with a shared
    SSLContext, gzip compression, bounded GET redirects and one retry
    when a pooled keep-alive socket closes before the next request. After
    the request is written, the retry applies only to idempotent requests.

    SPDX-License-Identifier: GPL-2.0-only
"""

import gzip
import http.client
import io
import queue
import ssl
import threading
import time
import urllib.error
import urllib.parse
import zlib


# One idle socket per host for each concurrent DeArrow worker.
_POOL_SIZE = 16
# Close an idle socket before a server does. YouTube's front ends keep an idle
# client connection for 610 s; a server that closes sooner (nginx: 75 s) sends
# a FIN, and the stale-socket retry below sends the request again on a new
# connection. 300 s covers the clicks of one browse session and the 5-minute
# Live now refresh, and stays far below the NAT idle limit of RFC 5382 (124 min),
# so a silently dropped mapping does not hang a request.
_IDLE_TIMEOUT = 300.0
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_SAFE_METHODS = frozenset(('GET', 'HEAD', 'OPTIONS'))
_STALE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)

_SSL_CONTEXT = ssl.create_default_context()
_POOLS = {}
_POOLS_LOCK = threading.Lock()


def _pool_for(key):
    pool = _POOLS.get(key)
    if pool is None:
        with _POOLS_LOCK:
            pool = _POOLS.get(key)
            if pool is None:
                pool = queue.LifoQueue(maxsize=_POOL_SIZE)
                _POOLS[key] = pool
    return pool


def _open_connection(scheme, host, port, timeout):
    if scheme == 'https':
        return http.client.HTTPSConnection(
            host, port, timeout=timeout, context=_SSL_CONTEXT)
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _acquire(scheme, host, port, timeout):
    pool = _pool_for((scheme, host, port))
    now = time.monotonic()
    while True:
        try:
            conn, last_used = pool.get_nowait()
        except queue.Empty:
            return _open_connection(scheme, host, port, timeout), False
        if now - last_used > _IDLE_TIMEOUT or conn.sock is None:
            _close_quietly(conn)
            continue
        conn.timeout = timeout
        try:
            conn.sock.settimeout(timeout)
        except OSError:
            _close_quietly(conn)
            continue
        return conn, True


def _release(key, conn, response):
    connection_header = (response.getheader('Connection') or '').lower()
    if response.will_close or response.version != 11 or 'close' in connection_header:
        _close_quietly(conn)
        return
    try:
        _pool_for(key).put_nowait((conn, time.monotonic()))
    except queue.Full:
        _close_quietly(conn)


def _close_quietly(conn):
    try:
        conn.close()
    except Exception:
        pass


def _prepare_headers(headers):
    result = dict(headers or {})
    lowered = {name.lower() for name in result}
    if 'accept-encoding' not in lowered:
        result['Accept-Encoding'] = 'gzip'
    if 'connection' not in lowered:
        result['Connection'] = 'keep-alive'
    return result


def _decompress(raw, encoding):
    if not raw:
        return raw
    kind = (encoding or '').strip().lower()
    if kind in ('gzip', 'x-gzip'):
        return gzip.decompress(raw)
    if kind == 'deflate':
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def _parse_url(url):
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ('http', 'https') or not parts.hostname:
        raise urllib.error.URLError('Unsupported URL: %s' % url)
    port = parts.port or (443 if scheme == 'https' else 80)
    target = parts.path or '/'
    if parts.query:
        target += '?' + parts.query
    return scheme, parts.hostname, port, target


def _send_once(method, scheme, host, port, target, data, headers, timeout, idempotent):
    key = (scheme, host, port)
    for attempt in range(2):
        if attempt == 0:
            conn, reused = _acquire(scheme, host, port, timeout)
        else:
            conn, reused = _open_connection(scheme, host, port, timeout), False
        written = False
        try:
            conn.request(method, target, body=data, headers=headers)
            written = True
            response = conn.getresponse()
            raw = response.read()
        except _STALE_ERRORS as exc:
            _close_quietly(conn)
            # The server can have run a written request: send a request again only if repeats are harmless.
            if reused and attempt == 0 and (idempotent or not written):
                continue
            raise urllib.error.URLError(exc)
        except http.client.HTTPException as exc:
            _close_quietly(conn)
            raise urllib.error.URLError(exc)
        except BaseException:
            _close_quietly(conn)
            raise
        status = response.status
        reason = response.reason
        resp_headers = response.headers
        encoding = response.getheader('Content-Encoding')
        _release(key, conn, response)
        try:
            body = _decompress(raw, encoding)
        except (EOFError, zlib.error) as exc:
            raise urllib.error.URLError(exc)
        return status, reason, resp_headers, body


def time_left(deadline, limit):
    """Return the request timeout: limit seconds, cut to the time left before deadline.

    deadline is a time.monotonic() value or None. A passed deadline raises
    TimeoutError, so no request starts after the deadline.
    """
    if deadline is None:
        return limit
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('The deadline passed')
    return min(limit, left)


def request(method, url, data=None, headers=None, timeout=15, idempotent=False):
    """Send an HTTP/HTTPS request through the shared keep-alive pool.

    idempotent=True marks a request that is safe to send twice, for example
    a read-only POST. GET, HEAD and OPTIONS are always idempotent.
    """
    method = method.upper()
    idempotent = idempotent or method in _SAFE_METHODS
    req_headers = _prepare_headers(headers)
    current_url = url
    for redirects in range(_MAX_REDIRECTS + 1):
        scheme, host, port, target = _parse_url(current_url)
        status, reason, resp_headers, body = _send_once(
            method, scheme, host, port, target, data, req_headers, timeout, idempotent)
        if method == 'GET' and status in _REDIRECT_STATUSES:
            location = resp_headers.get('Location')
            if location and redirects < _MAX_REDIRECTS:
                next_url = urllib.parse.urljoin(current_url, location)
                next_scheme, next_host, next_port, _ = _parse_url(next_url)
                if (next_scheme, next_host, next_port) != (scheme, host, port):
                    req_headers = {
                        name: value for name, value in req_headers.items()
                        if name.lower() not in ('authorization', 'cookie')
                    }
                current_url = next_url
                continue
        if 200 <= status < 300:
            return body
        raise urllib.error.HTTPError(
            current_url, status, reason, resp_headers, io.BytesIO(body))


def close_all():
    """Close every idle pooled connection across all hosts."""
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        while True:
            try:
                conn, _ = pool.get_nowait()
            except queue.Empty:
                break
            _close_quietly(conn)
