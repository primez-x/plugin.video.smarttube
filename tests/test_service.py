"""Failure modes of the watch history in the background service, with a scripted player."""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / 'resources/lib'))
import extras  # noqa: E402
import innertube  # noqa: E402
import library  # noqa: E402
import net  # noqa: E402
import test_dash  # noqa: E402
from test_innertube import player_response  # noqa: E402

STREAM = 'https://example.test/manifest.mpd'
# SponsorBlock segments of hTqtGJwsJVE (3619.8 s), the video of the 2026-10-30 jump.
SEGMENTS = [{'category': category, 'start': start, 'end': end} for category, start, end in (
    ('selfpromo', 1029.415, 1121.464), ('filler', 1033.524, 1121.463),
    ('selfpromo', 2112.265, 2237.655), ('filler', 2112.311, 2237.647),
    ('selfpromo', 2782.47, 2835.201))]


class ServiceTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = tmp.name
        self.store = library.Store(self.profile)
        self.properties = {'SmartTube.VideoId': 'v1', 'SmartTube.StreamUrl': STREAM,
                           'SmartTube.Item': json.dumps({'type': 'video', 'id': 'v1', 'title': 'One',
                                                         'duration': 3000})}

    def run_service(self, ticks, on_tick=None, break_store=False, segments=None, total=3000, fetch=None):
        """ticks: (playing file, position or None) per loop pass of one second.

        With segments, SponsorBlock is on and returns those segments; fetch replaces the lookup.
        """
        state = {'tick': -1}
        def current():
            return ticks[state['tick']] if 0 <= state['tick'] < len(ticks) else ('', None)
        player = MagicMock()
        player.isPlayingVideo.side_effect = lambda: bool(current()[0])
        player.getPlayingFile.side_effect = lambda: current()[0]
        def position():
            if current()[1] is None:
                raise RuntimeError('not playing')
            return current()[1]
        player.getTime.side_effect = position
        player.getTotalTime.side_effect = lambda: total if current()[1] is not None else 0
        self.seeks = []
        player.seekTime.side_effect = lambda seconds: self.seeks.append((state['tick'], seconds))
        monitor = MagicMock()
        monitor.abortRequested.side_effect = lambda: state['tick'] >= len(ticks)
        def wait(seconds):
            if on_tick:
                on_tick(state['tick'])
            state['tick'] += 1
            return state['tick'] > len(ticks)
        self.waits = []
        def wake_wait(_monitor, wake, seconds):
            self.waits.append(seconds)
            return wait(seconds)
        state['tick'] = 0

        class Player(object):
            """Kodi's base class: the service overrides the callbacks."""

            def __init__(kodi_player):
                self.events = kodi_player

            def __getattr__(kodi_player, name):
                return getattr(player, name)

        xbmc = MagicMock(Player=Player, Monitor=lambda: monitor, LOGINFO=1, LOGWARNING=2)
        window = MagicMock()
        window.getProperty.side_effect = lambda key: self.properties.get(key, '')
        window.setProperty.side_effect = self.properties.__setitem__
        window.clearProperty.side_effect = lambda key: self.properties.pop(key, None)
        addon = MagicMock()
        addon.getAddonInfo.side_effect = lambda key: {
            'id': 'plugin.video.smarttube', 'path': str(ROOT) + '/', 'profile': self.profile}.get(key, '')
        addon.getSettingBool.side_effect = lambda setting_id: segments is not None and setting_id != 'dislikes'
        addon.getSetting.return_value = ''
        addon.getLocalizedString.side_effect = str
        xbmc.getInfoLabel.return_value = ''
        modules = {'xbmc': xbmc, 'xbmcgui': MagicMock(Window=lambda _: window),
                   'xbmcvfs': MagicMock(translatePath=lambda path: path),
                   'xbmcaddon': SimpleNamespace(Addon=lambda: addon)}
        clock = iter(range(0, 100000, 10))
        with patch.dict(sys.modules, modules), \
                patch.object(net, 'warm') as self.warm, \
                patch.object(extras, 'fetch_segments', side_effect=fetch or (
                    lambda video_id, categories: segments or [])) as self.fetch_segments:
            spec = importlib.util.spec_from_file_location('smarttube_service', ROOT / 'resources/lib/service.py')
            service = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(service)
            if break_store:
                service.STORE = library.Store(str(Path(self.profile) / 'missing' / 'x'))
                Path(self.profile, 'missing').write_text('blocks the directory')
            with patch.object(service.time, 'time', side_effect=lambda: next(clock)), \
                    patch.object(service, '_wait', side_effect=wake_wait):
                service.main()
        self.player = player
        return service, xbmc

    def history(self):
        return {entry['id']: entry for entry in self.store.load('history')}


class ServiceHistoryTests(ServiceTestCase):
    def test_progress_is_saved_and_the_final_position_kept_on_stop(self):
        self.run_service([(STREAM, 2947), (STREAM, 2948), (STREAM, 2949), (STREAM, 2950), ('', None)])
        entry = self.history()['v1']
        self.assertEqual((2950, 3000), (entry['position'], entry['total']))

    def test_resuming_does_not_reset_the_saved_position(self):
        self.store.record_progress({'type': 'video', 'id': 'v1'}, 1200, 3000)
        self.run_service([(STREAM, None)])
        self.assertEqual(1200, self.history()['v1']['position'])

    def test_a_video_removed_during_playback_stays_removed(self):
        def remove(tick):
            if tick == 1:
                self.store.remove('history', 'v1')
        self.run_service([(STREAM, 100), (STREAM, 101), (STREAM, 102), ('', None)], on_tick=remove)
        self.assertEqual({}, self.history())

    def test_other_files_and_mismatched_items_are_not_recorded(self):
        self.run_service([('smb://server/movie.mkv', 100), ('', None)])
        self.properties['SmartTube.Item'] = json.dumps({'type': 'video', 'id': 'other'})
        self.run_service([(STREAM, 100), ('', None)])
        self.properties['SmartTube.Item'] = ''
        self.run_service([(STREAM, 100), ('', None)])
        self.assertEqual({}, self.history())

    def test_a_blocked_manifest_directory_keeps_the_service_running(self):
        Path(self.profile, 'cache').write_text('blocks the directory')
        with patch.object(tempfile, 'mkdtemp', side_effect=OSError('tmpfs unavailable')):
            service, xbmc = self.run_service([(STREAM, 100), (STREAM, 101), ('', None)])
        self.assertTrue(any('DASH manifests not served' in str(call.args[0])
                            for call in xbmc.log.call_args_list))
        self.assertEqual(101, self.history()['v1']['position'])

    def test_an_unwritable_profile_keeps_the_service_running(self):
        service, xbmc = self.run_service([(STREAM, 100), (STREAM, 200), ('', None)], break_store=True)
        self.assertTrue(any('not saved' in str(call.args[0]) for call in xbmc.log.call_args_list))

    def test_live_stream_writes_history_once_without_periodic_or_stop_rewrites(self):
        self.properties['SmartTube.Item'] = json.dumps({
            'type': 'video', 'id': 'live1', 'title': 'Live', 'is_live': True})
        self.properties['SmartTube.VideoId'] = 'live1'
        writes = []
        original_record = library.Store.record_progress

        def spy_record(store_self, *args, **kwargs):
            writes.append((args, kwargs))
            return original_record(store_self, *args, **kwargs)

        with patch.object(library.Store, 'record_progress', spy_record):
            self.run_service(
                [(STREAM, 10), (STREAM, 11), (STREAM, 12), (STREAM, 13), ('', None)],
                total=0)
        self.assertEqual(1, len(writes))
        self.assertTrue(writes[0][1].get('create'))

    def test_progress_is_saved_at_least_every_thirty_seconds(self):
        writes = []
        original_record = library.Store.record_progress

        def spy_record(store_self, item, position, total, **kwargs):
            writes.append(position)
            return original_record(store_self, item, position, total, **kwargs)

        # The test clock moves ten seconds per time() call, so each tick is at least ten seconds.
        ticks = [(STREAM, 100 + n) for n in range(12)] + [('', None)]
        with patch.object(library.Store, 'record_progress', spy_record):
            self.run_service(ticks)
        self.assertGreaterEqual(len(writes), 3)

    def test_old_manifests_in_the_profile_cache_are_pruned(self):
        cache = Path(self.profile, 'cache')
        cache.mkdir()
        old = cache / 'dash-dQw4w9WgXcQ.mpd'
        old.write_text('<MPD/>')
        os.utime(old, (-10000, -10000))  # the test clock starts at 0
        self.run_service([('', None)] * 12)
        self.assertFalse(old.exists())

    def test_sponsorblock_segments_are_cached_across_replays(self):
        # First run fetches and caches SEGMENTS in SQLite.
        self.run_service([(STREAM, 1028), (STREAM, 1029), ('', None)], segments=SEGMENTS)
        # Second run passes segments=[] as fallback; only a cache hit skips at 1030.
        self.run_service([(STREAM, 1028), (STREAM, 1029), (STREAM, 1030), ('', None)], segments=[])
        self.assertEqual([(2, 1121.464)], self.seeks)


class ServiceResolveTests(ServiceTestCase):
    """The entry script asks the service for the stream of a click."""

    def setUp(self):
        super().setUp()
        self.properties = {}
        self.before = set(threading.enumerate())
        # No test reaches the media servers.
        patcher = patch.object(net, 'open_stream', side_effect=OSError('offline'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, target, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', int(self.properties['SmartTube.ManifestPort']), timeout=10)
        self.addCleanup(conn.close)
        conn.request('GET', target, headers=headers or {
            'X-SmartTube-Token': self.properties['SmartTube.ServerToken']})
        response = conn.getresponse()
        body = response.read()
        return response.status, json.loads(body) if response.status == 200 and target[:4] == '/res' else body

    def resolve(self, target, playback=None, on_answer=None, after=(), **kwargs):
        """Ask the running service for target on the first tick; return (status, answer)."""
        answers = []

        def on_tick(tick):
            if tick == 0:
                answers.append(self.ask('/resolve/' + target))
                if on_answer:
                    on_answer(answers[0][1])
        data = json.dumps(playback or self.vod()).encode()
        with patch.object(innertube, '_default_opener', return_value=data):
            self.run_service([('', None)] + list(after), on_tick=on_tick, **kwargs)
        self.assertEqual(set(), set(threading.enumerate()) - self.before, 'no thread outlives the service')
        return answers[0]

    @staticmethod
    def vod(**streaming):
        playback = player_response()
        playback['streamingData'] = streaming or {'adaptiveFormats': test_dash.FOUR_K}
        playback['captions']['playerCaptionsTracklistRenderer']['captionTracks'][0]['baseUrl'] += '&fmt=srv3'
        return playback

    def test_a_video_resolves_to_a_manifest_from_memory(self):
        seen = {}

        def on_answer(answer):
            seen.update(self.properties)
            seen['mpd'] = self.ask(answer['url'].split('127.0.0.1:' + self.properties['SmartTube.ManifestPort'], 1)[1])
        with patch.object(net, 'request', return_value=b'WEBVTT'):
            status, answer = self.resolve('play/?video_id=abc&history=1', on_answer=on_answer)
        self.assertEqual((200, True, 'dash', 'A Video', 'Channel One', 754, False), (
            status, answer['ok'], answer['kind'], answer['title'], answer['author'],
            answer['duration'], answer['is_live']))
        self.assertEqual((200, True), (seen['mpd'][0], b'/m/' in seen['mpd'][1]))
        self.assertRegex(answer['subtitles'][0], '^http://127.0.0.1:[0-9]+/s/[0-9a-f]{24}/0/captions.en.vtt$')
        self.assertEqual(('abc', answer['url'], 'abc'), (
            seen['SmartTube.VideoId'], seen['SmartTube.StreamUrl'], json.loads(seen['SmartTube.Item'])['id']))
        for name in ('ServerToken', 'ManifestPort', 'ManifestDir'):
            self.assertNotIn('SmartTube.' + name, self.properties)

    def test_a_stop_from_kodi_ends_the_downloads_of_the_started_video(self):
        sessions = []
        register = test_dash.dash.ManifestServer.register

        def on_answer(answer):
            self.events.onPlayBackStopped()  # The previous video stops after the click.
            self.assertFalse(sessions[0].cancelled)
            self.events.onPlayBackStarted()
            self.events.onPlayBackStopped()
            self.assertTrue(sessions[0].cancelled)
        with patch.object(net, 'request', return_value=b'WEBVTT'), \
                patch.object(test_dash.dash.ManifestServer, 'register', autospec=True,
                             side_effect=lambda server, session: (
                                 sessions.append(session), register(server, session))):
            self.resolve('play/?video_id=abc', on_answer=on_answer)
        self.assertEqual(1, len(sessions))

    def test_a_video_without_dash_uses_hls_with_vtt_captions(self):
        status, answer = self.resolve('play/?video_id=abc', self.vod(hlsManifestUrl='https://x.test/v.m3u8'))
        self.assertEqual(('https://x.test/v.m3u8', 'hls', ['https://example.test/captions?lang=en&fmt=vtt']),
                         (answer['url'], answer['kind'], answer['subtitles']))
        self.assertEqual('', self.properties['SmartTube.Item'])

    def test_an_unplayable_video_returns_the_reason_and_keeps_the_playing_video(self):
        self.properties['SmartTube.VideoId'] = 'playing'
        status, answer = self.resolve('play/?video_id=abc', {
            'playabilityStatus': {'status': 'UNPLAYABLE', 'reason': 'Video unavailable'}})
        self.assertEqual((200, {'ok': False, 'reason': 'Video unavailable'}), (status, answer))
        self.assertEqual('playing', self.properties['SmartTube.VideoId'])

    def test_a_live_channel_plays_the_listed_stream_or_looks_up_the_channel(self):
        channel = 'UC' + 'a' * 22
        live = self.vod(hlsManifestUrl='https://x.test/live.m3u8')
        live['videoDetails'].update(isLive=True)
        cache = library.Cache(str(Path(self.profile, 'cache')))
        self.addCleanup(cache.close)
        cache.set('live:' + channel, {'id': 'listed'}, 10 ** 9, now=0)
        with patch.object(innertube, 'channel_live', return_value={'id': 'current'}) as lookup:
            _, answer = self.resolve('play/?channel_id=' + channel, live)
            self.assertEqual(('listed', True), (self.properties['SmartTube.VideoId'], answer['is_live']))
            lookup.assert_not_called()
            _, answer = self.resolve('channel/%s/live' % channel, self.vod(hlsManifestUrl='https://x.test/v.m3u8'))
            self.assertEqual('current', self.properties['SmartTube.VideoId'])
        with patch.object(innertube, 'channel_live', return_value=None):
            _, answer = self.resolve('play/?channel_id=' + 'UC' + 'b' * 22)
        self.assertEqual({'ok': False, 'reason': '32013'}, answer)

    def test_a_trailer_plays_the_best_match(self):
        with patch.object(innertube, 'find_trailers', return_value=[{'id': 'trailer1'}]) as find, \
                patch.object(net, 'request', return_value=b'WEBVTT'):
            _, answer = self.resolve('trailer/?title=Am%C3%A9lie+2&year=2001&media_type=movie')
        self.assertEqual(('Am\u00e9lie 2', '2001', 'movie'), find.call_args.args)
        self.assertTrue(answer['url'].endswith('/dash-trailer1.mpd'))
        with patch.object(innertube, 'find_trailers', return_value=[]):
            self.assertEqual({'ok': False, 'reason': '32019'}, self.resolve('trailer/?title=x&year=2001')[1])

    def test_errors_and_other_routes_go_to_the_plugin(self):
        with patch.object(innertube, 'find_trailers', side_effect=innertube.InnertubeError('offline')):
            for target in ('trailer/?title=x&year=2001', 'trailer/?title=x&year=bad', 'play/?playlist_id=PLx',
                           'trailer/?title=x&year=2001&mode=lookup', 'play/'):
                with self.subTest(target=target):
                    self.assertEqual(404, self.resolve(target)[0])

    def test_a_slow_sponsorblock_answer_neither_blocks_the_start_nor_runs_twice(self):
        answered = threading.Event()
        order = []

        def fetch(video_id, categories):
            answered.wait(5)
            order.append('segments')
            return SEGMENTS

        def on_answer(answer):
            order.append('resolved')

        stream = 'http://x.test/v.m3u8'
        original = self.run_service

        def run_service(ticks, on_tick=None, **kwargs):
            def tick(number):
                on_tick(number)
                if number == 2:
                    answered.set()
                    time.sleep(0.3)
            return original(ticks, on_tick=tick, **kwargs)
        self.run_service = run_service
        self.resolve('play/?video_id=abc', self.vod(hlsManifestUrl=stream), on_answer=on_answer, segments=[],
                     fetch=fetch, after=[(stream, second) for second in (1026, 1027, 1028, 1029, 1030)] + [('', None)])
        self.assertEqual(['resolved', 'segments'], order)
        self.assertEqual(1, self.fetch_segments.call_count)
        self.assertEqual([(5, 1121.464)], self.seeks)

    def test_the_connection_to_youtube_is_warmed_at_most_every_30_seconds(self):
        def on_tick(tick):
            if tick == 0:
                self.assertEqual(204, self.ask('/warm')[0])
                self.assertEqual(403, self.ask('/warm', {'X-SmartTube-Token': 'x'})[0])
        self.run_service([('', None)], on_tick=on_tick)
        self.warm.assert_called_once_with('https://www.youtube.com')

    def test_a_stop_cancels_the_downloads_and_saves_the_position(self):
        service = ServiceWaitTests.load(self)
        calls = []

        class Player(object):
            pass
        service.xbmc.Player = Player
        player = service._make_player(lambda: calls.append('flush'), None, lambda: calls.append('stop'))
        for event in (player.onPlayBackPaused, player.onPlayBackStopped,
                      player.onPlayBackEnded, player.onPlayBackError):
            event()
        self.assertEqual(['flush', 'stop', 'stop', 'stop'], calls)

    def test_adjust_refresh_setting_and_session_resolution_override(self):
        service = ServiceWaitTests.load(self)
        service.xbmc.executeJSONRPC.return_value = json.dumps({'result': {'value': 2}})
        self.assertTrue(service._settings()['adjust_refresh'])
        service.xbmc.executeJSONRPC.return_value = json.dumps({'result': {'value': 0}})
        self.assertFalse(service._settings()['adjust_refresh'])
        # With adjust_refresh enabled, _session passes max_width=0, max_height=0 even on a 1080p GUI.
        service.xbmc.getInfoLabel.side_effect = lambda key: {
            'System.ScreenWidth': '1920', 'System.ScreenHeight': '1080',
            'System.SupportedHDRTypes': 'HDR10', 'System.BuildVersion': '21.3',
        }.get(key, '')
        resolver = service._Resolver(MagicMock(), MagicMock(), lambda: {
            'hdr': 'on', 'language': 'en', 'region': 'US', 'adjust_refresh': True})
        resolver.manifests = SimpleNamespace(port=12345)
        with patch.object(service.dash, 'build_prefetch_session', return_value=None) as build:
            resolver._session('abc', {'adaptive': test_dash.FOUR_K, 'captions': []})
        self.assertEqual((0, 0), (build.call_args.kwargs['max_width'], build.call_args.kwargs['max_height']))
        resolver.close()

    def test_disconnected_resolve_aborts_stalled_request(self):
        silent = test_dash.MediaServer(self, 'silent')
        started = time.monotonic()

        def on_tick(tick):
            if tick == 0:
                conn = http.client.HTTPConnection(
                    '127.0.0.1', int(self.properties['SmartTube.ManifestPort']), timeout=5)
                conn.request('GET', '/resolve/play/?video_id=abc', headers={
                    'X-SmartTube-Token': self.properties['SmartTube.ServerToken']})
                deadline = time.monotonic() + 2
                while not silent.requests and time.monotonic() < deadline:
                    time.sleep(0.01)
                conn.close()
                self.assertTrue(silent.closed.wait(2))

        with patch.object(innertube, 'V1_URL', 'http://' + silent.host + '/{endpoint}?key={key}'):
            self.run_service([('', None)], on_tick=on_tick)
        self.assertLess(time.monotonic() - started, 2.0)


class ServiceRefreshTests(ServiceTestCase):
    """Background refresh shares the Python GIL with playback and the plugin."""

    def test_background_refresh_runs_only_while_nothing_plays(self):
        import threading
        import time as real_time
        import refresh
        state = {'tick': 0}
        steps = []

        class Refresher(object):
            def __init__(self, store, cache, log=None):
                pass

            def step(self, stop, hl='en', gl='US'):
                started = state['tick']
                steps.append([started, (hl, gl), None])
                steps[-1][2] = stop.wait(5)  # True: playback or the service exit stopped the step

        def on_tick(tick):
            real_time.sleep(0.05)  # let the refresh thread run before the next tick
            state['tick'] = tick + 1

        before = set(threading.enumerate())
        with patch.object(refresh, 'Refresher', Refresher):
            self.run_service([('', None), ('', None), (STREAM, 100), (STREAM, 101), ('', None)],
                             on_tick=on_tick)
        self.assertEqual(set(), set(threading.enumerate()) - before, 'no thread outlives the service')
        self.assertEqual(2, len(steps))
        self.assertTrue(all(stopped for _, _, stopped in steps))
        self.assertEqual([0, 4], [started for started, _, _ in steps])
        self.assertEqual(('en', 'US'), steps[0][1])


class ServiceSkipTests(ServiceTestCase):
    """Kodi reports transient positions while a seek or a stall recovery runs."""

    def play(self, positions, total=3619.776, segments=SEGMENTS):
        self.run_service([(STREAM, position) for position in positions] + [('', None)],
                         segments=segments, total=total)
        return self.seeks

    def test_a_segment_skips_once_when_playback_enters_it(self):
        self.assertEqual([(2, 1121.464)], self.play([1028, 1029, 1030, 1121.4, 1122.4]))

    def test_a_position_reported_during_a_stall_recovery_does_not_skip(self):
        # Kodi reseeked to 1138.8 after a wedged decoder and reported 2150 once.
        self.assertEqual([(2, 1121.464)], self.play(
            [1028, 1029, 1030, 1121.4, 1138.8, 2150.0, 1139.9, 1140.9]))

    def test_a_position_at_the_end_during_a_seek_does_not_stop_playback(self):
        outro = SEGMENTS + [{'category': 'outro', 'start': 3600.0, 'end': 3619.7}]
        self.assertEqual([], self.play([500, 501, 3619.03, 502, 503], segments=outro))
        self.player.stop.assert_not_called()
        self.player.playnext.assert_not_called()

    def test_a_user_seek_into_a_segment_skips_once_playback_continues(self):
        self.assertEqual([(3, 2237.655)], self.play([101, 102, 2120, 2121, 2237.7, 2238.7]))

    def test_a_paused_video_inside_a_segment_waits_for_playback(self):
        self.assertEqual([(3, 2237.655)], self.play([2112.5, 2112.5, 2112.5, 2113.5, 2237.7]))

    def test_the_history_keeps_the_last_continuous_position(self):
        self.properties['SmartTube.Item'] = json.dumps({'type': 'video', 'id': 'v1'})
        self.play([100, 101, 3619.03], segments=None)
        entry = self.history()['v1']
        self.assertEqual((101, 3619), (entry['position'], entry['total']))


class ServiceWaitTests(unittest.TestCase):
    """The idle wait must end when Kodi starts a video, not after five seconds."""

    def load(self):
        addon = MagicMock()
        addon.getAddonInfo.side_effect = lambda key: {'path': str(ROOT) + '/'}.get(key, '')
        modules = {'xbmc': MagicMock(), 'xbmcgui': MagicMock(),
                   'xbmcvfs': MagicMock(translatePath=lambda path: tempfile.gettempdir()),
                   'xbmcaddon': SimpleNamespace(Addon=lambda: addon)}
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location('smarttube_service_wait', ROOT / 'resources/lib/service.py')
            service = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(service)
        return service

    def run_wait(self, seconds, start_at=None, abort_at=None):
        """Drive _wait with a monitor whose waitForAbort runs Kodi callbacks and moves a fake clock."""
        import threading

        service = self.load()
        started = threading.Event()
        clock = {'now': 0.0, 'slices': []}
        monitor = MagicMock()
        monitor.abortRequested.side_effect = lambda: abort_at is not None and len(clock['slices']) >= abort_at

        def wait_for_abort(timeout):
            clock['slices'].append(timeout)
            clock['now'] += timeout
            if start_at is not None and len(clock['slices']) >= start_at:
                started.set()  # Kodi runs onAVStarted inside waitForAbort.
            return abort_at is not None and len(clock['slices']) >= abort_at

        monitor.waitForAbort.side_effect = wait_for_abort
        with patch.object(service.time, 'monotonic', side_effect=lambda: clock['now']):
            aborted = service._wait(monitor, started, seconds)
        return service, aborted, clock['slices']

    def test_a_playback_start_ends_the_idle_wait_after_one_slice(self):
        service, aborted, slices = self.run_wait(5, start_at=2)
        self.assertFalse(aborted)
        self.assertEqual(2, len(slices))
        self.assertTrue(all(timeout <= service.WAKE_CHECK_INTERVAL for timeout in slices))

    def test_an_abort_ends_the_wait(self):
        _service, aborted, slices = self.run_wait(5, abort_at=3)
        self.assertTrue(aborted)
        self.assertEqual(3, len(slices))

    def test_the_wait_lasts_the_full_interval_without_a_start(self):
        service, aborted, slices = self.run_wait(1)
        self.assertFalse(aborted)
        self.assertAlmostEqual(1.0, sum(slices))
        self.assertEqual(round(1 / service.WAKE_CHECK_INTERVAL), len(slices))

if __name__ == '__main__':
    unittest.main()
