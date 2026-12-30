# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - DASH manifests from YouTube adaptive formats.

    YouTube gives the player clients separate audio and video files with
    byte ranges for the index of each file. One static MPD lists them so
    inputstream.adaptive can play up to 4K and HDR.

    inputstream.adaptive seeks a WebM stream only to the start of a chunk
    but an MP4 stream to the exact sample, and the first video stream sets
    the time that later streams seek to. So video comes first and audio is
    MP4 only; otherwise audio starts seconds before video after a seek.

    inputstream.adaptive reads a manifest only over HTTP, so the service
    serves the manifests on the loopback address.

    A PrefetchSession downloads the start of the first video and audio stream
    while Kodi still opens the player. The manifest of a session points at the
    loopback server, which serves the downloaded start and redirects every
    later request to YouTube.

    SPDX-License-Identifier: GPL-2.0-only
"""

from concurrent.futures import ThreadPoolExecutor
import errno
import html
import http.client
import json
import os
import re
import select
import selectors
import socket
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import net

HDR_TRANSFERS = ('COLOR_TRANSFER_CHARACTERISTICS_SMPTEST2084',
                 'COLOR_TRANSFER_CHARACTERISTICS_ARIB_STD_B67')


# 18 digits fit a 64 bit byte offset or duration
def _int(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 18


def _digits(value):
    return _int(value) or (isinstance(value, str) and value.isascii() and value.isdigit()
                           and len(value) <= 18)


def _byte_range(value):
    return (isinstance(value, dict) and _digits(value.get('start')) and _digits(value.get('end'))
            and int(value['start']) <= int(value['end']))


# The characters that XML 1.0 allows
_XML_TEXT = re.compile('[\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]*\\Z')


def _text(value):
    return isinstance(value, str) and _XML_TEXT.match(value) is not None


# xml.sax.saxutils imports urllib.request, a slow import on a cold interpreter.
# A literal tab, line feed or carriage return in an attribute reads back as a
# space, so these characters stay character references, as in quoteattr.
_ATTRIBUTE_WHITESPACE = str.maketrans({'\t': '&#9;', '\n': '&#10;', '\r': '&#13;'})


def _attribute(value):
    """Return value as a quoted XML attribute value."""
    return '"%s"' % html.escape(value).translate(_ATTRIBUTE_WHITESPACE)


def _text_node(value):
    """Return value as XML element text: escape &, < and >."""
    return html.escape(value, quote=False)


def _usable(fmt):
    """Check every field the manifest reads: YouTube data is untrusted."""
    if not isinstance(fmt, dict) or fmt.get('isDrc'):
        return False
    if not (_int(fmt.get('itag')) and _text(fmt.get('url')) and fmt['url']
            and _text(fmt.get('mimeType')) and fmt['mimeType']):
        return False
    if not all(_byte_range(fmt.get(key)) for key in ('initRange', 'indexRange')):
        return False
    if not all(fmt.get(key) is None or _int(fmt[key])
               for key in ('height', 'width', 'fps', 'bitrate', 'audioChannels')):
        return False
    if not all(fmt.get(key) in (None, '') or _digits(fmt[key])
               for key in ('approxDurationMs', 'audioSampleRate')):
        return False
    track = fmt.get('audioTrack')
    if track is not None and not (isinstance(track, dict) and all(
            track.get(key) is None or _text(track[key]) for key in ('id', 'displayName'))):
        return False
    return fmt.get('colorInfo') is None or isinstance(fmt['colorInfo'], dict)


def _mime(fmt):
    mime, _, rest = fmt['mimeType'].partition(';')
    return mime.strip(), rest.partition('codecs=')[2].strip().strip('"')


def _range(value):
    return '%s-%s' % (value['start'], value['end'])


def _hdr(fmt):
    return (fmt.get('colorInfo') or {}).get('transferCharacteristics') in HDR_TRANSFERS


def _video_set(formats, hdr):
    """VP9 when present (HDR only with an HDR display), else H.264; one frame rate."""
    videos = [fmt for fmt in formats if _mime(fmt)[0].startswith('video/') and fmt.get('height')]
    vp9 = [fmt for fmt in videos if _mime(fmt)[1].startswith(('vp9', 'vp09'))]
    hdr_vp9 = [fmt for fmt in vp9 if _hdr(fmt)]
    if hdr and hdr_vp9:
        chosen = hdr_vp9
    else:
        chosen = [fmt for fmt in vp9 if not _hdr(fmt)] or [
            fmt for fmt in videos if _mime(fmt)[1].startswith('avc1')]
    if not chosen:
        return []
    fps = max(fmt.get('fps') or 0 for fmt in chosen)
    chosen = [fmt for fmt in chosen if (fmt.get('fps') or 0) == fps]
    return sorted(chosen, key=lambda fmt: (fmt['height'], fmt.get('bitrate') or 0), reverse=True)


def _audio_sets(formats):
    """The best MP4 audio per track; the default track first."""
    best = {}
    for fmt in formats:
        if _mime(fmt)[0] != 'audio/mp4':
            continue
        track = fmt.get('audioTrack') or {}
        key = track.get('id') or ''
        if key not in best or (fmt.get('bitrate') or 0) > (best[key].get('bitrate') or 0):
            best[key] = fmt
    return sorted(best.values(), key=lambda fmt: (
        not (fmt.get('audioTrack') or {}).get('audioIsDefault', True),
        (fmt.get('audioTrack') or {}).get('id') or ''))


def _representation(fmt, url):
    mime, codecs = _mime(fmt)
    attributes = {'id': fmt['itag'], 'codecs': codecs, 'bandwidth': fmt.get('bitrate') or 0}
    if mime.startswith('video/'):
        attributes.update(width=fmt.get('width') or 0, height=fmt['height'], frameRate=fmt.get('fps') or 0)
    else:
        attributes['audioSamplingRate'] = fmt.get('audioSampleRate') or 44100
    lines = ['   <Representation %s>' % ' '.join(
        '%s=%s' % (name, _attribute(str(value))) for name, value in attributes.items())]
    if mime.startswith('audio/'):
        lines.append('    <AudioChannelConfiguration schemeIdUri='
                     '"urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="%d"/>'
                     % (fmt.get('audioChannels') or 2))
    lines += ['    <BaseURL>%s</BaseURL>' % _text_node(url),
              '    <SegmentBase indexRange="%s">' % _range(fmt['indexRange']),
              '     <Initialization range="%s"/>' % _range(fmt['initRange']),
              '    </SegmentBase>',
              '   </Representation>']
    return lines


def _streams(formats, hdr):
    """Return the video formats and the audio formats of the manifest, best or default first."""
    formats = sorted((fmt for fmt in formats or [] if _usable(fmt)),
                     key=lambda fmt: (fmt['itag'], fmt['url']))
    return _video_set(formats, hdr), _audio_sets(formats)


def manifest(formats, hdr=False):
    """Return a static MPD for the adaptive formats, or None without video and MP4 audio."""
    videos, audios = _streams(formats, hdr)
    if not videos or not audios:
        return None
    return _mpd(videos, audios, [fmt['url'] for fmt in videos + audios])


def _mpd(videos, audios, urls):
    """Return the MPD; urls has one BaseURL per format, videos first."""
    urls = iter(urls)
    duration = divmod(max(int(fmt.get('approxDurationMs') or 0) for fmt in videos + audios), 1000)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" minBufferTime="PT1.5S"'
             ' mediaPresentationDuration="PT%d.%03dS" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">'
             % duration,
             ' <Period>',
             '  <AdaptationSet contentType="video" mimeType=%s subsegmentAlignment="true">'
             % _attribute(_mime(videos[0])[0])]
    for fmt in videos:
        lines += _representation(fmt, next(urls))
    lines.append('  </AdaptationSet>')
    for index, fmt in enumerate(audios):
        track = fmt.get('audioTrack') or {}
        attributes = ' contentType="audio" mimeType="audio/mp4"'
        if track.get('id'):
            # name and original are inputstream.adaptive attributes.
            attributes += ' lang=%s name=%s' % (
                _attribute(track['id'].partition('.')[0]), _attribute(track.get('displayName') or ''))
            if track.get('audioIsDefault'):
                attributes += ' original="true"'
        lines.append('  <AdaptationSet%s>' % attributes)
        if index == 0 and len(audios) > 1:
            lines.append('   <Role schemeIdUri="urn:mpeg:dash:role:2011" value="main"/>')
        lines += _representation(fmt, next(urls))
        lines.append('  </AdaptationSet>')
    lines += [' </Period>', '</MPD>', '']
    return '\n'.join(lines)


_MEDIA_HOST = '.googlevideo.com'


def _media_hosts(url):
    """The server in a media URL, then the other servers that the URL lists (mn, fvip)."""
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.netloc.endswith(_MEDIA_HOST):
        return ()
    query = parse_qs(parts.query)
    number, names = query.get('fvip', [''])[0], query.get('mn', [''])[0].split(',')[1:]
    return (parts.netloc,) + tuple(
        'rr%s---%s%s' % (number, name, _MEDIA_HOST) for name in names
        if re.fullmatch('[0-9]{1,3}', number) and re.fullmatch('[a-z0-9-]{1,40}', name))


def _resolve_host(host):
    try:
        return host, socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)[0]
    except OSError:
        return host, None


def _first_to_connect(hosts, timeout=2):
    """The host that accepts a TCP connection first, or the first host when none does."""
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        addresses = [entry for entry in pool.map(_resolve_host, hosts) if entry[1]]
    with selectors.DefaultSelector() as selector:
        socks = []
        try:
            for host, (family, kind, proto, _, address) in addresses:
                sock = socket.socket(family, kind, proto)
                socks.append(sock)
                sock.setblocking(False)
                if sock.connect_ex(address) in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
                    selector.register(sock, selectors.EVENT_WRITE, host)
            deadline = time.monotonic() + timeout
            while selector.get_map() and time.monotonic() < deadline:
                for key, _ in selector.select(deadline - time.monotonic()):
                    if not key.fileobj.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                        return key.data
                    selector.unregister(key.fileobj)
        finally:
            for sock in socks:
                sock.close()
    return hosts[0]


def use_fastest_server(formats):
    """Point the media URLs at the fastest server that YouTube lists for the video.

    YouTube can name an overloaded server first. inputstream.adaptive sends
    four small requests in sequence before playback starts, so each lost
    packet there delays the start.
    """
    fastest, result = {}, []
    for fmt in formats or []:
        if _usable(fmt):
            hosts = _media_hosts(fmt['url'])
            if len(hosts) > 1:
                if hosts not in fastest:
                    fastest[hosts] = _first_to_connect(hosts)
                fmt = dict(fmt, url=fmt['url'].replace(hosts[0], fastest[hosts], 1))
        result.append(fmt)
    return result


def hdr_output(mode, hdr_types, build_version):
    """True when Kodi can show HDR video from an inputstream add-on.

    Kodi 21 passes the colour data of add-on streams but never sets the HDR
    type, so the display shows HDR video as SDR with wrong colours. Kodi 22
    sets the type (xbmc commit 085c4d3, "[InputStreamAddon] Implemented HDR
    types"). A Kodi 21 build with that commit still reports 21, so the hdr
    setting 'on' skips the version check.
    """
    if mode == 'off' or not hdr_types:
        return False
    major = build_version.partition('.')[0]
    return mode == 'on' or (major.isdigit() and int(major) >= 22)


def best_stream(responses, make_dash, choose_stream, dash_served=True):
    """Return (url, kind, info, client_name) of the best stream; url is '' without one.

    responses yields (info, client_name) per player client. DASH from the
    adaptive formats of any client wins, then the first manifest, then the
    first progressive file. Each client is asked once, in order. A manifest
    stops the search when no DASH can follow: for a live video, or while the
    service serves no manifests. make_dash(info) returns a URL or ''.
    """
    # Without a stream, the first playable response gives the reason, else the last one.
    best, shown = None, (None, '')
    for info, client_name in responses:
        if not (shown[0] and shown[0]['playable']):
            shown = (info, client_name)
        if not info['playable']:
            continue
        url = '' if info.get('is_live') else make_dash(info)
        if url:
            return url, 'dash', info, client_name
        url, kind = choose_stream(info)
        is_manifest = kind in ('dash', 'hls')
        if is_manifest and (info.get('is_live') or not dash_served):
            return url, kind, info, client_name
        if url and (best is None or (is_manifest and best[1] == 'progressive')):
            best = (url, kind, info, client_name)
    return best or ('', '') + shown


def caption_vtt_url(url):
    """Ask YouTube for WebVTT: a caption URL can already name another format (fmt=srv3)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
             if name != 'fmt']
    return urlunsplit(parts._replace(query=urlencode(query + [('fmt', 'vtt')])))


def choose_initial_video(videos, max_width=0, max_height=0):
    """The representation that inputstream.adaptive starts with (ChooserDefault)."""
    limit = max_width * max_height
    fitting = [fmt for fmt in videos if (fmt.get('width') or 0) * fmt['height'] <= limit] if limit else []
    return max(fitting or videos[:1], key=lambda fmt: (fmt.get('width') or 0) * fmt['height'])


_CHUNK = 32 * 1024
# A handler that waits checks at this interval whether Kodi closed the connection.
_CLIENT_CHECK = 0.05
_UPSTREAM_TIMEOUT = 8
_CONTENT_RANGE = re.compile('bytes ([0-9]{1,18})-([0-9]{1,18})/([0-9]{1,18}|\\*)')


def _parse_content_range(header):
    """Return (start, end, total or None) for a valid bytes Content-Range header, else None."""
    match = _CONTENT_RANGE.fullmatch((header or '').strip())
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    total = None if match.group(3) == '*' else int(match.group(3))
    if end < start or (total is not None and end >= total):
        return None
    return start, end, total


class PrefetchStream(object):
    """Download the first cap_bytes of a media URL from the fastest listed server.

    Every listed server gets the same request at the same time. The first
    server that delivers min_first_bytes of the file wins: an overloaded
    server can accept a connection fast and still send no data for seconds.
    Readers get the bytes while the download runs.
    """

    def __init__(self, url, cap_bytes, min_first_bytes=1, total_hint=0, opener=None):
        self.fallback_url = url
        self.cap_bytes = min(cap_bytes, total_hint) if total_hint > 0 else cap_bytes
        self.min_first_bytes = min(self.cap_bytes, min_first_bytes)
        self.cond = threading.Condition()
        self.buf = bytearray()
        self.winner_url = self.winner_host = self.content_type = ''
        self.total_len = total_hint
        self.failed = self.done = self.cancelled = False
        self._opener = opener or net.open_stream
        self._conns = {}
        hosts = _media_hosts(url)[:4]
        urls = [url.replace(hosts[0], host, 1) for host in hosts] or [url]
        self._running = len(urls)
        self.threads = [threading.Thread(target=self._attempt, args=(candidate,), daemon=True)
                        for candidate in urls]
        for thread in self.threads:
            thread.start()

    def _lost(self, url):
        return self.cancelled or self.winner_url not in ('', url)

    def _attempt(self, url):
        release = None
        reusable = False
        try:
            def attach(conn):
                with self.cond:
                    if not self._lost(url):
                        self._conns[url] = conn
                        return
                conn.abort()

            status, _, headers, response, release = self._opener(
                url, headers={'Range': 'bytes=0-%d' % (self.cap_bytes - 1),
                              'Accept-Encoding': 'identity'},
                timeout=_UPSTREAM_TIMEOUT, on_connection=attach)
            if status in (200, 206):
                reusable = self._receive(url, status, headers, response)
        except (OSError, ValueError, http.client.HTTPException):
            pass  # Another server or the redirect to YouTube serves the request.
        finally:
            with self.cond:
                self._conns.pop(url, None)
            # Before done: the reader that continues past the cap reuses this connection.
            if release is not None:
                release(reusable)
            with self.cond:
                self._running -= 1
                if self.winner_url == url:
                    self.done = True
                elif not self._running and not self.winner_url:
                    self.failed = self.done = True
                self.cond.notify_all()

    def _receive(self, url, status, headers, response):
        """Read the body into buf; return True when the whole answer was read."""
        content_len = headers.get('Content-Length') or ''
        if status == 206:
            parsed = _parse_content_range(headers.get('Content-Range'))
            if parsed is None or parsed[0] != 0 or parsed[2] is None:
                return False
            range_end, total_len = parsed[1], parsed[2]
            expected_len = range_end + 1
            if expected_len > self.cap_bytes:
                return False
            if content_len and (not _digits(content_len) or int(content_len) != expected_len):
                return False
        else:
            if not _digits(content_len) or int(content_len) <= 0:
                return False
            total_len = int(content_len)
            expected_len = min(self.cap_bytes, total_len)
        min_needed = min(self.min_first_bytes, expected_len)
        first = bytearray()
        while len(first) < min_needed:
            chunk = response.read1(min(_CHUNK, expected_len - len(first)))
            if not chunk:
                break
            first += chunk
        if len(first) < min_needed:
            return False
        with self.cond:
            if self._lost(url):
                return False
            self.winner_url, self.winner_host = url, urlsplit(url).netloc
            self.content_type = headers.get('Content-Type') or 'application/octet-stream'
            self.total_len = total_len
            self.buf += first[:expected_len]
            losers = [conn for other, conn in self._conns.items() if other != url]
            self.cond.notify_all()
        for conn in losers:
            conn.abort()
        size = len(first)
        while size < expected_len:
            chunk = response.read1(min(_CHUNK, expected_len - size))
            with self.cond:
                if self.cancelled:
                    return False
                if not chunk:
                    return False
                self.buf += chunk
                self.cond.notify_all()
            size += len(chunk)
        return True

    def _wait(self, ready, gone):
        """Wait for ready() or the end of the download; return False when gone() is true."""
        with self.cond:
            while not (ready() or self.done):
                if gone():
                    return False
                self.cond.wait(_CLIENT_CHECK)
        return True

    def wait_winner(self, gone=lambda: False):
        """Wait for a winner or a failure; return False when the client is gone."""
        return self._wait(lambda: self.winner_url, gone)

    def read(self, start, end, gone=lambda: False):
        """Return the bytes from start to end (exclusive) that are here, after a wait for one.

        b'' means that the download ended before start; None means that the client is gone.
        """
        if not self._wait(lambda: len(self.buf) > start, gone):
            return None
        with self.cond:
            return bytes(self.buf[start:end])

    def cancel(self):
        """Stop the download and free the bytes; later requests go to YouTube."""
        with self.cond:
            self.cancelled = self.done = True
            self.buf = bytearray()
            conns = list(self._conns.values())
            self.cond.notify_all()
        for conn in conns:
            conn.abort()


class PrefetchSession(object):
    """The manifest, the first bytes and the captions of one video on the loopback server.

    inputstream.adaptive sends every media request of the whole playback to the
    session, so the URLs stay valid after the prefetched bytes are gone.
    """

    def __init__(self, video_id, videos, audios, port, initial, captions, opener):
        self.token = os.urandom(12).hex()
        self.name = manifest_name(video_id)
        self.created = time.monotonic()
        self.opened = False
        self.cancelled = False
        self._lock = threading.Lock()
        self._conns = set()
        self.formats = videos + audios
        root = 'http://%s:%d' % (ManifestServer.address, port)
        self.url = '%s/p/%s/%s' % (root, self.token, self.name)
        keys = {id(initial): 'v', id(audios[0]): 'a'}
        self.mpd = _mpd(videos, audios, [
            '%s/m/%s/%s' % (root, self.token, keys[id(fmt)]) if id(fmt) in keys
            else '%s/r/%s/%d' % (root, self.token, index)
            for index, fmt in enumerate(self.formats)]).encode('utf-8')
        self.streams = {'v': self._stream(initial, 2 * 1024 * 1024, opener),
                        'a': self._stream(audios[0], 512 * 1024, opener)}
        self._caption_urls = [caption_vtt_url(track['url']) for track in captions]
        self._captions = {}
        self._caption_ready = threading.Event()
        self.subtitles = [
            '%s/s/%s/%d/captions.%s.vtt' % (
                root, self.token, index,
                re.sub('[^A-Za-z0-9-]', '', track.get('language') or '') or 'und')
            for index, track in enumerate(captions)]
        self.threads = self.streams['v'].threads + self.streams['a'].threads
        if captions:
            thread = threading.Thread(target=self._prefetch_caption, daemon=True)
            thread.start()
            self.threads.append(thread)

    def track_conn(self, conn):
        """Register an upstream connection; abort immediately if the session is cancelled."""
        with self._lock:
            if not self.cancelled:
                self._conns.add(conn)
                return
        conn.abort()

    def untrack_conn(self, conn):
        with self._lock:
            self._conns.discard(conn)

    @staticmethod
    def _stream(fmt, cap, opener):
        length = fmt.get('contentLength')
        return PrefetchStream(
            fmt['url'], cap,
            max(int(fmt['initRange']['end']), int(fmt['indexRange']['end'])) + 1,
            int(length) if _digits(length) else 0, opener)

    def _fetch_caption(self, index, cancelled=None, extra_conns=None):
        def attach(conn):
            with self._lock:
                if not self.cancelled and not (cancelled is not None and cancelled.is_set()):
                    self._conns.add(conn)
                    if extra_conns is not None:
                        extra_conns.add(conn)
                    return
            conn.abort()

        def detach(conn):
            with self._lock:
                self._conns.discard(conn)
                if extra_conns is not None:
                    extra_conns.discard(conn)

        try:
            data = net.request('GET', self._caption_urls[index], timeout=5,
                               on_connection=attach, on_release=detach)
            self._captions[index] = data
        except (OSError, ValueError):
            pass  # The player shows no subtitles; the answer is 404.

    def _prefetch_caption(self):
        try:
            self._fetch_caption(0)
        finally:
            self._caption_ready.set()

    def caption(self, index, gone=lambda: False):
        """Return the WebVTT bytes, or None without captions or without a client."""
        if index >= len(self._caption_urls):
            return None
        if index == 0:
            while not self._caption_ready.wait(_CLIENT_CHECK):
                if gone() or self.cancelled:
                    return None
            return self._captions.get(0)
        if index not in self._captions:
            done = threading.Event()
            cancelled = threading.Event()
            conns = set()

            def run():
                try:
                    self._fetch_caption(index, cancelled=cancelled, extra_conns=conns)
                finally:
                    done.set()

            thread = threading.Thread(target=run, daemon=True)
            with self._lock:
                self.threads.append(thread)
            thread.start()
            while not done.wait(_CLIENT_CHECK):
                if gone() or self.cancelled:
                    with self._lock:
                        cancelled.set()
                        to_abort = list(conns)
                        conns.clear()
                        self._conns.difference_update(to_abort)
                    for conn in to_abort:
                        conn.abort()
                    return None
        return self._captions.get(index)

    def media_url(self, index, gone=lambda: False):
        """Return the URL of a format on the server that won the video race, or None."""
        if index >= len(self.formats):
            return None
        url = self.formats[index]['url']
        video = self.streams['v']
        video.wait_winner(gone)
        hosts = _media_hosts(url)
        if video.winner_host in hosts:
            return url.replace(hosts[0], video.winner_host, 1)
        return url

    def cancel(self):
        with self._lock:
            self.cancelled = True
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            conn.abort()
        for stream in self.streams.values():
            stream.cancel()


def build_prefetch_session(video_id, formats, port, hdr=False, max_width=0, max_height=0,
                           captions=(), preferred_lang='en', opener=None):
    """Start the downloads of a video and return the session, or None without a manifest.

    The call does not wait for the network. The caller passes the session to
    ManifestServer.register().
    """
    # A redirect puts the URL in a header, so only printable ASCII is safe.
    videos, audios = _streams([fmt for fmt in formats or []
                               if _usable(fmt) and re.fullmatch('[!-~]+', fmt['url'])], hdr)
    if not videos or not audios or not manifest_name(video_id):
        return None
    language = preferred_lang.partition('-')[0]
    captions = sorted(captions, key=lambda track: (
        track.get('language') != preferred_lang,
        (track.get('language') or '').partition('-')[0] != language))
    return PrefetchSession(video_id, videos, audios, port,
                           choose_initial_video(videos, max_width, max_height), captions, opener)


MANIFEST_NAME = re.compile(r'dash-[A-Za-z0-9_-]+\.mpd')


def manifest_name(video_id):
    """The file name of the manifest, or None for a video ID that is not a plain name."""
    name = 'dash-%s.mpd' % video_id
    return name if MANIFEST_NAME.fullmatch(name) else None


def create_manifest_dir(fallback):
    """Return (directory, is_temp) for ephemeral DASH manifests.

    Uses a private directory under the system temp directory (tmpfs on Linux
    and CoreELEC) with fallback to the persistent cache directory.
    """
    if sys.platform.startswith('linux'):
        try:
            return tempfile.mkdtemp(prefix='smarttube-mpd-'), True
        except OSError:
            pass
    os.makedirs(fallback, exist_ok=True)
    return fallback, False


def prune_manifests(directory, max_age=3600, now=None):
    """Delete stale dash-*.mpd files older than max_age seconds."""
    limit = (time.time() if now is None else now) - max_age
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not MANIFEST_NAME.fullmatch(name):
            continue
        path = os.path.join(directory, name)
        try:
            if os.path.getmtime(path) < limit:
                os.remove(path)
        except OSError:
            continue


_SESSION_MANIFEST = re.compile('/p/([0-9a-f]{24})/(dash-[A-Za-z0-9_-]+\\.mpd)')
_MEDIA_PATH = re.compile('/(m|r|s)/([0-9a-f]{24})/(v|a|[0-9]{1,4})(?:/[^/]*)?')
_BYTE_RANGE = re.compile('bytes=([0-9]{1,18})-([0-9]{0,18})')


class ManifestServer(object):
    """Serve manifests and prefetched media on 127.0.0.1.

    A session manifest lives under /p/<token>/dash-<video id>.mpd; fallback
    files in directory remain under /dash-<video id>.mpd. on_resolve(path,
    query, gone) and on_warm() answer /resolve and /warm for a client that
    knows server_token.
    """

    address = '127.0.0.1'
    # A session keeps the prefetched bytes this long; Kodi reads the bytes at the start.
    BUFFER_TTL = 60

    def __init__(self, directory, port=0, server_token='', on_resolve=None, on_warm=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        manifests = self
        self._lock = threading.Lock()
        self._sessions = []
        self._playing = None
        self._handlers = {}
        self._upstreams = set()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            disable_nagle_algorithm = True

            def setup(self):
                super().setup()
                self._gone_lock = threading.Lock()

            def reply(self, status, body=b'', content_type='', location='', head=False):
                self.send_response(status)
                if content_type:
                    self.send_header('Content-Type', content_type)
                if location:
                    self.send_header('Location', location)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if not head and body:
                    self.wfile.write(body)

            def gone(self):
                """True when the client closed the connection."""
                try:
                    if not select.select([self.connection], [], [], 0)[0]:
                        return False
                    if hasattr(socket, 'MSG_DONTWAIT'):
                        return not self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                    with self._gone_lock:
                        self.connection.setblocking(False)
                        try:
                            return not self.connection.recv(1, socket.MSG_PEEK)
                        finally:
                            self.connection.setblocking(True)
                except BlockingIOError:
                    return False
                except (OSError, ValueError):
                    return True

            def do_HEAD(self):
                self._dispatch(head=True)

            def do_GET(self):
                self._dispatch(head=False)

            def _dispatch(self, head):
                path, _, query = self.path.partition('?')
                if not head and (path == '/warm' or path.startswith('/resolve/')):
                    self.command_route(path, query)
                    return
                session_mpd = _SESSION_MANIFEST.fullmatch(path)
                if session_mpd:
                    body = manifests._open_session_manifest(*session_mpd.groups())
                    if body is None:
                        self.reply(404, head=head)
                    else:
                        self.reply(200, body, 'application/dash+xml', head=head)
                    return
                media = _MEDIA_PATH.fullmatch(path)
                if not media:
                    self.manifest(path.lstrip('/'), head=head)
                    return
                kind, token, key = media.groups()
                session = manifests._session(token)
                if session is None or key.isdigit() == (kind == 'm'):
                    self.reply(404, head=head)
                elif kind == 'm':
                    self.media(session, session.streams[key], head=head)
                elif kind == 'r':
                    url = session.media_url(int(key), self.gone)
                    self.reply(307 if url else 404, location=url or '', head=head)
                else:
                    body = session.caption(int(key), self.gone)
                    if body is None:
                        self.reply(404, head=head)
                    else:
                        self.reply(200, body, 'text/vtt; charset=utf-8', head=head)

            def command_route(self, path, query):
                if not server_token or self.headers.get('X-SmartTube-Token') != server_token:
                    self.reply(403)
                elif path == '/warm':
                    if on_warm:
                        on_warm()
                    self.reply(204)
                else:
                    result = on_resolve(path[len('/resolve'):], query, self.gone) if on_resolve else None
                    if result is None:
                        self.reply(404)
                    else:
                        self.reply(200, json.dumps(result).encode('ascii'), 'application/json')

            def manifest(self, name, head=False):
                try:
                    if not MANIFEST_NAME.fullmatch(name):
                        raise OSError('not a manifest')
                    with open(os.path.join(directory, name), 'rb') as handle:
                        body = handle.read()
                except OSError:
                    self.reply(404, head=head)
                    return
                self.reply(200, body, 'application/dash+xml', head=head)

            def media(self, session, stream, head=False):
                header = self.headers.get('Range')
                span = _BYTE_RANGE.fullmatch(header or 'bytes=0-')
                start = int(span.group(1)) if span else stream.cap_bytes
                if head:
                    if not stream.wait_winner(self.gone):
                        self.close_connection = True
                        return
                    if not stream.winner_url or start >= stream.total_len or start >= stream.cap_bytes:
                        self.reply(307, location=stream.winner_url or stream.fallback_url, head=True)
                        return
                    end = min(int(span.group(2) or stream.total_len), stream.total_len - 1)
                    if end < start:
                        self.reply(307, location=stream.winner_url, head=True)
                        return
                    self.send_response(206 if header else 200)
                    if header:
                        self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, stream.total_len))
                    self.send_header('Content-Type', stream.content_type)
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Content-Length', str(end - start + 1))
                    self.end_headers()
                    return
                if start < stream.cap_bytes:
                    first = stream.read(start, start + _CHUNK, self.gone)
                    if first is None:
                        self.close_connection = True
                        return
                else:
                    first = b''
                    stream.wait_winner(self.gone)
                if not first or start >= stream.total_len:
                    # YouTube also answers a range that this server cannot serve.
                    self.reply(307, location=stream.winner_url or stream.fallback_url)
                    return
                end = min(int(span.group(2) or stream.total_len), stream.total_len - 1)
                if end < start:
                    self.reply(307, location=stream.winner_url)
                    return
                self.send_response(206 if header else 200)
                if header:
                    self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, stream.total_len))
                self.send_header('Content-Type', stream.content_type)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Length', str(end - start + 1))
                self.end_headers()
                chunk = first[:end + 1 - start]
                while chunk:
                    self.wfile.write(chunk)
                    start += len(chunk)
                    if start > end:
                        return
                    chunk = stream.read(start, end + 1, self.gone)
                # The rest is past the cap, or the download ended early.
                if chunk is None or session.cancelled or not self.upstream(session, stream.winner_url, start, end):
                    self.close_connection = True

            def upstream(self, session, url, start, end):
                """Copy the bytes from YouTube to the client; return True when all bytes arrived."""
                conns = set()
                done = threading.Event()
                aborted = threading.Event()

                def attach(conn):
                    with manifests._lock:
                        if manifests._closed.is_set() or aborted.is_set():
                            should_abort = True
                        else:
                            manifests._upstreams.add(conn)
                            conns.add(conn)
                            should_abort = False
                    if should_abort:
                        conn.abort()
                        return
                    session.track_conn(conn)

                def watch():
                    while not done.wait(_CLIENT_CHECK):
                        if self.gone() or session.cancelled or manifests._closed.is_set():
                            with manifests._lock:
                                aborted.set()
                                to_abort = list(conns)
                            for conn in to_abort:
                                conn.abort()
                            return

                watcher = threading.Thread(target=watch, daemon=True)
                watcher.start()
                release = None
                try:
                    status, _, resp_headers, response, release = net.open_stream(
                        url, headers={'Range': 'bytes=%d-%d' % (start, end),
                                      'Accept-Encoding': 'identity'},
                        timeout=_UPSTREAM_TIMEOUT, on_connection=attach)
                    parsed = _parse_content_range(resp_headers.get('Content-Range'))
                    if status != 206 or parsed is None or parsed[0] != start or parsed[1] != end:
                        return False
                    while start <= end:
                        chunk = response.read1(min(_CHUNK, end + 1 - start))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        start += len(chunk)
                except (OSError, http.client.HTTPException):
                    pass  # Kodi gets a short answer and asks again.
                finally:
                    done.set()
                    watcher.join()
                    with manifests._lock:
                        to_clear = list(conns)
                        conns.clear()
                        manifests._upstreams.difference_update(to_clear)
                    for conn in to_clear:
                        session.untrack_conn(conn)
                    if release is not None:
                        release(start > end and not aborted.is_set())
                return start > end

            def log_message(self, *args):
                pass

        class Server(ThreadingHTTPServer):
            """Keep every handler thread and connection, so close() can end an idle keep-alive."""

            def process_request(self, request, client_address):
                thread = threading.Thread(target=self.process_request_thread,
                                          args=(request, client_address), daemon=True)
                with manifests._lock:
                    manifests._handlers[thread] = request
                thread.start()

            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    with manifests._lock:
                        manifests._handlers.pop(threading.current_thread(), None)

            def handle_error(self, request, client_address):
                # Kodi closes a connection whenever playback stops.
                if not isinstance(sys.exc_info()[1], ConnectionError):
                    super().handle_error(request, client_address)

        self._server = Server((self.address, port), Handler)
        self.port = self._server.server_address[1]
        self._closed = threading.Event()
        if os.name == 'posix':
            self._wake_r, self._wake_w = os.pipe()
            os.set_blocking(self._wake_r, False)
            self._wake_is_socket = False
        else:
            self._wake_r, self._wake_w = socket.socketpair()
            self._wake_r.setblocking(False)
            self._wake_is_socket = True
        self._selector_cls = selectors.DefaultSelector
        self._event_read = selectors.EVENT_READ
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        selector = self._selector_cls()
        try:
            selector.register(self._server.socket, self._event_read, data='http')
            selector.register(self._wake_r, self._event_read, data='wake')
            while not self._closed.is_set():
                events = selector.select()
                for key, _ in events:
                    if key.data == 'wake':
                        return
                    self._server._handle_request_noblock()
        finally:
            selector.close()

    def register(self, session):
        """Serve session; keep the session that plays and the newest other session."""
        evicted = []
        with self._lock:
            self._sessions.append(session)
            while len(self._sessions) > 2:
                playing = [entry for entry in self._sessions if entry.opened][-1:]
                old = next(entry for entry in self._sessions if entry not in playing)
                self._sessions.remove(old)
                evicted.append(old)
        if self._closed.is_set():
            evicted.append(session)
        for old in evicted:
            old.cancel()

    def _session(self, token):
        now = time.monotonic()
        with self._lock:
            sessions = list(self._sessions)
        for session in sessions:
            if now - session.created > self.BUFFER_TTL and not session.cancelled:
                for stream in session.streams.values():
                    if stream.done:
                        stream.cancel()
        return next((entry for entry in sessions if entry.token == token), None)

    def _open_session_manifest(self, token, name):
        with self._lock:
            for session in reversed(self._sessions):
                if session.token == token and session.name == name and not session.cancelled:
                    session.opened = True
                    return session.mpd
        return None

    def mark_playing(self, url=''):
        """Remember the session that Kodi started playing."""
        with self._lock:
            if url:
                session = next((entry for entry in reversed(self._sessions) if entry.url == url), None)
            else:
                session = self._sessions[-1] if self._sessions else None
            if session is not None:
                self._playing = session

    def cancel_sessions(self):
        """Stop the downloads of the session that Kodi started.

        Kodi reports the stop of a video late: the next video can already be
        resolved and open. Kodi reports the start of the next video after that
        stop, so only the started session ends here. A cancelled session still
        redirects media requests to YouTube.
        """
        with self._lock:
            session, self._playing = self._playing, None
        if session is not None:
            session.cancel()

    def url(self, name):
        return 'http://%s:%d/%s' % (self.address, self.port, name)

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            if self._wake_is_socket:
                self._wake_w.send(b'x')
            else:
                os.write(self._wake_w, b'x')
        except OSError:
            pass
        self._thread.join(timeout=5)
        self._server.server_close()
        with self._lock:
            sessions, self._sessions = self._sessions, []
            handlers = dict(self._handlers)
            upstreams = list(self._upstreams)
        for session in sessions:
            session.cancel()
        for conn in upstreams:
            conn.abort()
        for request in handlers.values():
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline = time.monotonic() + 5
        for thread in list(handlers) + [
                thread for session in sessions for thread in session.threads]:
            thread.join(max(0, deadline - time.monotonic()))
        try:
            if self._wake_is_socket:
                self._wake_r.close()
                self._wake_w.close()
            else:
                os.close(self._wake_r)
                os.close(self._wake_w)
        except OSError:
            pass
