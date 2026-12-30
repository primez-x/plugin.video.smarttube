"""Failure modes of the DASH manifest built from YouTube adaptive formats.

inputstream.adaptive seeks a WebM stream only to the start of a chunk, but
an MP4 stream to the exact sample, and the first video stream sets the time
every later stream seeks to. A manifest with WebM audio, or with audio
before video, starts audio seconds before video after every seek, and the
picture freezes until the audio catches up (2026-10-30).
"""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import dash  # noqa: E402

NS = {'d': 'urn:mpeg:dash:schema:mpd:2011'}
URL = 'https://rr2.googlevideo.com/videoplayback?id=1&itag=%d&expire=9&sig=a%%3Db'


def video(itag, codecs, height, fps=30, hdr=False, container='webm', **extra):
    fmt = {
        'itag': itag, 'url': URL % itag,
        'mimeType': 'video/%s; codecs="%s"' % (container, codecs),
        'bitrate': height * 10000 + fps, 'width': height * 16 // 9, 'height': height, 'fps': fps,
        'initRange': {'start': '0', 'end': '219'}, 'indexRange': {'start': '220', 'end': '1999'},
        'approxDurationMs': '3619776',
        'colorInfo': {'transferCharacteristics': 'COLOR_TRANSFER_CHARACTERISTICS_SMPTEST2084'
                      if hdr else 'COLOR_TRANSFER_CHARACTERISTICS_BT709'},
    }
    fmt.update(extra)
    return fmt


def audio(itag, codecs='mp4a.40.2', container='mp4', bitrate=130000, track=None, **extra):
    fmt = {
        'itag': itag, 'url': URL % itag,
        'mimeType': 'audio/%s; codecs="%s"' % (container, codecs), 'bitrate': bitrate,
        'audioSampleRate': '44100', 'audioChannels': 2,
        'initRange': {'start': '0', 'end': '631'}, 'indexRange': {'start': '632', 'end': '4999'},
        'approxDurationMs': '3619800',
    }
    if track:
        fmt['audioTrack'] = {'id': track[0], 'displayName': track[1], 'audioIsDefault': track[2]}
    fmt.update(extra)
    return fmt


# The adaptive formats of a 4K60 HDR video (LXb3EKWsInQ), reduced to one of each kind.
FOUR_K = [
    video(337, 'vp09.02.51.10.01.09.16.09.00', 2160, 60, hdr=True),
    video(315, 'vp09.00.51.08', 2160, 60),
    video(303, 'vp09.00.41.08', 1080, 60),
    video(244, 'vp09.00.30.08', 480, 30),
    video(701, 'av01.0.13M.10.0.110.09.16.09.0', 2160, 60, hdr=True, container='mp4'),
    video(299, 'avc1.64002a', 1080, 60, container='mp4'),
    audio(140), audio(139, 'mp4a.40.5', bitrate=49000),
    audio(251, 'opus', 'webm', 160000),
]


def parse(manifest):
    return ElementTree.fromstring(manifest)


def sets(root):
    return root.findall('d:Period/d:AdaptationSet', NS)


def itags(adaptation_set):
    return [int(rep.get('id')) for rep in adaptation_set.findall('d:Representation', NS)]


class ManifestTests(unittest.TestCase):
    def test_video_comes_before_audio(self):
        kinds = [s.get('contentType') for s in sets(parse(dash.manifest(FOUR_K)))]
        self.assertEqual(['video', 'audio'], kinds)

    def test_audio_is_the_best_mp4_track_only(self):
        audio_set = sets(parse(dash.manifest(FOUR_K)))[1]
        self.assertEqual([140], itags(audio_set))
        self.assertEqual('audio/mp4', audio_set.get('mimeType'))

    def test_drc_audio_is_not_used(self):
        formats = FOUR_K + [audio(140, bitrate=999999, isDrc=True)]
        rep = sets(parse(dash.manifest(formats)))[1].find('d:Representation', NS)
        self.assertNotEqual('999999', rep.get('bandwidth'))

    def test_vp9_sdr_is_used_without_hdr(self):
        video_set = sets(parse(dash.manifest(FOUR_K, hdr=False)))[0]
        self.assertEqual([315, 303], itags(video_set))

    def test_vp9_hdr_is_used_when_the_display_supports_hdr(self):
        self.assertEqual([337], itags(sets(parse(dash.manifest(FOUR_K, hdr=True)))[0]))

    def test_hdr_falls_back_to_sdr_when_the_video_has_no_hdr(self):
        formats = [f for f in FOUR_K if f['itag'] != 337]
        self.assertEqual([315, 303], itags(sets(parse(dash.manifest(formats, hdr=True)))[0]))

    def test_one_frame_rate_per_video_set(self):
        video_set = sets(parse(dash.manifest(FOUR_K)))[0]
        self.assertEqual({'60'}, set(rep.get('frameRate') for rep in video_set.findall('d:Representation', NS)))

    def test_av1_is_never_used(self):
        formats = [f for f in FOUR_K if not f['mimeType'].startswith('video/webm')]
        self.assertEqual([299], itags(sets(parse(dash.manifest(formats)))[0]))

    def test_h264_is_used_without_vp9(self):
        formats = [video(137, 'avc1.640028', 1080, container='mp4'),
                   video(136, 'avc1.4d401f', 720, container='mp4'), audio(140)]
        video_set = sets(parse(dash.manifest(formats)))[0]
        self.assertEqual(([137, 136], 'video/mp4'), (itags(video_set), video_set.get('mimeType')))

    def test_formats_without_a_url_or_byte_ranges_are_skipped(self):
        formats = [video(315, 'vp09.00.51.08', 2160, url=''),
                   video(308, 'vp09.00.50.08', 1440, indexRange=None),
                   video(303, 'vp09.00.41.08', 1080), audio(140)]
        self.assertEqual([303], itags(sets(parse(dash.manifest(formats)))[0]))

    def test_malformed_formats_are_skipped(self):
        # YouTube data is untrusted: a broken format must not stop the manifest.
        broken = [video(315, 'vp09.00.51.08', 2160, indexRange={'start': '220'}),
                  video(308, 'vp09.00.50.08', 1440, initRange={'start': 'x', 'end': '9'}),
                  dict(video(302, 'vp09.00.40.08', 720), height='720'),
                  dict(video(301, 'vp09.00.40.08', 720), fps='60'),
                  video(300, 'vp09.00.40.08', 720, approxDurationMs='long'),
                  dict(video(299, 'vp09.00.40.08', 720), itag='299'),
                  audio(141, bitrate='high'), audio(142, audioTrack='en'),
                  audio(143, audioTrack={'id': 4, 'displayName': 'English'}),
                  audio(144, audioChannels='2'), audio(145, approxDurationMs='\u00b2'),
                  audio(146, track=('en.4', 'English\x00', True)),
                  audio(147, track=('en\x01.4', 'English', True)),
                  audio(148, track=('en.4', 'English \ud800', True)),
                  audio(149, audioSampleRate='44\x00'),
                  dict(audio(150), url=URL % 150 + '\x1f'),
                  dict(audio(151), mimeType='audio/mp4; codecs="mp4a.40.2\x02"'),
                  audio(152, bitrate=999998, approxDurationMs='9' * 19),
                  audio(153, bitrate=999999, approxDurationMs='9' * 4301),
                  audio(154, bitrate=10 ** 5000), audio(155, approxDurationMs=10 ** 5000),
                  audio(156, audioChannels=-2),
                  video(298, 'vp09.00.40.08', 720, indexRange={'start': '2000', 'end': '220'}),
                  audio(157, initRange={'start': '10', 'end': '9'})]
        root = parse(dash.manifest(broken + [video(303, 'vp09.00.41.08', 1080), audio(140)]))
        self.assertEqual([[303], [140]], [itags(s) for s in sets(root)])

    def test_no_manifest_without_video_or_mp4_audio(self):
        self.assertIsNone(dash.manifest([]))
        self.assertIsNone(dash.manifest([audio(140)]))
        self.assertIsNone(dash.manifest([video(303, 'vp09.00.41.08', 1080), audio(251, 'opus', 'webm')]))

    def test_urls_and_byte_ranges_survive_xml(self):
        rep = sets(parse(dash.manifest(FOUR_K)))[0].find('d:Representation', NS)
        self.assertEqual(URL % 315, rep.find('d:BaseURL', NS).text)
        base = rep.find('d:SegmentBase', NS)
        self.assertEqual(('220-1999', '0-219'),
                         (base.get('indexRange'), base.find('d:Initialization', NS).get('range')))

    def test_representation_attributes(self):
        rep = sets(parse(dash.manifest(FOUR_K)))[0].find('d:Representation', NS)
        self.assertEqual(('vp09.00.51.08', '3840', '2160', '21600060'),
                         (rep.get('codecs'), rep.get('width'), rep.get('height'), rep.get('bandwidth')))

    def test_duration_is_the_longest_stream(self):
        self.assertEqual('PT3619.800S', parse(dash.manifest(FOUR_K)).get('mediaPresentationDuration'))
        self.assertEqual('static', parse(dash.manifest(FOUR_K)).get('type'))

    def test_dubbed_audio_tracks_are_separate_sets_with_the_original_as_default(self):
        formats = [video(303, 'vp09.00.41.08', 1080),
                   audio(140, track=('de.3', 'German', False)),
                   audio(140, track=('en.4', 'English original', True)),
                   audio(139, 'mp4a.40.5', bitrate=49000, track=('en.4', 'English original', True))]
        audio_sets = sets(parse(dash.manifest(formats)))[1:]
        self.assertEqual(['en', 'de'], [s.get('lang') for s in audio_sets])
        self.assertEqual([['main'], []], [[r.get('value') for r in s.findall('d:Role', NS)]
                                          for s in audio_sets])
        # inputstream.adaptive reads the custom name and original attributes.
        self.assertEqual(['English original', 'German'], [s.get('name') for s in audio_sets])
        self.assertEqual(['true', None], [s.get('original') for s in audio_sets])
        self.assertEqual([[140], [140]], [itags(s) for s in audio_sets])

    def test_the_manifest_is_deterministic(self):
        self.assertEqual(dash.manifest(FOUR_K), dash.manifest(list(reversed(FOUR_K))))


class ManifestServerTests(unittest.TestCase):
    """inputstream.adaptive reads a manifest only over HTTP, never from a file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        (self.directory / 'dash-abc_DEF-123.mpd').write_text('<MPD/>')
        (self.directory / 'history.json').write_text('[]')
        self.server = dash.ManifestServer(str(self.directory))
        self.addCleanup(self.server.close)

    def get(self, path):
        try:
            response = urllib.request.urlopen('http://127.0.0.1:%d%s' % (self.server.port, path), timeout=5)
            return response.status, response.headers.get('Content-Type'), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, None, b''

    def test_a_manifest_is_served_as_dash(self):
        self.assertEqual((200, 'application/dash+xml', b'<MPD/>'), self.get('/dash-abc_DEF-123.mpd'))
        self.assertEqual('http://127.0.0.1:%d/dash-abc_DEF-123.mpd' % self.server.port,
                         self.server.url('dash-abc_DEF-123.mpd'))

    def test_only_manifests_are_served(self):
        for path in ('/history.json', '/dash-abc.json', '/../history.json', '/%2e%2e/history.json',
                     '/dash-abc_DEF-123.mpd/x', '/sub/dash-abc_DEF-123.mpd', '/dash-missing.mpd', '/'):
            with self.subTest(path=path):
                self.assertEqual(404, self.get(path)[0])

    def test_the_server_listens_on_the_loopback_address_only(self):
        self.assertEqual('127.0.0.1', self.server.address)
        self.assertGreater(self.server.port, 0)

    def test_requests_are_served_in_parallel(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.get('/dash-abc_DEF-123.mpd')[0]))
                   for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual([200] * 8, results)

    def test_close_stops_the_server(self):
        import time
        port = self.server.port
        start = time.monotonic()
        self.server.close()
        self.assertLess(time.monotonic() - start, 0.2)
        with self.assertRaises(OSError):
            urllib.request.urlopen('http://127.0.0.1:%d/dash-abc_DEF-123.mpd' % port, timeout=2)

    def test_dash_import_defers_http_server(self):
        import subprocess
        code = (
            "import sys; sys.path.insert(0, %r); import dash; "
            "assert 'http.server' not in sys.modules"
            % str(Path(__file__).parents[1] / 'resources' / 'lib')
        )
        proc = subprocess.run([sys.executable, '-c', code], check=False)
        self.assertEqual(0, proc.returncode)


    def test_dash_import_does_not_load_urllib_request(self):
        # xml.sax.saxutils imports urllib.request, which costs a cold interpreter on CoreELEC.
        import subprocess
        code = (
            "import sys; sys.path.insert(0, %r); import dash; "
            "assert 'urllib.request' not in sys.modules, 'urllib.request'; "
            "assert 'xml.sax' not in sys.modules, 'xml.sax'"
            % str(Path(__file__).parents[1] / 'resources' / 'lib')
        )
        proc = subprocess.run([sys.executable, '-I', '-c', code], check=False,
                              capture_output=True, text=True)
        self.assertEqual(0, proc.returncode, proc.stderr)


class CaptionUrlTests(unittest.TestCase):
    def test_the_format_is_always_vtt_and_other_parameters_stay(self):
        # YouTube already sends fmt=srv3; a second fmt=vtt returned XML that Kodi cannot read.
        for url, expected in (
                ('https://x.test/t?v=a&fmt=srv3&lang=en', 'https://x.test/t?v=a&lang=en&fmt=vtt'),
                ('https://x.test/t?lang=en', 'https://x.test/t?lang=en&fmt=vtt'),
                ('https://x.test/t', 'https://x.test/t?fmt=vtt'),
                ('https://x.test/t?name=&sig=a%3Db%2Cc', 'https://x.test/t?name=&sig=a%3Db%2Cc&fmt=vtt'),
                ('http://[broken', 'http://[broken')):
            with self.subTest(url=url):
                self.assertEqual(expected, dash.caption_vtt_url(url))


class InitialVideoTests(unittest.TestCase):
    def test_the_largest_video_that_fits_the_screen(self):
        videos = [video(1, 'vp9', height) for height in (2160, 1440, 1080, 480)]
        for screen, height in (((3840, 2160), 2160), ((1920, 1080), 1080), ((2000, 1200), 1080),
                               ((0, 0), 2160), ((100, 50), 2160)):
            with self.subTest(screen=screen):
                self.assertEqual(height, dash.choose_initial_video(videos, *screen)['height'])


class FastestServerTests(unittest.TestCase):
    def test_host_names_resolve_in_parallel(self):
        # One slow DNS answer after the other delayed the start by the sum of the answers.
        barrier = threading.Barrier(3)

        def lookup(host, port, **kwargs):
            barrier.wait(5)  # BrokenBarrierError when the lookups run in sequence
            raise OSError('unknown host')
        with patch.object(dash.socket, 'getaddrinfo', side_effect=lookup):
            self.assertEqual('a', dash._first_to_connect(('a', 'b', 'c')))


BLOB = bytes(range(256)) * 16384  # 4 MB


class MediaServer(object):
    """A media server with one failure mode, on one loopback port."""

    def __init__(self, test, mode='ok', blob=BLOB):
        self.requests, self.ports, self.closed = [], [], threading.Event()
        self.go = threading.Event()
        media = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_POST(self):
                self.do_GET()

            def do_GET(self):
                media.requests.append(self.headers.get('Range'))
                media.ports.append(self.client_address[1])
                if mode == 'error':
                    self.send_response(503)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if mode == 'silent':
                    self.wait_for_close()
                    return
                if mode == 'stall_tail' and not self.headers['Range'].startswith('bytes=0-'):
                    self.wait_for_close()
                    return
                start, end = self.headers['Range'][6:].split('-')
                start, end = int(start), min(int(end), len(blob) - 1)
                self.send_response(206)
                self.send_header('Content-Type', 'video/webm')
                if mode == 'bad_range':
                    self.send_header('Content-Range', 'bytes %d-%d/%d' % (start + 10, end + 10, len(blob)))
                else:
                    self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, len(blob)))
                self.send_header('Content-Length', str(end - start + 1))
                self.end_headers()
                body = blob[start:end + 1]
                if mode == 'lossy' or (mode == 'gated' and start == 0):
                    sent = 100 if mode == 'lossy' else 65536
                    self.wfile.write(body[:sent])
                    if mode == 'lossy':
                        self.wait_for_close()
                        return
                    media.go.wait(10)
                    body = body[sent:]
                if mode == 'dies' and start == 0:
                    self.wfile.write(body[:100000])
                    self.close_connection = True
                    return
                if mode == 'slow_tail' and start > 0:
                    mid = len(body) // 2
                    self.wfile.write(body[:mid])
                    self.wfile.flush()
                    time.sleep(0.15)
                    body = body[mid:]
                try:
                    self.wfile.write(body)
                except OSError:
                    media.closed.set()

            def wait_for_close(self):
                self.connection.settimeout(10)
                try:
                    if not self.connection.recv(1):
                        media.closed.set()
                except TimeoutError:
                    pass
                except OSError:
                    media.closed.set()
                self.close_connection = True

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None  # A lost race closes the connection.
        self.host = '127.0.0.1:%d' % self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()

        def stop():
            self.go.set()
            self.server.shutdown()
            self.server.server_close()
            thread.join(5)
        test.addCleanup(stop)


class PrefetchTestCase(unittest.TestCase):
    def setUp(self):
        dash.net.close_all()
        self.addCleanup(dash.net.close_all)

    def hosts(self, *servers):
        """Make YouTube list servers for every media URL; return the URL on the first server."""
        names = tuple(server.host for server in servers)
        patcher = patch.object(dash, '_media_hosts',
                               side_effect=lambda url: names if names[0] in url else ())
        patcher.start()
        self.addCleanup(patcher.stop)
        return 'http://%s/videoplayback?id=1' % names[0]

    def finish(self, stream):
        for thread in stream.threads:
            thread.join(5)
        self.assertFalse(any(thread.is_alive() for thread in stream.threads))


class PrefetchStreamTests(PrefetchTestCase):
    def test_the_first_server_with_real_bytes_wins_and_the_others_are_closed(self):
        silent, lossy = MediaServer(self, 'silent'), MediaServer(self, 'lossy')
        broken, good = MediaServer(self, 'error'), MediaServer(self)
        started = time.monotonic()
        stream = dash.PrefetchStream(self.hosts(silent, lossy, broken, good), 300000, 2000)
        self.finish(stream)
        self.assertLess(time.monotonic() - started, 3, 'no wait for the timeout of a loser')
        self.assertEqual(good.host, stream.winner_host)
        self.assertEqual((BLOB[:300000], len(BLOB), 'video/webm'),
                         (bytes(stream.buf), stream.total_len, stream.content_type))
        self.assertTrue(silent.closed.wait(2) and lossy.closed.wait(2))
        self.assertEqual(['bytes=0-299999'], good.requests)

    def test_the_winning_connection_returns_to_the_pool(self):
        good = MediaServer(self)
        stream = dash.PrefetchStream(self.hosts(good), 300000, 2000)
        self.finish(stream)
        dash.net.request('GET', stream.winner_url, headers={'Range': 'bytes=5-9'}, timeout=5)
        self.assertEqual(1, len(set(good.ports)))

    def test_bytes_are_readable_before_the_cap_is_reached(self):
        gated = MediaServer(self, 'gated')
        stream = dash.PrefetchStream(self.hosts(gated), 300000, 2000)
        self.assertEqual(BLOB[1000:3000], stream.read(1000, 3000))
        self.assertFalse(stream.done)
        gated.go.set()
        self.assertEqual(BLOB[299000:300000], stream.read(299000, 400000))
        self.finish(stream)

    def test_all_servers_failing_ends_the_wait(self):
        stream = dash.PrefetchStream(self.hosts(MediaServer(self, 'error'), MediaServer(self, 'error')), 1000)
        self.assertTrue(stream.wait_winner())
        self.finish(stream)
        self.assertEqual((True, ''), (stream.failed, stream.winner_url))
        self.assertEqual(b'', stream.read(0, 10))

    def test_cancel_wakes_a_reader_and_closes_the_connections(self):
        silent = MediaServer(self, 'silent')
        stream = dash.PrefetchStream(self.hosts(silent), 1000)
        results = []
        reader = threading.Thread(target=lambda: results.append(stream.read(0, 10)))
        reader.start()
        time.sleep(0.1)
        stream.cancel()
        reader.join(1)
        self.assertEqual([b''], results)
        self.finish(stream)
        self.assertTrue(silent.closed.wait(2))

    def test_a_short_file_and_a_known_length_limit_the_download(self):
        small = MediaServer(self, blob=BLOB[:500])
        stream = dash.PrefetchStream(self.hosts(small), 300000, 2000)
        self.finish(stream)
        self.assertEqual((BLOB[:500], 500), (bytes(stream.buf), stream.total_len))
        self.assertEqual(500, dash.PrefetchStream(self.hosts(small), 300000, total_hint=500).cap_bytes)


CAPTIONS = [{'language': 'de', 'url': 'http://captions.test/t?lang=de&fmt=srv3'},
            {'language': 'en-US', 'url': 'http://captions.test/t?lang=en-US'}]


class SessionServerTests(PrefetchTestCase):
    """The loopback server between inputstream.adaptive and YouTube."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.calls = []
        self.answer = {'ok': True, 'title': 'Caf\u00e9'}
        self.threads_before = set(threading.enumerate())
        self.server = dash.ManifestServer(
            tmp.name, server_token='secret',
            on_resolve=lambda path, query, gone: self.calls.append((path, query)) or self.answer,
            on_warm=lambda: self.calls.append('warm'))
        self.addCleanup(self.server.close)
        self.conn = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=10)
        self.addCleanup(self.conn.close)

    def get(self, path, method='GET', **headers):
        """Request without redirects over one keep-alive connection."""
        self.conn.request(method, path.replace('http://127.0.0.1:%d' % self.server.port, ''), headers=headers)
        response = self.conn.getresponse()
        return response, response.read()

    def session(self, *servers, video_id='abc', captions=(), **kwargs):
        url = self.hosts(*servers)
        formats = [dict(fmt, url='%s&itag=%d' % (url, fmt['itag'])) for fmt in FOUR_K]
        session = dash.build_prefetch_session(
            video_id, formats, self.server.port, captions=captions, **kwargs)
        self.server.register(session)
        return session

    def urls(self, session):
        return [rep.find('d:BaseURL', NS).text for rep in parse(session.mpd).iter('{%s}Representation' % NS['d'])]

    def test_the_manifest_equals_the_file_manifest_except_for_the_urls(self):
        session = self.session(MediaServer(self), max_width=1920, max_height=1080)
        response, body = self.get(session.url)
        self.assertEqual((200, session.mpd), (response.status, body))

        def shape(text):
            return [(node.tag, node.attrib) for node in parse(text).iter()]
        self.assertEqual(shape(dash.manifest(FOUR_K)), shape(body))
        root = 'http://127.0.0.1:%d/' % self.server.port
        self.assertEqual([root + 'r/%s/0' % session.token, root + 'm/%s/v' % session.token,
                          root + 'm/%s/a' % session.token], self.urls(session))

    def test_no_session_without_a_manifest_or_with_an_unsafe_id(self):
        for video_id, formats in (('abc', [audio(140)]), ('../x', FOUR_K), ('abc', None),
                                  ('abc', [dict(fmt, url=fmt['url'] + '\r\nX: 1') for fmt in FOUR_K])):
            with self.subTest(video_id=video_id):
                self.assertIsNone(dash.build_prefetch_session(video_id, formats, self.server.port))

    def test_byte_ranges_come_from_memory_over_one_connection(self):
        media = MediaServer(self)
        session = self.session(media)
        ports = set()
        for span, first, last in (('bytes=0-219', 0, 219), ('bytes=220-1999', 220, 1999),
                                  ('bytes=2000-900000', 2000, 900000)):
            response, body = self.get('/m/%s/v' % session.token, Range=span)
            ports.add(self.conn.sock.getsockname()[1])
            self.assertEqual((206, 'bytes %d-%d/%d' % (first, last, len(BLOB)), 'bytes', 'video/webm'),
                             (response.status, response.headers['Content-Range'],
                              response.headers['Accept-Ranges'], response.headers['Content-Type']))
            self.assertEqual(BLOB[first:last + 1], body)
        self.assertEqual(1, len(ports))
        self.assertEqual(2, len(media.requests), 'one request per stream')

    def test_a_segment_past_the_cap_continues_from_the_winner(self):
        media = MediaServer(self)
        session = self.session(media)
        self.finish(session.streams['v'])
        response, body = self.get('/m/%s/v' % session.token, Range='bytes=2000-3999999')
        self.assertEqual((206, BLOB[2000:4000000]), (response.status, body))
        self.assertEqual('bytes=2097152-3999999', media.requests[-1])
        self.assertIn(media.ports[-1], media.ports[:-1], 'the tail reuses a warm connection')
        response, body = self.get('/m/%s/v' % session.token, Range='bytes=4000000-9999999')
        self.assertEqual(307, response.status)
        response, body = self.get('/m/%s/v' % session.token)
        self.assertEqual((200, BLOB), (response.status, body))

    def test_a_download_that_dies_midway_continues_from_youtube(self):
        media = MediaServer(self, 'dies')
        session = self.session(media)
        response, body = self.get('/m/%s/v' % session.token, Range='bytes=50000-200000')
        self.assertEqual((206, BLOB[50000:200001]), (response.status, body))

    def test_a_truncated_download_never_returns_its_connection_to_the_pool(self):
        stream = dash.PrefetchStream(self.hosts(MediaServer(self, 'dies')), 300000, 2000)
        self.finish(stream)
        self.assertEqual(100000, len(stream.buf))
        self.assertEqual(0, sum(pool.qsize() for pool in dash.net._POOLS.values()))

    def test_requests_that_memory_cannot_serve_redirect_to_the_winner(self):
        silent, media = MediaServer(self, 'silent'), MediaServer(self)
        session = self.session(silent, media)
        url = session.streams['v'].fallback_url.replace(silent.host, media.host)
        for span in ('bytes=2097152-2200000', 'bytes=-500', 'bytes=9-2', 'bytes=0-1,5-6'):
            with self.subTest(span=span):
                response, body = self.get('/m/%s/v' % session.token, Range=span)
                self.assertEqual((307, url, b'', '0'), (
                    response.status, response.headers['Location'], body, response.headers['Content-Length']))
        response, _ = self.get('/r/%s/1' % session.token)
        self.assertEqual((307, url.replace('itag=315', 'itag=303')),
                         (response.status, response.headers['Location']))

    def test_failed_downloads_redirect_to_the_url_from_youtube(self):
        session = self.session(MediaServer(self, 'error'), MediaServer(self, 'error'))
        response, _ = self.get('/m/%s/a' % session.token, Range='bytes=0-9')
        self.assertEqual((307, session.streams['a'].fallback_url),
                         (response.status, response.headers['Location']))
        self.assertEqual(307, self.get('/r/%s/1' % session.token)[0].status)

    def test_a_session_serves_the_whole_playback_after_the_bytes_expire(self):
        # Kodi sends every segment request of a two-hour video to the session.
        session = self.session(MediaServer(self))
        self.finish(session.streams['v'])
        session.created -= self.server.BUFFER_TTL + 1
        for path in ('/m/%s/v', '/r/%s/1'):
            response, _ = self.get(path % session.token, Range='bytes=0-9')
            self.assertEqual(307, response.status)
        self.assertEqual(0, len(session.streams['v'].buf))

    def test_the_stop_of_a_video_keeps_the_next_video(self):
        # Kodi resolves the next video first and reports the stop of the old video later.
        media = MediaServer(self, 'gated')
        playing, following = self.session(media, video_id='one'), self.session(media, video_id='two')
        self.get(playing.url)
        self.server.cancel_sessions()
        self.assertFalse(playing.cancelled, 'Kodi has not started a video')
        # A starts, B is resolved and open, then the stop of A arrives.
        with patch.object(self.server, '_sessions', [playing]):
            self.server.mark_playing()
        self.get(following.url)
        self.server.cancel_sessions()
        self.assertTrue(playing.cancelled)
        self.assertFalse(following.cancelled or following.streams['v'].cancelled)
        media.go.set()
        self.assertEqual(206, self.get('/m/%s/v' % following.token, Range='bytes=0-9')[0].status)
        self.assertEqual(307, self.get('/m/%s/v' % playing.token, Range='bytes=0-9')[0].status)

    def test_two_sessions_stay_and_the_playing_session_is_one_of_them(self):
        media = MediaServer(self)
        playing = self.session(media, video_id='one')
        self.get(playing.url)
        skipped, newest = self.session(media, video_id='two'), self.session(media, video_id='three')
        self.assertEqual([307, 404, 307], [
            self.get('/r/%s/1' % session.token)[0].status for session in (playing, skipped, newest)])
        self.assertTrue(skipped.cancelled)

    def test_a_client_that_closes_ends_the_handler_at_once(self):
        session = self.session(MediaServer(self, 'silent'))
        self.conn.request('GET', '/m/%s/v' % session.token, headers={'Range': 'bytes=0-9'})
        deadline = time.monotonic() + 2
        while not self.server._handlers and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
        self.conn.close()
        started = time.monotonic()
        while self.server._handlers and time.monotonic() - started < 2:
            time.sleep(0.01)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(session.streams['v'].done)

    def test_close_ends_every_thread_while_requests_wait(self):
        session = self.session(MediaServer(self, 'silent'), captions=())
        self.conn.request('GET', '/m/%s/v' % session.token, headers={'Range': 'bytes=0-9'})
        idle = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
        self.addCleanup(idle.close)
        idle.request('GET', '/none')
        idle.getresponse().read()  # the keep-alive connection stays open
        handlers = list(self.server._handlers) + session.threads + [self.server._thread]
        started = time.monotonic()
        self.server.close()
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual([], [thread for thread in handlers if thread.is_alive()])

    def test_captions_put_the_preferred_language_first(self):
        requested = []

        def fetch(method, url, timeout, **kwargs):
            requested.append(url)
            if 'lang=fr' in url:
                raise OSError('offline')
            return b'WEBVTT ' + url.encode()
        captions = CAPTIONS + [{'language': 'fr', 'url': 'http://captions.test/t?lang=fr'},
                               {'language': '../e', 'url': 'http://captions.test/t?lang=x'}]
        with patch.object(dash.net, 'request', side_effect=fetch):
            session = self.session(MediaServer(self), captions=captions, preferred_lang='en')
            self.assertEqual(['captions.en-US.vtt', 'captions.de.vtt', 'captions.fr.vtt', 'captions.e.vtt'],
                             [url.rpartition('/')[2] for url in session.subtitles])
            session.threads[-1].join(5)
            self.assertEqual(['http://captions.test/t?lang=en-US&fmt=vtt'], requested, 'only the first')
            for _ in range(2):
                response, body = self.get(session.subtitles[0])
                self.assertEqual((200, 'text/vtt; charset=utf-8', b'WEBVTT ' + requested[0].encode()),
                                 (response.status, response.headers['Content-Type'], body))
                self.assertEqual(b'WEBVTT http://captions.test/t?lang=de&fmt=vtt',
                                 self.get(session.subtitles[1])[1])
            self.assertEqual(2, len(requested))
            self.assertEqual(404, self.get(session.subtitles[2])[0].status)
            self.assertEqual(404, self.get('/s/%s/9/captions.en.vtt' % session.token)[0].status)

    def test_commands_need_the_token(self):
        for path in ('/warm', '/resolve/play/?video_id=abc'):
            for headers in ({}, {'X-SmartTube-Token': 'wrong'}):
                self.assertEqual(403, self.get(path, **headers)[0].status)
        self.assertEqual([], self.calls)
        token = {'X-SmartTube-Token': 'secret'}
        self.assertEqual(204, self.get('/warm', **token)[0].status)
        response, body = self.get('/resolve/play/?video_id=abc&x=%26', **token)
        self.assertEqual((200, self.answer), (response.status, json.loads(body)))
        self.assertEqual(['warm', ('/play/', 'video_id=abc&x=%26')], self.calls)
        self.answer = None
        self.assertEqual(404, self.get('/resolve/playlist/x', **token)[0].status)

    def test_a_server_without_a_token_refuses_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            server = dash.ManifestServer(directory, on_warm=self.fail)
            self.addCleanup(server.close)
            conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=5)
            self.addCleanup(conn.close)
            conn.request('GET', '/warm', headers={'X-SmartTube-Token': ''})
            self.assertEqual(403, conn.getresponse().status)

    def test_unknown_tokens_and_keys_are_not_served(self):
        session = self.session(MediaServer(self))
        for path in ('/m/%s/v' % ('0' * 24), '/m/%s/0' % session.token, '/r/%s/v' % session.token,
                     '/r/%s/99' % session.token, '/m/%s/x' % session.token,
                     '/dash-abc.mpd', '/p/%s/dash-abc.mpd' % ('0' * 24)):
            self.assertEqual(404, self.get(path)[0].status, path)

    def test_head_returns_matching_headers_without_a_body(self):
        media = MediaServer(self)
        with patch.object(dash.net, 'request', return_value=b'WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n'):
            session = self.session(media, captions=CAPTIONS, preferred_lang='en')
            session.threads[-1].join(5)
            self.finish(session.streams['v'])
            for path, expected_status, expected_type in (
                    (session.url, 200, 'application/dash+xml'),
                    (session.subtitles[0], 200, 'text/vtt; charset=utf-8')):
                response, body = self.get(path, method='HEAD')
                self.assertEqual((expected_status, expected_type, b''),
                                 (response.status, response.headers['Content-Type'], body))
                self.assertGreater(int(response.headers['Content-Length']), 0)
            response, body = self.get('/m/%s/v' % session.token, method='HEAD', Range='bytes=0-219')
            self.assertEqual((206, 'bytes 0-219/%d' % len(BLOB), '220', b''),
                             (response.status, response.headers['Content-Range'],
                              response.headers['Content-Length'], body))
            response, body = self.get('/r/%s/1' % session.token, method='HEAD')
            self.assertEqual((307, b''), (response.status, body))

    def test_bad_content_range_is_rejected_in_prefetch_and_tail(self):
        bad, good = MediaServer(self, 'bad_range'), MediaServer(self)
        stream = dash.PrefetchStream(self.hosts(bad, good), 300000, 2000)
        self.finish(stream)
        self.assertEqual(good.host, stream.winner_host)
        bad_only = MediaServer(self, 'bad_range')
        session = self.session(bad_only)
        self.finish(session.streams['v'])
        self.assertTrue(session.streams['v'].failed)

    def test_stalled_tail_aborts_on_cancel(self):
        media = MediaServer(self, 'stall_tail')
        session = self.session(media)
        self.finish(session.streams['v'])
        client = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
        self.addCleanup(client.close)
        client.request('GET', '/m/%s/v' % session.token, headers={'Range': 'bytes=2000-3999999'})
        response = client.getresponse()
        # Drain the buffered 2 MB prefix so the handler enters the stalled tail upstream.
        prefix = response.read(2097152 - 2000)
        self.assertEqual(2097152 - 2000, len(prefix))
        deadline = time.monotonic() + 2
        while len(media.requests) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        started = time.monotonic()
        session.cancel()
        self.assertTrue(media.closed.wait(2))
        self.assertLess(time.monotonic() - started, 0.5)
        client.close()

    def test_stalled_caption_aborts_on_cancel(self):
        silent = MediaServer(self, 'silent')
        captions = [{'language': 'en', 'url': 'http://%s/timedtext?v=1' % silent.host}]
        session = self.session(MediaServer(self), captions=captions, preferred_lang='en')
        deadline = time.monotonic() + 2
        while not silent.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        started = time.monotonic()
        session.cancel()
        self.assertTrue(silent.closed.wait(2))
        self.assertLess(time.monotonic() - started, 0.5)
        session.threads[-1].join(2)
        self.assertFalse(session.threads[-1].is_alive())

    def test_mark_playing_matches_the_playing_session_url(self):
        media = MediaServer(self, 'gated')
        first, second = self.session(media, video_id='one'), self.session(media, video_id='two')
        self.server.mark_playing(first.url)
        # A late onAVStarted for first after second resolved must keep first as _playing.
        self.server.mark_playing(first.url)
        self.server.cancel_sessions()
        self.assertTrue(first.cancelled)
        self.assertFalse(second.cancelled)
        media.go.set()

    def test_gone_is_thread_safe_under_concurrent_checks(self):
        # Resolve polls gone() from the handler thread while the worker thread checks gone() too.
        def slow_resolve(path, query, gone):
            errors = []

            def poll():
                try:
                    for _ in range(400):
                        if gone():
                            errors.append('unexpected gone')
                            return
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=poll) for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
                if thread.is_alive():
                    return {'ok': False, 'reason': 'deadlock'}
            return {'ok': not errors, 'errors': [str(err) for err in errors]}

        with tempfile.TemporaryDirectory() as directory:
            server = dash.ManifestServer(directory, server_token='secret', on_resolve=slow_resolve)
            self.addCleanup(server.close)
            conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=3)
            self.addCleanup(conn.close)
            conn.request('GET', '/resolve/play/?video_id=abc', headers={'X-SmartTube-Token': 'secret'})
            response = conn.getresponse()
            body = json.loads(response.read().decode('ascii'))
            self.assertEqual((200, True), (response.status, body['ok']), body)

    def test_slow_tail_body_survives_gaps_longer_than_client_check(self):
        # A brief network pause during tail continuation must not invalidate Python's buffered reader.
        media = MediaServer(self, 'slow_tail')
        session = self.session(media)
        self.finish(session.streams['v'])
        response, body = self.get('/m/%s/v' % session.token, Range='bytes=2000-2200000')
        self.assertEqual((206, BLOB[2000:2200001]), (response.status, body))

    def test_stalled_tail_headers_abort_on_client_disconnect(self):
        media = MediaServer(self, 'stall_tail')
        session = self.session(media)
        self.finish(session.streams['v'])
        client = http.client.HTTPConnection('127.0.0.1', self.server.port, timeout=5)
        self.addCleanup(client.close)
        client.request('GET', '/m/%s/v' % session.token, headers={'Range': 'bytes=2000-3999999'})
        response = client.getresponse()
        prefix = response.read(2097152 - 2000)
        self.assertEqual(2097152 - 2000, len(prefix))
        deadline = time.monotonic() + 2
        while len(media.requests) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        started = time.monotonic()
        client.close()
        self.assertTrue(media.closed.wait(2))
        self.assertLess(time.monotonic() - started, 0.5)


class EscapeTests(unittest.TestCase):
    """Every value must read back unchanged from an attribute and from element text."""

    SAMPLES = ('plain', 'a&b', '<tag>', '"quoted"', "it's", 'both "\' quotes', 'tab\there',
               'line\nbreak', 'cr\rhere', ']]>', '&amp;', 'https://x.test/a?b=1&c=%3D&d="e"',
               'English (United States) original', 'Fran\u00e7ais \U0001F600', '')

    def test_attribute_values_read_back_unchanged(self):
        for value in self.SAMPLES:
            with self.subTest(value=value):
                element = ElementTree.fromstring('<a v=%s/>' % dash._attribute(value))
                self.assertEqual(value, element.get('v'))
                self.assertEqual(ElementTree.fromstring('<a v=%s/>' % quoteattr(value)).get('v'),
                                 element.get('v'), 'same value as xml.sax.saxutils.quoteattr')

    def test_text_reads_back_unchanged(self):
        for value in self.SAMPLES:
            if '\r' in value:
                continue  # XML parsers turn a carriage return in text into a line feed.
            with self.subTest(value=value):
                self.assertEqual(value, ElementTree.fromstring(
                    '<a>%s</a>' % dash._text_node(value)).text or '')
                self.assertEqual(escape(value), dash._text_node(value),
                                 'same text as xml.sax.saxutils.escape')


if __name__ == '__main__':
    unittest.main()
