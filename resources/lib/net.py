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
import socket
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


class _HTTPConnection(http.client.HTTPConnection):
    """An HTTP connection that another thread can abort in every phase.

    http.client publishes a socket only after the connect or the TLS handshake
    ends, and close() does not wake a thread that waits on the socket. This
    class publishes each socket before the wait, and abort() shuts the socket
    down. http.client sets TCP_NODELAY.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = self._dial
        self._wire = None
        self.aborted = False

    def _publish(self, sock):
        # Publish first, check second: abort() sets the flag first and reads the socket second.
        self._wire = sock
        if self.aborted:
            sock.close()
            raise ConnectionAbortedError('The connection was aborted')

    def _dial(self, address, timeout, source_address=None):
        error = None
        for family, kind, proto, _, target in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            sock = socket.socket(family, kind, proto)
            self._publish(sock)
            try:
                sock.settimeout(timeout)
                sock.connect(target)
                return sock
            except OSError as exc:
                error = exc
                sock.close()
        raise error or OSError('No address for %s' % address[0])

    def abort(self):
        """Wake the thread that uses this connection; that thread closes the socket."""
        self.aborted = True
        sock = self._wire
        if sock is None:
            return
        try:
            # SSLSocket.shutdown() would drop the TLS state while the other thread uses that state.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            sock.close()  # Not connected yet: the connect call then fails at once.


class _HTTPSConnection(_HTTPConnection, http.client.HTTPSConnection):
    def connect(self):
        http.client.HTTPConnection.connect(self)
        self.sock = _SSL_CONTEXT.wrap_socket(
            self.sock, server_hostname=self.host, do_handshake_on_connect=False)
        self._publish(self.sock)
        self.sock.do_handshake()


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
        return _HTTPSConnection(host, port, timeout=timeout, context=_SSL_CONTEXT)
    return _HTTPConnection(host, port, timeout=timeout)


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
    if conn.aborted or response.will_close or response.version != 11 or 'close' in connection_header:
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


def _send_once(method, scheme, host, port, target, data, headers, timeout, idempotent,
               on_connection=None, on_release=None):
    key = (scheme, host, port)
    for attempt in range(2):
        if attempt == 0:
            conn, reused = _acquire(scheme, host, port, timeout)
        else:
            conn, reused = _open_connection(scheme, host, port, timeout), False
        written = False
        detached = False

        def detach():
            nonlocal detached
            if not detached and on_release is not None:
                detached = True
                on_release(conn)

        try:
            if on_connection is not None:
                on_connection(conn)
                if conn.aborted:
                    raise ConnectionAbortedError('The connection was aborted')
            conn.request(method, target, body=data, headers=headers)
            written = True
            response = conn.getresponse()
            raw = response.read()
        except _STALE_ERRORS as exc:
            detach()
            _close_quietly(conn)
            # The server can have run a written request: send a request again only if repeats are harmless.
            if reused and attempt == 0 and not conn.aborted and (idempotent or not written):
                continue
            raise urllib.error.URLError(exc)
        except http.client.HTTPException as exc:
            detach()
            _close_quietly(conn)
            raise urllib.error.URLError(exc)
        except BaseException:
            detach()
            _close_quietly(conn)
            raise
        status = response.status
        reason = response.reason
        resp_headers = response.headers
        encoding = response.getheader('Content-Encoding')
        detach()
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


def request(method, url, data=None, headers=None, timeout=15, idempotent=False,
            on_connection=None, on_release=None):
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
            method, scheme, host, port, target, data, req_headers, timeout, idempotent,
            on_connection=on_connection, on_release=on_release)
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


def warm(url, timeout=5):
    """Put a connected socket for the host of url into the pool.

    Return True for a new connection. Return False when the pool already has a
    fresh connection, or when the connect fails: a later request then connects.
    """
    try:
        scheme, host, port, _ = _parse_url(url)
        pool = _pool_for((scheme, host, port))
        now = time.monotonic()
        with pool.mutex:
            if any(now - last_used < _IDLE_TIMEOUT - 30 for _, last_used in pool.queue):
                return False
        conn = _open_connection(scheme, host, port, timeout)
        try:
            conn.connect()
            pool.put_nowait((conn, time.monotonic()))
        except BaseException:
            _close_quietly(conn)
            raise
    except (OSError, ValueError, http.client.HTTPException, queue.Full):
        return False
    return True


def open_stream(url, headers=None, timeout=15, use_pool=True, on_connection=None):
    """Send a GET and return (status, reason, headers, response, release) before the body.

    Redirects and the content encoding are left to the caller. The caller calls
    release(reusable) once. The connection returns to the pool only when
    reusable is true and the body was read to the end.
    on_connection(conn) runs before each connect or send, so another thread
    can call conn.abort() at any time.
    """
    scheme, host, port, target = _parse_url(url)
    key = (scheme, host, port)
    req_headers = _prepare_headers(headers)
    for attempt in range(2):
        if use_pool and attempt == 0:
            conn, reused = _acquire(scheme, host, port, timeout)
        else:
            conn, reused = _open_connection(scheme, host, port, timeout), False
        try:
            if on_connection is not None:
                on_connection(conn)
                if conn.aborted:
                    raise ConnectionAbortedError('The connection was aborted')
            conn.request('GET', target, headers=req_headers)
            response = conn.getresponse()
        except _STALE_ERRORS as exc:
            _close_quietly(conn)
            if reused and not conn.aborted:
                continue
            raise urllib.error.URLError(exc)
        except http.client.HTTPException as exc:
            _close_quietly(conn)
            raise urllib.error.URLError(exc)
        except BaseException:
            _close_quietly(conn)
            raise

        def release(reusable):
            # read1() closes the response after a truncated body too, so only the length is proof.
            complete = response.length == 0
            response.close()
            if reusable and complete and not conn.aborted:
                _release(key, conn, response)
            else:
                _close_quietly(conn)

        return response.status, response.reason, response.headers, response, release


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
