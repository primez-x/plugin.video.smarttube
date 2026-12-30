"""Exercise Kodi entry points with offline YouTube response replays."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / 'resources/lib'))
import innertube
from test_innertube import player_response
from test_feeds import feed

CHANNEL = 'UC' + 'a' * 22
OTHER = 'UC' + 'b' * 22


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.settings = {'language': 'en', 'region': 'US'}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name)
        (self.profile / 'settings.xml').write_text(
            '<settings version="2"><setting id="followed_channels">%s</setting></settings>' % CHANNEL)
        self.addon = MagicMock()
        self.addon.getAddonInfo.side_effect = lambda key: {
            'id': 'plugin.video.smarttube', 'path': str(ROOT) + '/',
            'name': 'SmartTube', 'icon': '', 'profile': str(self.profile)}.get(key, '')
        self.addon.getSetting.side_effect = lambda key: self.settings.get(key, '')
        self.addon.setSetting.side_effect = self.settings.__setitem__
        self.addon.getSettingBool.return_value = False
        self.addon.getLocalizedString.side_effect = str
        self.gui = MagicMock()
        self.gui.ListItem.side_effect = lambda *a, **kw: MagicMock()
        self.kodi = MagicMock()
        self.xbmc = MagicMock()
        self.vfs = MagicMock()
        self.vfs.translatePath.side_effect = lambda path: path
        self.modules = patch.dict(sys.modules, {
            'xbmc': self.xbmc, 'xbmcgui': self.gui, 'xbmcplugin': self.kodi,
            'xbmcvfs': self.vfs, 'xbmcaddon': SimpleNamespace(Addon=lambda: self.addon)})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        spec = importlib.util.spec_from_file_location('smarttube_plugin', ROOT / 'resources/lib/plugin.py')
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.addCleanup(self.plugin.CACHE.close)

    def replay(self, name):
        data = (ROOT / 'tests/fixtures' / (name + '.json')).read_bytes()
        return patch.object(innertube, '_default_opener', return_value=data)

    def run_route(self, path, query=''):
        self.plugin.main(['plugin://plugin.video.smarttube/' + path, '7', '?' + query])

    def test_trailer_play_resolves_best_result(self):
        with self.replay('trailers'), patch.object(self.plugin, '_resolve_play') as play:
            self.run_route('trailer', 'title=Orbit&year=2026')
        play.assert_called_once_with(7, 'official001')
        self.kodi.endOfDirectory.assert_not_called()

    def test_trailer_lookup_lists_playable_art_without_playback(self):
        with self.replay('trailers'), patch.object(self.plugin, '_resolve_play') as play:
            self.run_route('trailer', 'title=Orbit&year=2026&mode=lookup')
        play.assert_not_called()
        self.assertEqual(1, self.kodi.addDirectoryItems.call_count)
        listed = self.listed()
        self.assertEqual(2, len(listed))
        handle, url, item, folder = listed[0]
        self.assertEqual((7, 'plugin://plugin.video.smarttube/play/?video_id=official001', False),
                         (handle, url, folder))
        item.setProperty.assert_any_call('Starlight.Source', 'YouTube')
        item.setProperty.assert_any_call('IsPlayable', 'true')
        self.assertEqual('https://example.test/thumb.jpg', item.setArt.call_args.args[0]['landscape'])
        self.kodi.setResolvedUrl.assert_not_called()
        self.kodi.endOfDirectory.assert_called_once_with(7)

    def test_no_trailer_and_network_error_resolve_failure(self):
        for error in (False, True):
            self.kodi.reset_mock()
            with patch.object(innertube, 'find_trailers', **(
                    {'side_effect': innertube.InnertubeError('offline')} if error else {'return_value': []})):
                self.run_route('trailer', 'title=Orbit&year=2026')
            self.assertEqual((7, False), self.kodi.setResolvedUrl.call_args.args[:2])
            self.kodi.endOfDirectory.assert_not_called()

    def test_invalid_trailer_does_not_escape_or_start_network(self):
        with patch.object(innertube, 'find_trailers') as find:
            self.run_route('trailer', 'title=Orbit&year=bad')
        find.assert_not_called()
        self.assertEqual((7, False), self.kodi.setResolvedUrl.call_args.args[:2])

    def test_live_row_rechecks_channel_on_play_and_has_live_properties(self):
        with self.replay('live'):
            self.run_route('live_now')
        listed = self.listed()
        self.assertEqual(1, len(listed))
        handle, url, item, folder = listed[0]
        self.assertEqual((7, False), (handle, folder))
        self.assertEqual('plugin://plugin.video.smarttube/play/?channel_id=' + CHANNEL + '&live=1', url)
        item.setProperty.assert_any_call('Starlight.Source', 'YouTube')
        item.setProperty.assert_any_call('IsLive', 'true')
        item.setProperty.assert_any_call('Starlight.IsLive', 'true')
        self.kodi.setResolvedUrl.assert_not_called()

    def test_legacy_follows_migrate_and_union_with_supplied_channels(self):
        with patch.object(innertube, 'live_now', return_value=([], [])) as live:
            self.run_route('live_now', 'channel_ids=' + OTHER + ',' + CHANNEL)
        self.assertEqual([CHANNEL, OTHER], live.call_args.args[0])
        self.assertEqual([CHANNEL], [e['id'] for e in self.plugin.STORE.load('follows')])

    def test_follow_and_unfollow_through_manage(self):
        self.run_route('manage/', 'op=remove&list=follows&id=' + CHANNEL)
        self.assertEqual([], self.plugin.STORE.load('follows'))
        item = json.dumps({'type': 'channel', 'id': OTHER, 'title': 'Other'})
        self.run_route('manage/', 'op=add&list=follows&item=' + item)
        self.assertEqual([OTHER], [e['id'] for e in self.plugin.STORE.load('follows')])
        self.run_route('manage/', 'op=add&list=follows&item=' + json.dumps({'id': '../x'}))
        self.assertEqual([OTHER], [e['id'] for e in self.plugin.STORE.load('follows')])
        self.xbmc.executebuiltin.assert_any_call('Container.Refresh')
        self.kodi.endOfDirectory.assert_not_called()

    def listed(self):
        rows = []
        for call in self.kodi.addDirectoryItems.call_args_list:
            handle, items = call.args[:2]
            for url, list_item, folder in items:
                rows.append((handle, url, list_item, folder))
        return rows

    def test_home_lists_every_section(self):
        self.run_route('')
        urls = [args[1] for args in self.listed()]
        self.assertEqual(len(self.plugin.SECTIONS), len(urls))
        for path in ('subscriptions/', 'continue/', 'trending/', 'live_now/', 'explore/gaming/'):
            self.assertIn('plugin://plugin.video.smarttube/' + path, urls)
        self.assertTrue(all(folder for _, _, _, folder in self.listed()))

    def test_subscriptions_list_newest_uploads_with_history_play_urls(self):
        uploads = feed(CHANNEL, [
            ('old00000001', 'Old', 'watch?v=old00000001', '2026-10-01T00:00:00+00:00'),
            ('new00000001', 'New', 'watch?v=new00000001', '2026-10-29T00:00:00+00:00'),
            ('short000001', 'Short', 'shorts/short000001', '2026-10-30T00:00:00+00:00')])
        with patch.object(innertube, '_default_get', return_value=uploads) as get:
            self.run_route('subscriptions/')
            self.run_route('subscriptions/')
        self.assertEqual(1, get.call_count, 'the second call reads the feed cache')
        urls = [args[1] for args in self.listed()]
        self.assertEqual(['plugin://plugin.video.smarttube/play/?video_id=new00000001&history=1',
                          'plugin://plugin.video.smarttube/play/?video_id=old00000001&history=1'],
                         urls[:2])
        self.assertEqual(4, len(urls))

    def test_unreachable_subscriptions_fail_the_listing(self):
        with patch.object(innertube, '_default_get', side_effect=OSError('offline')):
            self.run_route('subscriptions/')
        self.kodi.endOfDirectory.assert_called_once_with(7, succeeded=False)

    def test_watch_later_round_trip_and_context_toggle(self):
        item = json.dumps({'type': 'video', 'id': 'saved000001', 'title': 'Saved', 'channel_id': CHANNEL})
        self.run_route('manage/', 'op=add&list=watch_later&item=' + item)
        self.run_route('watch_later/')
        (_, url, list_item, folder), = self.listed()
        self.assertEqual(('plugin://plugin.video.smarttube/play/?video_id=saved000001&history=1', False),
                         (url, folder))
        labels = [label for label, _ in list_item.addContextMenuItems.call_args.args[0]]
        self.assertEqual(['32070', '32071', '32073', '32018'], labels)

    def test_history_continue_and_resume_points(self):
        store = self.plugin.STORE
        store.record_progress({'type': 'video', 'id': 'done0000001', 'title': 'Done'}, 590, 600)
        store.record_progress({'type': 'video', 'id': 'half0000001', 'title': 'Half'}, 300, 600)
        self.run_route('continue/')
        (_, url, list_item, _), = self.listed()
        self.assertIn('half0000001', url)
        list_item.getVideoInfoTag.return_value.setResumePoint.assert_called_once_with(300, 600)
        labels = [label for label, _ in list_item.addContextMenuItems.call_args.args[0]]
        self.assertEqual(['32074', '32075'], labels[-2:])
        self.kodi.reset_mock()
        self.run_route('history/')
        self.assertEqual(2, len(self.listed()))

    def test_long_category_pages_split_locally(self):
        rows = [{'type': 'video', 'id': 'v%03d' % n, 'title': str(n)} for n in range(130)]
        with patch.object(innertube, 'explore', return_value=(rows, 'ignored')):
            self.run_route('explore/news/', 'page=2')
        urls = [args[1] for args in self.listed()]
        self.assertEqual(61, len(urls))
        self.assertIn('video_id=v060', urls[0])
        self.assertEqual('plugin://plugin.video.smarttube/explore/news/?page=3', urls[-1])

    def test_clear_needs_confirmation(self):
        self.plugin.STORE.add('searches', {'id': 'cats'})
        self.gui.Dialog.return_value.yesno.return_value = False
        self.run_route('manage/', 'op=clear&list=searches')
        self.assertEqual(1, len(self.plugin.STORE.load('searches')))
        self.gui.Dialog.return_value.yesno.return_value = True
        self.run_route('manage/', 'op=clear&list=searches')
        self.assertEqual([], self.plugin.STORE.load('searches'))

    def test_search_prompt_records_query_and_menu_lists_it(self):
        self.gui.Dialog.return_value.input.return_value = ' cats '
        self.run_route('search/new/')
        self.kodi.endOfDirectory.assert_called_once_with(7, succeeded=False)
        self.xbmc.executebuiltin.assert_called_with(
            'Container.Update(plugin://plugin.video.smarttube/search/?q=cats)')
        self.kodi.reset_mock()
        self.run_route('search/')
        urls = [args[1] for args in self.listed()]
        self.assertEqual(['plugin://plugin.video.smarttube/search/new/',
                          'plugin://plugin.video.smarttube/search/?q=cats'], urls)

    def test_widget_search_does_not_record_history(self):
        with self.replay('trailers'):
            self.run_route('search/', 'q=orbit')
        self.assertEqual([], self.plugin.STORE.load('searches'))
        self.assertTrue(self.listed())

    def test_takeout_import_adds_channels(self):
        self.gui.Dialog.return_value.browseSingle.return_value = '/media/subscriptions.csv'
        self.vfs.File.return_value.read.return_value = (
            'Channel Id,Channel Url,Channel Title\n' + CHANNEL + ',u,Known\n' + OTHER + ',u,Other\n')
        self.addon.getLocalizedString.side_effect = lambda string_id: (
            'New channels followed: %d' if string_id == 32083 else str(string_id))
        self.plugin.main(['plugin://plugin.video.smarttube/import_subscriptions/', '-1', ''])
        self.assertEqual([CHANNEL, OTHER], [e['id'] for e in self.plugin.STORE.load('follows')])
        self.gui.Dialog.return_value.notification.assert_called_once()
        self.assertEqual('New channels followed: 1',
                         self.gui.Dialog.return_value.notification.call_args.args[1])
        self.kodi.endOfDirectory.assert_not_called()

    def test_offline_live_listing_reports_failure(self):
        with patch.object(innertube, 'live_now', return_value=([], [CHANNEL])):
            self.run_route('live_now')
        self.gui.Dialog.return_value.notification.assert_called()
        self.kodi.endOfDirectory.assert_called_once_with(7, succeeded=False)

    def test_history_play_hands_the_item_to_the_service(self):
        playback = player_response()
        playback['videoDetails']['channelId'] = CHANNEL
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()):
            self.run_route('play/', 'video_id=abc&history=1')
        item = dict(call.args for call in self.gui.Window.return_value.setProperty.call_args_list)
        self.assertEqual({'type': 'video', 'id': 'abc', 'title': 'A Video', 'author': 'Channel One',
                          'channel_id': CHANNEL, 'duration': 754, 'is_live': False,
                          'thumbnail': 'https://i.ytimg.com/vi/abc/hqdefault.jpg'},
                         json.loads(item['SmartTube.Item']))

    def test_live_play_uses_current_response(self):
        with self.replay('live'), patch.object(self.plugin, '_resolve_play') as play:
            self.run_route('play/', 'channel_id=' + CHANNEL + '&live=1')
        play.assert_called_once_with(7, 'livevideo01', prefer_live=True)

    def test_recorded_trailer_request_reaches_resolved_stream(self):
        self._replay_complete_playback('trailer',
            'title=Orbit&year=2026', 'recorded_trailers', live=False)

    def test_recorded_live_request_reaches_resolved_stream(self):
        self._replay_complete_playback('play/',
            'channel_id=' + CHANNEL + '&live=1', 'recorded_live', live=True)

    def _play_adaptive(self, hdr_types='', port='41234', kodi='21.3 (21.3.0) Git:20261016-p3i', **streaming):
        import test_dash
        playback = player_response()
        playback['streamingData'] = dict({'adaptiveFormats': test_dash.FOUR_K}, **streaming)
        self.xbmc.getInfoLabel.side_effect = lambda label: {
            'System.SupportedHDRTypes': hdr_types, 'System.BuildVersion': kodi}.get(label, '')
        self.gui.Window.return_value.getProperty.side_effect = lambda key: (
            port if key == 'SmartTube.ManifestPort' else '')
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()):
            self.run_route('play/', 'video_id=abc')
        self.assertEqual((7, True), self.kodi.setResolvedUrl.call_args.args[:2])
        return self.gui.ListItem.call_args.kwargs.get('path') or self.gui.ListItem.call_args.args[0]

    def manifest(self):
        return (self.profile / 'cache' / 'dash-abc.mpd').read_text()

    def test_adaptive_formats_play_from_a_dash_manifest_served_by_the_service(self):
        url = self._play_adaptive()
        self.assertEqual('http://127.0.0.1:41234/dash-abc.mpd', url)
        self.assertIn('id="315"', self.manifest())
        self.assertNotIn('id="337"', self.manifest())
        resolved = self.kodi.setResolvedUrl.call_args.args[2]
        resolved.setProperty.assert_any_call('inputstream', 'inputstream.adaptive')
        resolved.setMimeType.assert_called_with('application/dash+xml')
        self.gui.Window.return_value.setProperty.assert_any_call('SmartTube.StreamUrl', url)

    def test_a_video_id_with_a_path_writes_no_manifest(self):
        import test_dash
        playback = player_response()
        playback['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K,
                                     'hlsManifestUrl': 'https://example.test/video.m3u8'}
        self.gui.Window.return_value.getProperty.side_effect = lambda key: (
            '41234' if key == 'SmartTube.ManifestPort' else '')
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()):
            self.run_route('play/', 'video_id=../../outside')
        self.assertEqual([], sorted(str(path) for path in self.profile.rglob('*.mpd')))
        self.assertEqual('https://example.test/video.m3u8',
                         self.gui.ListItem.call_args.kwargs.get('path') or self.gui.ListItem.call_args.args[0])

    def test_an_hdr_display_gets_the_hdr_streams_on_kodi_22(self):
        self._play_adaptive('HDR10, HLG', kodi='22.0-ALPHA2 (21.90.802) Git:20261001')
        self.assertIn('id="337"', self.manifest())

    def test_kodi_21_gets_sdr_streams_on_an_hdr_display(self):
        # Kodi 21 never reports HDR for inputstream add-on streams (fixed upstream
        # in 085c4d3), so the TV would show HDR video as SDR with wrong colours.
        self._play_adaptive('HDR10, HLG, Dolby Vision')
        self.assertIn('id="315"', self.manifest())
        self.assertNotIn('id="337"', self.manifest())

    def test_hdr_on_plays_hdr_on_kodi_21_with_hdr_support(self):
        # Firmware with the 085c4d3 backport reports HDR but still says Kodi 21.
        self.settings['hdr'] = 'on'
        self._play_adaptive('HDR10, HLG')
        self.assertIn('id="337"', self.manifest())

    def test_hdr_on_plays_sdr_on_a_display_without_hdr(self):
        self.settings['hdr'] = 'on'
        self._play_adaptive('')
        self.assertNotIn('id="337"', self.manifest())

    def test_hdr_off_plays_sdr_on_kodi_22(self):
        self.settings['hdr'] = 'off'
        self._play_adaptive('HDR10, HLG', kodi='22.0-ALPHA2 (21.90.802) Git:20261001')
        self.assertNotIn('id="337"', self.manifest())

    def test_without_the_manifest_server_playback_uses_hls(self):
        url = self._play_adaptive(port='', hlsManifestUrl='https://example.test/vod.m3u8')
        self.assertEqual('https://example.test/vod.m3u8', url)

    def test_without_dash_playback_asks_the_next_client_for_hls(self):
        # android_testsuite gives adaptive formats but no HLS manifest; without
        # the manifest server, playback must not drop to the 360p file.
        import test_dash
        android = player_response()
        android['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K,
                                    'formats': player_response()['streamingData']['formats']}
        ios = player_response()
        ios['streamingData'] = {'hlsManifestUrl': 'https://example.test/ios.m3u8'}
        clients = []
        def transport(url, data, headers, timeout):
            name = json.loads(data)['context']['client']['clientName']
            clients.append(name)
            return json.dumps(ios if name == 'IOS' else android).encode()
        self.gui.Window.return_value.getProperty.side_effect = lambda key: ''
        with patch.object(innertube, '_default_opener', side_effect=transport):
            self.run_route('play/', 'video_id=abc')
        self.assertEqual('https://example.test/ios.m3u8',
                         self.gui.ListItem.call_args.kwargs.get('path'))
        self.assertEqual(['ANDROID', 'IOS'], clients)

    def _play_from_clients(self, responses, port=''):
        """Play abc; return the path and the clients asked. Without a port, no manifest server."""
        clients = []
        def transport(url, data, headers, timeout):
            name = json.loads(data)['context']['client']['clientName']
            clients.append(name)
            return json.dumps(responses[name]).encode()
        self.gui.Window.return_value.getProperty.side_effect = lambda key: (
            port if key == 'SmartTube.ManifestPort' else '')
        with patch.object(innertube, '_default_opener', side_effect=transport):
            self.run_route('play/', 'video_id=abc')
        resolved = self.kodi.setResolvedUrl.call_args.args[1]
        return resolved and self.gui.ListItem.call_args.kwargs.get('path'), clients

    @staticmethod
    def _progressive(url):
        playback = player_response()
        playback['streamingData'] = {'formats': [
            {'itag': 22, 'url': url, 'height': 720, 'mimeType': 'video/mp4'}]}
        return playback

    def test_a_later_progressive_file_plays_when_the_first_client_has_only_adaptive_formats(self):
        import test_dash
        android = player_response()
        android['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
        path, clients = self._play_from_clients({
            'ANDROID': android, 'IOS': self._progressive('https://example.test/ios.mp4'),
            'ANDROID_VR': self._progressive('https://example.test/vr.mp4')})
        self.assertEqual('https://example.test/ios.mp4', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_each_client_is_asked_once_when_every_client_has_only_progressive_files(self):
        path, clients = self._play_from_clients({
            name: self._progressive('https://example.test/%s.mp4' % name)
            for name in ('ANDROID', 'IOS', 'ANDROID_VR')})
        self.assertEqual('https://example.test/ANDROID.mp4', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_dash_from_a_later_client_beats_an_earlier_hls_manifest(self):
        import test_dash
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        ios = player_response()
        ios['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
        path, clients = self._play_from_clients(
            {'ANDROID': android, 'IOS': ios, 'ANDROID_VR': android}, port='41234')
        self.assertEqual('http://127.0.0.1:41234/dash-abc.mpd', path)
        self.assertEqual(['ANDROID', 'IOS'], clients)

    def test_an_hls_manifest_beats_a_later_progressive_file(self):
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        path, clients = self._play_from_clients({
            'ANDROID': android, 'IOS': self._progressive('https://example.test/ios.mp4'),
            'ANDROID_VR': self._progressive('https://example.test/vr.mp4')}, port='41234')
        self.assertEqual('https://example.test/android.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_a_failed_manifest_write_keeps_the_earlier_hls(self):
        import test_dash
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        ios = player_response()
        ios['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
        write_text = self.plugin.library.write_text
        def full_disk(path, text):
            if path.endswith('.mpd'):
                raise OSError('disk full')
            write_text(path, text)
        with patch.object(self.plugin.library, 'write_text', side_effect=full_disk):
            path, clients = self._play_from_clients(
                {'ANDROID': android, 'IOS': ios, 'ANDROID_VR': ios}, port='41234')
        self.assertEqual('https://example.test/android.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_an_unwritable_manifest_keeps_the_earlier_hls(self):
        # An unpaired surrogate in a track name is not valid XML or UTF-8.
        import test_dash
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        ios = player_response()
        ios['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K[:-3] + [test_dash.audio(
            140, track=('en.4', 'English \ud800', True))]}
        path, clients = self._play_from_clients(
            {'ANDROID': android, 'IOS': ios, 'ANDROID_VR': ios}, port='41234')
        self.assertEqual('https://example.test/android.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_malformed_adaptive_formats_keep_the_earlier_hls(self):
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        ios = player_response()
        ios['streamingData'] = {'adaptiveFormats': 42}
        path, clients = self._play_from_clients(
            {'ANDROID': android, 'IOS': ios, 'ANDROID_VR': ios}, port='41234')
        self.assertEqual('https://example.test/android.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_an_infinite_duration_keeps_the_earlier_hls(self):
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        ios = player_response()
        ios['videoDetails']['lengthSeconds'] = float('inf')  # JSON Infinity
        ios['streamingData'] = {}
        path, clients = self._play_from_clients(
            {'ANDROID': android, 'IOS': ios, 'ANDROID_VR': ios}, port='41234')
        self.assertEqual('https://example.test/android.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_a_recorded_live_video_plays_dash(self):
        import test_dash
        recorded = player_response()
        recorded['videoDetails'].update(isLiveContent=True, isLive=False)
        recorded['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
        path, clients = self._play_from_clients({'ANDROID': recorded}, port='41234')
        self.assertEqual('http://127.0.0.1:41234/dash-abc.mpd', path)
        self.assertEqual(['ANDROID'], clients)

    def test_reversed_byte_ranges_keep_the_earlier_hls(self):
        # ISA would request bytes=2000-220, which the server rejects.
        import test_dash
        android = player_response()
        android['streamingData'] = {'hlsManifestUrl': 'https://example.test/android.m3u8'}
        ios = player_response()
        ios['streamingData'] = {'adaptiveFormats': [
            dict(fmt, indexRange={'start': '2000', 'end': '220'}) for fmt in test_dash.FOUR_K]}
        path, clients = self._play_from_clients(
            {'ANDROID': android, 'IOS': ios, 'ANDROID_VR': ios}, port='41234')
        self.assertEqual('https://example.test/android.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)

    def test_a_later_client_restriction_is_not_the_reason(self):
        # The first client answers, but no stream can play without the manifest server.
        import test_dash
        android = player_response()
        android['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
        restricted = {'playabilityStatus': {'status': 'LOGIN_REQUIRED',
                                            'reason': 'Sign in to confirm your age'}}
        path, clients = self._play_from_clients(
            {'ANDROID': android, 'IOS': restricted, 'ANDROID_VR': restricted})
        self.assertFalse(path)
        self.assertEqual('No playable streams',
                         self.gui.Dialog.return_value.notification.call_args.args[1])

    def test_live_playback_asks_the_next_client_for_hls(self):
        # A live video has adaptive formats but no DASH manifest from them.
        live = player_response()
        live['videoDetails'].update(isLiveContent=True, isLive=True)
        android = json.loads(json.dumps(live))
        android['streamingData'] = {'adaptiveFormats': [{
            'itag': 303, 'url': 'https://example.test/303', 'mimeType': 'video/webm',
            'initRange': {'start': '0', 'end': '9'}, 'indexRange': {'start': '10', 'end': '99'}}]}
        live['streamingData'] = {'hlsManifestUrl': 'https://example.test/live.m3u8'}
        path, clients = self._play_from_clients({'ANDROID': android, 'IOS': live})
        self.assertEqual('https://example.test/live.m3u8', path)
        self.assertEqual(['ANDROID', 'IOS'], clients)

    def test_an_unplayable_video_shows_the_reason(self):
        unplayable = {'playabilityStatus': {'status': 'UNPLAYABLE', 'reason': 'Video unavailable'}}
        path, clients = self._play_from_clients(
            dict.fromkeys(('ANDROID', 'IOS', 'ANDROID_VR'), unplayable))
        self.assertFalse(path)
        self.assertEqual(['ANDROID', 'IOS', 'ANDROID_VR'], clients)
        self.assertEqual('Video unavailable', self.gui.Dialog.return_value.notification.call_args.args[1])

    def test_dash_playback_asks_only_one_client(self):
        clients = []
        def transport(url, data, headers, timeout):
            clients.append(json.loads(data)['context']['client']['clientName'])
            import test_dash
            playback = player_response()
            playback['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
            return json.dumps(playback).encode()
        self.gui.Window.return_value.getProperty.side_effect = lambda key: (
            '41234' if key == 'SmartTube.ManifestPort' else '')
        with patch.object(innertube, '_default_opener', side_effect=transport):
            self.run_route('play/', 'video_id=abc')
        self.assertEqual(['ANDROID'], clients)

    def test_adaptive_formats_without_mp4_audio_fall_back_to_hls(self):
        import test_dash
        formats = [fmt for fmt in test_dash.FOUR_K if not fmt['mimeType'].startswith('audio/mp4')]
        playback = player_response()
        playback['streamingData'] = {'adaptiveFormats': formats,
                                     'hlsManifestUrl': 'https://example.test/vod.m3u8'}
        self.gui.Window.return_value.getProperty.side_effect = lambda key: (
            '41234' if key == 'SmartTube.ManifestPort' else '')
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()):
            self.run_route('play/', 'video_id=abc')
        self.assertEqual('https://example.test/vod.m3u8',
                         self.gui.ListItem.call_args.kwargs.get('path'))
        self.assertFalse((self.profile / 'cache' / 'dash-abc.mpd').exists())

    def _replay_complete_playback(self, path, query, fixture, live):
        listing = (ROOT / 'tests/fixtures' / (fixture + '.json')).read_bytes()
        playback = player_response()
        playback['videoDetails'].update(isLiveContent=live, isLive=live)
        if live:
            playback['streamingData']['hlsManifestUrl'] = 'https://example.test/live.m3u8'
        requests = []
        def transport(url, data, headers, timeout):
            requests.append(json.loads(data))
            return json.dumps(playback).encode() if '/player?' in url else listing
        with patch.object(innertube, '_default_opener', side_effect=transport):
            self.run_route(path, query)
        self.assertEqual((7, True), self.kodi.setResolvedUrl.call_args.args[:2])
        self.gui.Window.return_value.setProperty.assert_any_call('SmartTube.Item', '')
        resolved = self.kodi.setResolvedUrl.call_args.args[2]
        resolved.setProperty.assert_any_call('Starlight.Source', 'YouTube')
        resolved.setProperty.assert_any_call('IsLive', 'true' if live else 'false')
        resolved.setProperty.assert_any_call('inputstream', 'inputstream.adaptive')
        resolved.setProperty.assert_any_call('inputstream.adaptive.manifest_type', 'hls' if live else 'mpd')
        self.assertTrue(requests[-1]['videoId'].startswith('record'))
        self.kodi.endOfDirectory.assert_not_called()

    def test_expensive_routes_use_cache_while_live_play_never_caches(self):
        rows = [{'type': 'video', 'id': 'v1', 'title': 'One'}]
        with patch.object(innertube, 'explore', return_value=(rows, '')) as explore:
            self.run_route('explore/news/')
            self.run_route('explore/news/', 'page=1')
        self.assertEqual(1, explore.call_count)

        with patch.object(innertube, 'trending_chart', return_value='VLchart') as chart, \
                patch.object(innertube, 'trending', return_value=(rows, '')) as trend:
            self.run_route('trending/')
            self.run_route('trending/')
        self.assertEqual(1, chart.call_count)
        self.assertEqual(1, trend.call_count)

        with patch.object(innertube, 'related', return_value=rows) as rel:
            self.run_route('related/', 'video_id=abc')
            self.run_route('related/', 'video_id=abc')
        self.assertEqual(1, rel.call_count)

        with patch.object(innertube, 'search', return_value=(rows, '')) as search:
            self.run_route('search/', 'q=cats')
            self.run_route('search/', 'q=cats')
        self.assertEqual(1, search.call_count)

        with self.replay('live') as opener, patch.object(self.plugin, '_resolve_play'):
            self.run_route('play/', 'channel_id=' + CHANNEL + '&live=1')
            self.run_route('play/', 'channel_id=' + CHANNEL + '&live=1')
        self.assertEqual(2, opener.call_count)

    def test_an_empty_answer_is_not_cached_for_any_list_route(self):
        rows = [{'type': 'video', 'id': 'v1', 'title': 'One'}]
        routes_and_calls = (
            ('search', ('search/', 'q=cats'), lambda: (rows, '')),
            ('browse', ('browse/', 'browse_id=VLx'), lambda: (rows, '')),
            ('explore', ('explore/news/', ''), lambda: (rows, '')),
            ('related', ('related/', 'video_id=abc'), lambda: rows),
        )
        for name, (path, query), good in routes_and_calls:
            empty = ([], '') if name != 'related' else []
            with patch.object(innertube, name, side_effect=[empty, good()]) as call:
                self.run_route(path, query)
                self.run_route(path, query)
            self.assertEqual(2, call.call_count, name)
        with patch.object(innertube, 'trending_chart', return_value='VLchart'), \
                patch.object(innertube, 'trending', side_effect=[([], ''), (rows, '')]) as trend:
            self.run_route('trending/')
            self.run_route('trending/')
        self.assertEqual(2, trend.call_count)

    def test_the_channel_list_does_no_work_after_the_listing_is_shown(self):
        # 0995d75 kept fetching up to 20 rounds of 12 channels after endOfDirectory,
        # which kept the invoker busy, so the next click started a cold interpreter.
        total = 12 * 2 + 5
        follows = [{'id': 'UC' + str(n).zfill(22), 'title': '', 'thumbnail': ''}
                   for n in range(total)]
        self.plugin.STORE.import_follows(follows)
        self.xbmc.Monitor.return_value.abortRequested.return_value = False
        calls = []
        shown_at = []
        self.kodi.endOfDirectory.side_effect = lambda *a, **kw: shown_at.append(len(calls))

        def fetch_meta(cid, hl='en', gl='US', deadline=None):
            calls.append(cid)
            return {'id': cid, 'title': cid, 'thumbnail': 'https://example.test/' + cid}

        with patch.object(innertube, 'channel_metadata', side_effect=fetch_meta):
            self.run_route('channels/')
        self.assertEqual([len(calls)], shown_at, 'no fetch after the list is shown')
        self.assertEqual(12, len(calls))
        # The service fills the rest; the next visit shows what the first batch found.
        stored = self.plugin.STORE.load('follows')
        self.assertEqual(12, sum(1 for entry in stored if entry['thumbnail']))

    def test_no_thread_outlives_main(self):
        # Kodi reuses the interpreter only after every Python thread of a call ends.
        import threading
        self.addon.getSettingBool.side_effect = lambda key: key in ('dearrow', 'dislikes')

        def unanswered(url, timeout=10):
            threading.Event().wait(timeout)
            raise TimeoutError('timed out')

        rows = [{'type': 'video', 'id': 'v%02d' % n, 'title': str(n)} for n in range(3)]
        before = set(threading.enumerate())
        with patch.object(self.plugin.extras, '_default_get', side_effect=unanswered), \
                patch.object(innertube, 'explore', return_value=(rows, '')), \
                patch.object(innertube, '_default_opener',
                             return_value=json.dumps(player_response()).encode()):
            self.run_route('explore/news/')
            self.assertEqual(set(), set(threading.enumerate()) - before, 'DeArrow')
            self.run_route('play/', 'video_id=abc')
            self.assertEqual(set(), set(threading.enumerate()) - before, 'dislikes')
        self.assertEqual((7, True), self.kodi.setResolvedUrl.call_args.args[:2])
        # The unanswered DeArrow lookups go to the service instead of a late thread.
        self.assertEqual(['v00', 'v01', 'v02'],
                         sorted(self.plugin.CACHE.take(self.plugin.refresh.DEARROW_JOBS, 10)))

    def test_a_subscription_fanout_ends_at_the_page_deadline(self):
        import threading
        channels = [{'id': 'UC' + str(n).zfill(22), 'title': str(n)} for n in range(30)]
        self.plugin.STORE.import_follows(channels)
        timeouts = []

        def unanswered(url, timeout=10):
            timeouts.append(timeout)
            threading.Event().wait(timeout)
            raise TimeoutError('timed out')

        before = set(threading.enumerate())
        start = time.monotonic()
        with patch.object(innertube, '_default_get', side_effect=unanswered), \
                patch.object(self.plugin.refresh, 'FEED_DEADLINE', 0.3):
            self.run_route('subscriptions/')
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertLessEqual(max(timeouts), 0.3)
        self.assertEqual(set(), set(threading.enumerate()) - before)
        self.kodi.endOfDirectory.assert_called_once_with(7, succeeded=False)

    def _two_channel_feeds(self):
        """Follow CHANNEL and OTHER; return a feed server: CHANNEL has two uploads, OTHER none."""
        self.plugin.STORE.import_follows([{'id': CHANNEL, 'title': 'A'}, {'id': OTHER, 'title': 'B'}])
        uploads = feed(CHANNEL, [
            ('old00000001', 'Old', 'watch?v=old00000001', '2026-10-01T00:00:00+00:00'),
            ('new00000001', 'New', 'watch?v=new00000001', '2026-10-29T00:00:00+00:00')])
        return lambda url, timeout=10: uploads if CHANNEL in url else feed(OTHER, [])

    def test_subscriptions_show_the_last_list_at_once_after_the_feeds_age(self):
        with patch.object(innertube, '_default_get', side_effect=self._two_channel_feeds()):
            self.run_route('subscriptions/')
        self.kodi.reset_mock()
        later = time.time() + 3600
        with patch.object(time, 'time', return_value=later), \
                patch.object(innertube, '_default_get', side_effect=AssertionError('network')):
            self.run_route('subscriptions/')
        self.assertEqual(['new00000001', 'old00000001'],
                         [url.rpartition('video_id=')[2].partition('&')[0]
                          for _, url, _, _ in self.listed()])
        self.kodi.endOfDirectory.assert_called_once_with(7)

    def test_a_missing_channel_feed_is_not_fetched_on_every_visit(self):
        server = self._two_channel_feeds()

        def get(url, timeout=10):
            if OTHER in url:
                raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
            return server(url)

        with patch.object(innertube, '_default_get', side_effect=get) as fetched:
            self.run_route('subscriptions/')
            self.run_route('subscriptions/')
        self.assertEqual(2, fetched.call_count)
        self.assertEqual(4, len(self.listed()))

    def test_a_failed_feed_shows_its_last_uploads(self):
        with patch.object(innertube, '_default_get', side_effect=self._two_channel_feeds()):
            self.run_route('subscriptions/')
        # An hour later a new channel is followed and YouTube fails for every feed.
        third = 'UC' + 'c' * 22
        self.plugin.STORE.import_follows([{'id': third, 'title': 'C'}])
        self.kodi.reset_mock()
        with patch.object(time, 'time', return_value=time.time() + 3600), \
                patch.object(innertube, '_default_get',
                             side_effect=urllib.error.HTTPError('u', 503, 'Down', {}, None)):
            self.run_route('subscriptions/')
        self.assertIn('plugin://plugin.video.smarttube/play/?video_id=new00000001&history=1',
                      [url for _, url, _, _ in self.listed()])
        self.kodi.endOfDirectory.assert_called_once_with(7)

    def test_live_now_lists_recent_rows_without_probing(self):
        with self.replay('live'):
            self.run_route('live_now')
        self.kodi.reset_mock()
        with patch.object(time, 'time', return_value=time.time() + 10 * 60), \
                patch.object(innertube, '_default_opener', side_effect=AssertionError('network')):
            self.run_route('live_now')
        self.assertEqual(['plugin://plugin.video.smarttube/play/?channel_id=' + CHANNEL + '&live=1'],
                         [url for _, url, _, _ in self.listed()])
        self.kodi.endOfDirectory.assert_called_once_with(7)

    def _live_transport(self, live_ids, requests):
        listing = (ROOT / 'tests/fixtures/live.json').read_bytes()

        def transport(url, data, headers, timeout):
            body = json.loads(data)
            requests.append(('player', body['videoId']) if '/player?' in url else ('browse', ''))
            if '/player?' not in url:
                return listing
            playback = player_response()
            live = body['videoId'] in live_ids
            playback['videoDetails'].update(isLiveContent=True, isLive=live)
            playback['streamingData']['hlsManifestUrl'] = 'https://example.test/%s.m3u8' % body['videoId']
            return json.dumps(playback).encode()
        return transport

    def test_a_listed_live_stream_plays_without_a_channel_lookup(self):
        with self.replay('live'):
            self.run_route('live_now')
        requests = []
        with patch.object(innertube, '_default_opener',
                          side_effect=self._live_transport({'livevideo01'}, requests)):
            self.run_route('play/', 'channel_id=' + CHANNEL + '&live=1')
        self.assertEqual([('player', 'livevideo01')], requests)
        self.assertEqual((7, True), self.kodi.setResolvedUrl.call_args.args[:2])

    def test_an_ended_listed_stream_falls_back_to_the_channel_lookup(self):
        self.plugin.CACHE.set('live:' + CHANNEL, {'type': 'video', 'id': 'ended000001',
                                                  'channel_id': CHANNEL, 'is_live': True}, 3600)
        requests = []
        with patch.object(innertube, '_default_opener',
                          side_effect=self._live_transport({'livevideo01'}, requests)):
            self.run_route('play/', 'channel_id=' + CHANNEL + '&live=1')
        self.assertEqual(('player', 'ended000001'), requests[0])
        self.assertIn(('browse', ''), requests)
        self.assertEqual(('player', 'livevideo01'), requests[-1])
        self.assertEqual('https://example.test/livevideo01.m3u8',
                         self.gui.ListItem.call_args.kwargs.get('path'))

    def test_the_resolver_stores_sponsorblock_segments_for_the_service(self):
        import extras
        self.addon.getSettingBool.side_effect = lambda key: key.startswith('sponsorblock')
        segments = [{'category': 'sponsor', 'start': 1.0, 'end': 9.0, 'uuid': 'x'}]
        with patch.object(innertube, '_default_opener',
                          return_value=json.dumps(player_response()).encode()), \
                patch.object(extras, 'fetch_segments', return_value=segments) as fetch:
            self.run_route('play/', 'video_id=abc')
        categories = extras.categories_for(dict.fromkeys(extras.CATEGORY_SETTINGS, True))
        self.assertEqual(categories, fetch.call_args.args[1])
        key = extras.sb_cache_key('abc', categories)
        self.assertEqual({key: segments}, self.plugin.CACHE.get_many([key]))

    def test_directory_items_use_offscreen_and_ryd_caches_votes(self):
        self.run_route('')
        self.assertTrue(all(call.kwargs.get('offscreen') is True
                            for call in self.gui.ListItem.call_args_list))
        self.addon.getSettingBool.side_effect = lambda key: key == 'dislikes'
        playback = player_response()
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()), \
                patch.object(self.plugin.extras, 'fetch_votes',
                             return_value={'likes': 10, 'dislikes': 2, 'rating': 4.5}) as votes:
            self.run_route('play/', 'video_id=abc')
            self.run_route('play/', 'video_id=abc')
        self.assertEqual(1, votes.call_count)

    def test_captions_ask_for_vtt_once(self):
        playback = player_response()
        playback['captions']['playerCaptionsTracklistRenderer']['captionTracks'][0]['baseUrl'] += '&fmt=srv3'
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()):
            self.run_route('play/', 'video_id=abc')
        self.kodi.setResolvedUrl.call_args.args[2].setSubtitles.assert_called_once_with(
            ['https://example.test/captions?lang=en&fmt=vtt'])

    def test_listings_ask_the_service_to_connect_to_youtube(self):
        import dash
        warmed = []
        server = dash.ManifestServer(str(self.profile), server_token='secret', on_warm=lambda: warmed.append(1))
        self.addCleanup(server.close)
        properties = {'SmartTube.ManifestPort': str(server.port), 'SmartTube.ServerToken': 'secret'}
        self.gui.Window.return_value.getProperty.side_effect = lambda key: properties.get(key, '')
        self.run_route('')
        deadline = time.monotonic() + 2
        while not warmed and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([1], warmed)
        server.close()
        self.run_route('')  # A dead service never breaks a listing.
        self.assertEqual(2, self.kodi.endOfDirectory.call_count)

    def test_manifest_dir_property_overrides_cache_dir(self):
        import test_dash
        custom_dir = self.profile / 'ramfs'
        custom_dir.mkdir()
        playback = player_response()
        playback['streamingData'] = {'adaptiveFormats': test_dash.FOUR_K}
        self.gui.Window.return_value.getProperty.side_effect = lambda key: {
            'SmartTube.ManifestPort': '41234',
            'SmartTube.ManifestDir': str(custom_dir),
        }.get(key, '')
        with patch.object(innertube, '_default_opener', return_value=json.dumps(playback).encode()):
            self.run_route('play/', 'video_id=abc')
        self.assertTrue((custom_dir / 'dash-abc.mpd').exists())
        self.assertFalse((self.profile / 'cache' / 'dash-abc.mpd').exists())

    def test_reuselanguageinvoker_reads_fresh_addon_settings_per_call(self):
        seen_gl = []

        def fake_search(query, continuation='', hl='en', gl='US'):
            seen_gl.append(gl)
            return [], ''

        with patch.object(innertube, 'search', side_effect=fake_search):
            self.settings['region'] = 'US'
            self.run_route('search/', 'q=a')
            self.settings['region'] = 'DE'
            self.run_route('search/', 'q=a')
        self.assertEqual(['US', 'DE'], seen_gl)



class EntryScriptTests(unittest.TestCase):
    """Kodi compiles the entry script on every click; the reused interpreter keeps imports."""

    def entry(self):
        from xml.etree import ElementTree
        root = ElementTree.parse(ROOT / 'addon.xml').getroot()
        library = root.find("extension[@point='xbmc.python.pluginsource']").get('library')
        return ROOT / library

    def test_the_entry_script_is_a_thin_shim(self):
        # 0995d75 ran the 868-line plugin.py itself, recompiled on every click.
        source = self.entry().read_text(encoding='utf-8')
        code = [line for line in source.splitlines()
                if line.strip() and not line.lstrip().startswith('#')]
        self.assertLessEqual(len(code), 12, source)

    def test_each_click_reads_fresh_arguments_and_settings_and_imports_once(self):
        import runpy
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = {'region': 'US'}
        addon = MagicMock()
        addon.getAddonInfo.side_effect = lambda key: {
            'id': 'plugin.video.smarttube', 'path': str(ROOT) + '/', 'name': 'SmartTube',
            'icon': '', 'profile': tmp.name}.get(key, '')
        addon.getSetting.side_effect = lambda key: settings.get(key, '')
        addon.getSettingBool.return_value = False
        addon.getLocalizedString.side_effect = str
        gui = MagicMock()
        kodi = MagicMock()
        modules = {'xbmc': MagicMock(), 'xbmcgui': gui, 'xbmcplugin': kodi,
                   'xbmcvfs': MagicMock(translatePath=lambda path: path),
                   'xbmcaddon': SimpleNamespace(Addon=lambda: addon)}
        seen = []

        def fake_search(query, continuation='', hl='en', gl='US'):
            seen.append((query, gl))
            return [], ''

        with patch.dict(sys.modules, modules), patch.object(sys, 'argv', []), \
                patch.object(innertube, 'search', side_effect=fake_search):
            sys.modules.pop('plugin', None)
            for query, region in (('a', 'US'), ('b', 'DE')):
                settings['region'] = region
                sys.argv[:] = ['plugin://plugin.video.smarttube/search/', '3', '?q=' + query]
                runpy.run_path(str(self.entry()), run_name='__main__')
                if query == 'a':
                    first = sys.modules['plugin']
            self.assertIs(first, sys.modules['plugin'], 'the module is imported once')
            first.CACHE.close()
        self.assertEqual([('a', 'US'), ('b', 'DE')], seen)


if __name__ == '__main__':
    unittest.main()
