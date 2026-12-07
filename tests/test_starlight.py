"""Offline response replays; fixture identities and art are synthetic."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources/lib'))
import innertube
import routes

FIXTURES = Path(__file__).parent / 'fixtures'
CHANNEL = 'UC' + 'a' * 22
OTHER = 'UC' + 'b' * 22


def response(name):
    return json.loads((FIXTURES / (name + '.json')).read_text())


class TrailerTests(unittest.TestCase):
    def setUp(self):
        self.items, _ = innertube.parse_listing_response(response('trailers'))

    def test_official_channel_wins_independent_of_result_order(self):
        for items in (self.items, list(reversed(self.items))):
            ranked = innertube.rank_trailers(items, 'Orbit', '2026')
            self.assertEqual(['official001', 'reupload001'],
                             [item['id'] for item in ranked])

    def test_missing_year_is_allowed_but_exact_year_wins(self):
        unknown = dict(self.items[0], id='unknownyear', title='Orbit Official Trailer')
        ranked = innertube.rank_trailers([unknown, self.items[0]], 'Orbit', '2026')
        self.assertEqual('official001', ranked[0]['id'])

    def test_no_matches_empty_title_and_nonvideo(self):
        self.assertEqual([], innertube.rank_trailers(self.items, '', '2026'))
        self.assertEqual([], innertube.rank_trailers(self.items, 'Absent', '2026'))
        self.assertEqual([], innertube.rank_trailers(
            [dict(self.items[0], type='channel')], 'Orbit', '2026'))

    def test_live_upcoming_fan_edits_and_title_substrings_are_rejected(self):
        for change in ({'is_live': True}, {'is_upcoming': True},
                       {'title': 'Orbital 2026 Official Trailer'},
                       {'title': 'Orbit 2026 Official Trailer fan edit'},
                       {'title': 'Orbit 2026 Official Trailer reactions'},
                       {'title': 'Orbit 2026 Official Trailer concept'}):
            self.assertEqual([], innertube.rank_trailers(
                [dict(self.items[0], **change)], 'Orbit', '2026'))

    def test_year_in_media_title_is_not_a_release_year(self):
        item = dict(self.items[0], title='Orbit 2049 Official Trailer (2026)')
        self.assertEqual([item], innertube.rank_trailers([item], 'Orbit 2049', '2026'))

    def test_tie_break_uses_video_id_and_removes_duplicates(self):
        a = dict(self.items[0], id='a')
        z = dict(self.items[0], id='z')
        self.assertEqual(['a', 'z'], [v['id'] for v in innertube.rank_trailers(
            [z, a, a], 'Orbit', '2026')])

    def test_search_uses_existing_transport_and_preserves_locale(self):
        calls = []
        def transport(url, data, headers, timeout):
            calls.append(json.loads(data))
            return json.dumps(response('trailers')).encode()
        items = innertube.find_trailers('Orbit', '2026', 'movie',
                                       hl='fr', gl='CA', opener=transport)
        self.assertEqual('official001', items[0]['id'])
        self.assertEqual('Orbit 2026 movie official trailer', calls[0]['query'])
        self.assertEqual('fr', calls[0]['context']['client']['hl'])


class StarlightRouteTests(unittest.TestCase):
    def test_trailer_parameters_and_lookup_mode(self):
        route = routes.parse_route('/trailer',
            'title=Orbit+%26+Moon&year=2026&imdb=tt123&tmdb=456&media_type=movie&mode=lookup')
        self.assertEqual('trailer', route.action)
        self.assertEqual('Orbit & Moon', route.title)
        self.assertEqual(('2026', 'tt123', '456', 'movie', 'lookup'),
                         (route.year, route.imdb, route.tmdb, route.media_type, route.mode))
        self.assertEqual('play', routes.parse_route('/trailer', 'title=Orbit&year=2026').mode)

    def test_bad_trailer_parameters_fail_before_network(self):
        for query in ('year=2026', 'title=Orbit', 'title=Orbit&year=oops',
                      'title=Orbit&year=2026&mode=bad',
                      'title=Orbit&year=2026&media_type=game'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                routes.parse_route('/trailer', query)

    def test_live_route(self):
        route = routes.parse_route('/live_now', 'channel_ids=' + CHANNEL)
        self.assertEqual('live_now', route.action)
        self.assertEqual(CHANNEL, route.channel_ids)

    def test_route_url_uses_addon_root(self):
        self.assertEqual('plugin://plugin.video.smarttube/play/?video_id=abc',
            routes.build_url('plugin://plugin.video.smarttube/trailer/', 'play', video_id='abc'))


class LiveTests(unittest.TestCase):
    def test_current_live_badges_and_overlay_exclude_upcoming(self):
        items, _ = innertube.parse_listing_response(response('live'))
        self.assertEqual(['livevideo01', 'overlay0001'],
                         [v['id'] for v in items if v['is_live']])
        self.assertEqual(CHANNEL, items[0]['channel_id'])

    def test_channel_lockup_video_models_preserve_live_flags_and_art(self):
        model = {
            'contentId': 'stream00001', 'contentType': 'LOCKUP_CONTENT_TYPE_VIDEO',
            'metadata': {'lockupMetadataViewModel': {'title': {'content': 'Orbit live'},
                'metadata': {'contentMetadataViewModel': {'metadataRows': [
                    {'metadataParts': [{'text': {'content': '123 watching'}}]}]}}}},
            'contentImage': {'thumbnailViewModel': {
                'image': {'sources': [{'url':'https://example.com/live.jpg', 'width':720}]},
                'overlays': [{'thumbnailBottomOverlayViewModel': {'badges': [
                    {'thumbnailBadgeViewModel': {'text':'LIVE',
                        'badgeStyle':'THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE'}}]}}]}}}
        rows, _ = innertube.parse_listing_response({'contents':[{'lockupViewModel':model}]})
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['id'], rows[0]['title'], rows[0]['is_live'], rows[0]['thumbnail']),
                         ('stream00001', 'Orbit live', True, 'https://example.com/live.jpg'))
        model['contentImage']['thumbnailViewModel']['overlays'] = []
        rows, _ = innertube.parse_listing_response({'lockupViewModel':model})
        self.assertFalse(rows[0]['is_live'])
        model['contentType'] = 'LOCKUP_CONTENT_TYPE_PLAYLIST'
        self.assertEqual(innertube.parse_listing_response({'lockupViewModel':model})[0], [])
        self.assertEqual(innertube.parse_listing_response({'lockupViewModel':{}})[0], [])

    def lockup(self, video_id, badges=(), parts=(), extra=None):
        model = {
            'contentId': video_id, 'contentType': 'LOCKUP_CONTENT_TYPE_VIDEO',
            'metadata': {'lockupMetadataViewModel': {'title': {'content': video_id},
                'metadata': {'contentMetadataViewModel': {'metadataRows': [
                    {'metadataParts': [{'text': {'content': text}} for text in parts]}]}}}},
            'contentImage': {'thumbnailViewModel': {'overlays': [
                {'thumbnailBottomOverlayViewModel': {'badges': [
                    {'thumbnailBadgeViewModel': {'text': text, 'badgeStyle': style}}
                    for text, style in badges]}}]}}}
        model.update(extra or {})
        return {'lockupViewModel': model}

    def test_lockup_cards_flag_scheduled_streams_as_upcoming(self):
        default = 'THUMBNAIL_OVERLAY_BADGE_STYLE_DEFAULT'
        cards = [
            self.lockup('badge000001', badges=[('UPCOMING', default)]),
            self.lockup('sched000001', parts=['Scheduled for 12/5/26, 8:00 PM', '12 waiting']),
            self.lockup('premiere001', parts=['Premieres 12/6/26, 9:00 PM']),
            self.lockup('event000001', extra={'upcomingEventData': {'startTime': '1796000000'}}),
            self.lockup('overlay0001', extra={'overlays': [{'thumbnailOverlayTimeStatusRenderer': {
                'style': 'UPCOMING'}}]}),
            self.lockup('archive0001', badges=[('1:02:03', default)], parts=['Streamed 2 days ago']),
        ]
        rows, _ = innertube.parse_listing_response({'contents': cards})
        flags = {row['id']: (row['is_upcoming'], row['is_live'], row['duration']) for row in rows}
        for video_id in ('badge000001', 'sched000001', 'premiere001', 'event000001', 'overlay0001'):
            self.assertEqual((True, False, 0), flags[video_id], video_id)
        self.assertEqual((False, False, 3723), flags['archive0001'])

    def test_channel_live_reads_past_pages_without_confirmed_recordings(self):
        default = 'THUMBNAIL_OVERLAY_BADGE_STYLE_DEFAULT'
        live = self.lockup('livenow0001', badges=[('LIVE', 'THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE')])
        pages = {
            # A scheduled card the parser cannot flag carries no duration: read on.
            '': ([self.lockup('unknown0001')], 'p2'),
            # A page with an upcoming stream and a recording: read on.
            'p2': ([self.lockup('sched000001', parts=['Scheduled for 12/5/26, 8:00 PM']),
                    self.lockup('archive0001', badges=[('10:00', default)])], 'p3'),
            'p3': ([live], ''),
        }
        calls = []

        def browse(channel_id, params='', continuation='', hl='en', gl='US', opener=None, timeout=15):
            calls.append(continuation)
            return innertube.parse_listing_response({'contents': pages[continuation][0]})[0], \
                pages[continuation][1]

        with patch.object(innertube, 'browse', side_effect=browse):
            self.assertEqual('livenow0001', innertube.channel_live(CHANNEL)['id'])
        self.assertEqual(['', 'p2', 'p3'], calls)

        pages[''] = ([self.lockup('archive0001', badges=[('10:00', default)])], 'p2')
        calls.clear()
        with patch.object(innertube, 'browse', side_effect=browse):
            self.assertIsNone(innertube.channel_live(CHANNEL))
        self.assertEqual([''], calls, 'a page of recordings ends the search')

    def test_channel_ids_deduplicate_and_validate(self):
        self.assertEqual([CHANNEL, OTHER], innertube.channel_ids(
            CHANNEL + ', ' + OTHER + '\n' + CHANNEL))
        with self.assertRaises(ValueError):
            innertube.channel_ids('../not-a-channel')
        with self.assertRaises(ValueError):
            innertube.channel_ids(','.join('UC' + str(n).zfill(22)
                                           for n in range(innertube.MAX_CHANNELS + 1)))

    def test_live_listing_continues_deduplicates_and_reports_failure(self):
        items, _ = innertube.parse_listing_response(response('live'))
        pages = {('', CHANNEL): ([items[1], items[2]], 'next'), ('next', CHANNEL): ([items[0], items[3]], '')}
        def browse(channel_id, params='', continuation='', **kwargs):
            if channel_id == OTHER:
                raise innertube.InnertubeError('offline')
            return pages[continuation, channel_id]
        with patch.object(innertube, 'browse', side_effect=browse) as browse_mock:
            live, failures = innertube.live_now([CHANNEL, CHANNEL, OTHER])
        self.assertEqual([CHANNEL], [v['channel_id'] for v in live])
        self.assertEqual([OTHER], failures)
        self.assertEqual(3, browse_mock.call_count)
        self.assertEqual('livevideo01', live[0]['id'])

    def test_empty_and_page_limit(self):
        self.assertEqual(([], []), innertube.live_now([]))
        with patch.object(innertube, 'browse', return_value=([], 'repeat')) as browse:
            self.assertEqual(([], []), innertube.live_now([CHANNEL]))
            self.assertLessEqual(browse.call_count, 3)

    def test_channel_live_stops_early_on_archived_without_upcoming(self):
        items, _ = innertube.parse_listing_response(response('live'))
        archived = items[1]
        with patch.object(innertube, 'browse', return_value=([archived], 'page2')) as browse:
            self.assertIsNone(innertube.channel_live(CHANNEL))
        self.assertEqual(1, browse.call_count)


if __name__ == '__main__':
    unittest.main()
