"""Failure modes of the local library: store files, caches, imports and feeds."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'resources' / 'lib'))
import library  # noqa: E402

CHANNEL = 'UC' + 'a' * 22
OTHER = 'UC' + 'b' * 22


def video(video_id, **fields):
    return dict({'type': 'video', 'id': video_id, 'title': video_id}, **fields)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'profile'
        self.store = library.Store(str(self.dir))

    def test_missing_directory_and_file_read_as_empty_and_save_creates_them(self):
        self.assertEqual([], self.store.load('history'))
        self.store.add('watch_later', video('v1'))
        self.assertEqual(['v1'], [e['id'] for e in self.store.load('watch_later')])
        self.assertEqual([], [p.name for p in self.dir.iterdir() if p.suffix == '.tmp'])

    def test_corrupt_or_foreign_json_is_kept_aside_and_reads_empty(self):
        self.dir.mkdir()
        for content in ('{not json', '{"a": 1}'):
            (self.dir / 'history.json').write_text(content)
            self.assertEqual([], self.store.load('history'))
            self.assertEqual(content, (self.dir / 'history.json.bad').read_text())
        self.store.add('history', video('v1'))
        self.assertEqual(1, len(self.store.load('history')))

    def test_entries_without_an_id_are_dropped(self):
        self.dir.mkdir()
        (self.dir / 'watch_later.json').write_text(json.dumps([{'id': 'ok'}, {'title': 'x'}, 'str', None]))
        self.assertEqual([{'id': 'ok'}], self.store.load('watch_later'))

    def test_unknown_list_name_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.load('../settings')

    def test_add_moves_duplicates_to_front_and_caps(self):
        for n in range(library.LIMITS['searches'] + 5):
            self.store.add('searches', {'id': 'query %d' % n})
        self.store.add('searches', {'id': 'QUERY 10'})
        entries = self.store.load('searches')
        self.assertEqual(library.LIMITS['searches'], len(entries))
        self.assertEqual('QUERY 10', entries[0]['id'])
        self.assertEqual(1, sum(e['id'].casefold() == 'query 10' for e in entries))
        self.store.add('watch_later', video('Ab'))
        self.store.add('watch_later', video('aB'))
        self.assertEqual(2, len(self.store.load('watch_later')), 'video IDs are case-sensitive')

    def test_remove_absent_and_clear(self):
        self.store.add('watch_later', video('v1'))
        self.store.remove('watch_later', 'missing')
        self.store.remove('watch_later', 'v1')
        self.assertEqual([], self.store.load('watch_later'))
        self.store.add('history', video('v2'))
        self.store.clear('history')
        self.assertEqual([], self.store.load('history'))

    def test_unicode_round_trip(self):
        self.store.add('searches', {'id': 'Ünïcødé 日本'})
        self.assertEqual('Ünïcødé 日本', library.Store(str(self.dir)).load('searches')[0]['id'])

    def test_progress_creates_updates_and_clamps(self):
        self.store.record_progress(video('v1', duration=100), 40.4, 100, now=10)
        self.store.record_progress(video('v2'), -3, 0, now=20)
        self.store.record_progress(video('v1'), 55, 100, now=30)
        entries = self.store.load('history')
        self.assertEqual(['v1', 'v2'], [e['id'] for e in entries])
        self.assertEqual((55, 100, 30), (entries[0]['position'], entries[0]['total'], entries[0]['watched_at']))
        self.assertEqual(0, entries[1]['position'])

    def test_progress_without_a_position_keeps_the_resume_point(self):
        self.store.record_progress(video('v1'), 1200, 3000, now=1)
        self.store.record_progress(video('v1', duration=3000), now=2)
        self.store.record_progress(video('v2', duration=50), now=3)
        entries = {e['id']: e for e in self.store.load('history')}
        self.assertEqual((1200, 3000, 2), (entries['v1']['position'], entries['v1']['total'],
                                            entries['v1']['watched_at']))
        self.assertEqual((0, 50), (entries['v2']['position'], entries['v2']['total']))

    def test_progress_updates_only_existing_entries_when_asked(self):
        self.store.record_progress(video('v1'), 10, 100, create=False)
        self.assertEqual([], self.store.load('history'))
        self.store.record_progress(video('v1'), 10, 100)
        self.store.remove('history', 'v1')
        self.store.record_progress(video('v1'), 20, 100, create=False)
        self.assertEqual([], self.store.load('history'), 'a removed video stays removed')

    def test_concurrent_writers_keep_every_entry(self):
        script = ('import sys; sys.path.insert(0, %r); import library; s = library.Store(%r)\n'
                  'for n in range(25): s.add("history", {"id": sys.argv[1] + str(n)})\n'
                  % (str(Path(library.__file__).parent), str(self.dir)))
        workers = [subprocess.Popen([sys.executable, '-c', script, name], stderr=subprocess.PIPE)
                   for name in 'abcd']
        errors = [worker.communicate()[1] for worker in workers]
        self.assertEqual([b''] * 4, errors)
        self.assertEqual(100, len(self.store.load('history')))
        self.assertFalse((self.dir / 'history.json.bad').exists())
        self.assertEqual(['history.json'], sorted(p.name for p in self.dir.iterdir() if p.suffix != '.lock'))

    def test_legacy_follows_migrate_once_and_skip_invalid_ids(self):
        self.store.migrate_follows(lambda: CHANNEL + ', bad-id ,' + OTHER)
        self.assertEqual([CHANNEL, OTHER], [e['id'] for e in self.store.load('follows')])
        self.store.remove('follows', CHANNEL)
        self.store.migrate_follows(self.fail)
        self.assertEqual([OTHER], [e['id'] for e in self.store.load('follows')])

    def test_legacy_setting_reads_old_profile_values(self):
        self.assertEqual('', library.legacy_setting(str(self.dir), 'followed_channels'))
        self.dir.mkdir()
        (self.dir / 'settings.xml').write_text('<settings version="2"><setting id="followed_channels">'
                                               + CHANNEL + '</setting><setting id="x" /></settings>')
        self.assertEqual(CHANNEL, library.legacy_setting(str(self.dir), 'followed_channels'))
        self.assertEqual('', library.legacy_setting(str(self.dir), 'x'))
        (self.dir / 'settings.xml').write_text('<settings')
        self.assertEqual('', library.legacy_setting(str(self.dir), 'followed_channels'))

    def test_import_keeps_existing_titles_and_adds_new_channels(self):
        self.store.add('follows', {'id': CHANNEL, 'title': 'Kept', 'thumbnail': 'art'})
        added = self.store.import_follows([{'id': CHANNEL, 'title': 'New'}, {'id': OTHER, 'title': 'Other'}])
        self.assertEqual(1, added)
        follows = {e['id']: e for e in self.store.load('follows')}
        self.assertEqual(('Kept', 'art'), (follows[CHANNEL]['title'], follows[CHANNEL]['thumbnail']))
        self.assertEqual('Other', follows[OTHER]['title'])

    def test_follow_cap_matches_the_channel_limit_and_import_counts_only_kept(self):
        self.assertEqual(library.innertube.MAX_CHANNELS, library.LIMITS['follows'])
        channels = [{'id': 'UC' + str(n).zfill(22), 'title': str(n)}
                    for n in range(library.LIMITS['follows'] + 3)]
        self.assertEqual(library.LIMITS['follows'], self.store.import_follows(channels))
        self.assertEqual(0, self.store.import_follows(channels[-2:]))


    def test_periodic_progress_saves_do_not_rewrite_the_history_file(self):
        # 0995d75 parsed and rewrote the whole history JSON (up to 500 videos) every 30 s.
        library._write_json(str(self.dir / 'history.json'), [
            dict(video('old%04d' % n), position=10, total=600, watched_at=n)
            for n in range(library.LIMITS['history'])])
        item = video('playing0001')
        self.store.record_progress(item, now=1000)
        with patch.object(library, '_write_json', wraps=library._write_json) as writes:
            for second in range(30, 30 * 21, 30):
                self.store.record_progress(item, second, 3600, now=1000 + second, create=False)
        self.assertLessEqual(writes.call_count, 1)
        history = self.store.load('history')
        self.assertEqual(('playing0001', 600, 3600, 1600),
                         tuple(history[0][key] for key in ('id', 'position', 'total', 'watched_at')))
        self.assertEqual(library.LIMITS['history'], len(history))
        fresh = library.Store(str(self.dir)).load('history')  # another process
        self.assertEqual(history, fresh)

    def test_logged_progress_never_restores_a_removed_video(self):
        self.store.record_progress(video('a'), 10, 600, now=1)
        self.store.record_progress(video('b'), 10, 600, now=2)
        self.store.record_progress(video('a'), 20, 600, now=3, create=False)
        self.store.remove('history', 'a')
        self.store.record_progress(video('a'), 30, 600, now=4, create=False)
        self.assertEqual(['b'], [entry['id'] for entry in self.store.load('history')])
        self.store.record_progress(video('b'), 40, 600, now=5, create=False)
        self.store.clear('history')
        self.store.record_progress(video('b'), 50, 600, now=6, create=False)
        self.assertEqual([], library.Store(str(self.dir)).load('history'))

    def test_a_progress_log_left_by_a_crash_is_replayed_in_order(self):
        self.store.record_progress(video('a'), 10, 600, now=1)
        self.store.record_progress(video('b'), 10, 600, now=2)
        self.store.record_progress(video('a'), 70, 600, now=3, create=False)
        log = self.dir / 'history.log'
        with open(log, 'a', encoding='utf-8') as handle:
            handle.write('\n{"id": "b", "posit')  # a record cut by a power loss
        history = library.Store(str(self.dir)).load('history')
        self.assertEqual([('a', 70), ('b', 10)], [(e['id'], e['position']) for e in history])
        self.store.add('watch_later', video('w'))
        self.store.record_progress(video('b'), 80, 600, now=4, create=False)
        self.assertEqual([('b', 80), ('a', 70)],
                         [(e['id'], e['position']) for e in library.Store(str(self.dir)).load('history')])

    def test_unchanged_lists_are_parsed_once(self):
        # 0995d75 parsed follows, Watch later, playlists and history on every listing.
        self.store.add('follows', {'id': CHANNEL, 'title': 'A'})
        with patch.object(library.json, 'load', wraps=library.json.load) as parsed:
            first = self.store.load('follows')
            first[0]['title'] = 'changed by a caller'
            second = self.store.load('follows')
        self.assertEqual(1, parsed.call_count)
        self.assertEqual('A', second[0]['title'], 'callers get their own copies')
        library.Store(str(self.dir)).add('follows', {'id': OTHER, 'title': 'B'})  # another process
        self.assertEqual([OTHER, CHANNEL], [entry['id'] for entry in self.store.load('follows')])


class HistoryViewTests(unittest.TestCase):
    def test_continue_needs_real_progress_short_of_the_end(self):
        history = [
            video('done', position=95, total=100), video('started', position=10, total=100),
            video('middle', position=50, total=100), video('live', position=50, total=100, is_live=True),
            video('unknown', position=50, total=0)]
        self.assertEqual(['middle'], [e['id'] for e in library.continue_items(history)])
        self.assertEqual({'middle': (50, 100), 'started': (10, 100)},
                         library.resume_points(history))

    def test_recommended_interleaves_related_and_skips_watched(self):
        history = [video('h1'), video('h2', is_live=True), video('h3'), video('h4'), video('h5')]
        related = {'h1': [video('a'), video('h3'), video('b')], 'h3': [video('a'), video('c')],
                   'h4': [video('d')]}
        calls = []
        def fetch(video_id):
            calls.append(video_id)
            if video_id == 'h4':
                raise library.innertube.InnertubeError('offline')
            return related[video_id]
        items = library.recommended(history, fetch)
        self.assertEqual(['a', 'b', 'c'], sorted(i['id'] for i in items))
        self.assertEqual('a', items[0]['id'])
        self.assertEqual(['h1', 'h3', 'h4'], sorted(calls), 'three newest non-live entries')
        self.assertEqual([], library.recommended([], fetch))


class TakeoutTests(unittest.TestCase):
    def test_takeout_csv_with_bom_quotes_blanks_and_bad_rows(self):
        text = ('﻿Channel Id,Channel Url,Channel Title\n'
                + CHANNEL + ',http://www.youtube.com/channel/' + CHANNEL + ',"Comma, Inc"\n\n'
                + 'not-an-id,http://x,Bad\n'
                + OTHER + ',http://www.youtube.com/channel/' + OTHER + ',Other\n'
                + CHANNEL + ',dup,Dup\n')
        self.assertEqual([{'id': CHANNEL, 'title': 'Comma, Inc'}, {'id': OTHER, 'title': 'Other'}],
                         library.parse_takeout_csv(text))

    def test_files_without_the_takeout_header_are_rejected(self):
        for text in ('', 'name,url\nx,y\n'):
            with self.assertRaises(ValueError):
                library.parse_takeout_csv(text)
        self.assertEqual([], library.parse_takeout_csv('Channel Id,Channel Url,Channel Title\n'))


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = library.Cache(self.tmp.name + '/cache')
        self.addCleanup(self.cache.close)
        self.calls = []

    def fetch(self, value):
        def run():
            self.calls.append(value)
            return value
        return run

    def test_fresh_value_is_reused_and_stale_value_refetched(self):
        self.assertEqual(1, self.cache.get('k', 60, self.fetch(1), now=0))
        self.assertEqual(1, self.cache.get('k', 60, self.fetch(2), now=59))
        self.assertEqual(2, self.cache.get('k', 60, self.fetch(2), now=61))
        self.assertEqual([1, 2], self.calls)

    def test_none_is_cached_and_failures_are_not(self):
        self.assertIsNone(self.cache.get('k', 60, self.fetch(None), now=0))
        self.assertIsNone(self.cache.get('k', 60, self.fetch('x'), now=1))
        def broken():
            raise OSError('offline')
        with self.assertRaises(OSError):
            self.cache.get('other', 60, broken, now=0)
        self.assertEqual('y', self.cache.get('other', 60, self.fetch('y'), now=1))

    def test_a_rejected_value_is_returned_but_not_stored(self):
        self.assertEqual([], self.cache.get('k', 60, self.fetch([]), now=0, store=bool))
        self.assertEqual([1], self.cache.get('k', 60, self.fetch([1]), now=1, store=bool))
        self.assertEqual([1], self.cache.get('k', 60, self.fetch([2]), now=2, store=bool))
        self.assertEqual([[], [1]], self.calls)

    def test_prune_removes_only_old_entries(self):
        self.cache.get('old', 50000, self.fetch(1), now=1000)
        self.cache.get('new', 50000, self.fetch(2), now=9000)
        self.cache.get('expired', 100, self.fetch(3), now=9000)
        legacy = Path(self.tmp.name, 'cache', 'legacy.json')
        legacy.write_text('{"time": 1000, "value": 1}')
        os.utime(legacy, (1000, 1000))
        self.cache.prune(5000, now=10000)
        self.assertEqual({'new': 2}, self.cache.get_many(['old', 'new', 'expired'], now=10000))
        self.assertFalse(legacy.exists())
        library.Cache(self.tmp.name + '/absent').prune(1)

    def test_unwritable_cache_still_returns_the_value(self):
        Path(self.tmp.name, 'cache').write_text('a file where the directory should be')
        self.assertEqual(5, self.cache.get('k', 60, self.fetch(5), now=0))

    def test_corrupt_file_and_hostile_keys(self):
        self.cache.get('../../escape', 60, self.fetch(1), now=0)
        db_path = Path(self.tmp.name, 'cache', 'cache.db')
        self.assertTrue(db_path.exists())
        self.assertFalse((Path(self.tmp.name) / 'escape').exists())
        self.cache.close()
        db_path.write_text('garbage')
        self.assertEqual(3, self.cache.get('../../escape', 60, self.fetch(3), now=1))
        self.assertEqual(3, self.cache.get('../../escape', 60, self.fetch(4), now=2))

    def test_batch_get_many_set_many_and_wal_mode(self):
        self.cache.set_many({'a': [1, 2], 'b': None}, 60, now=10)
        self.assertEqual({'a': [1, 2], 'b': None}, self.cache.get_many(['a', 'b', 'c'], now=50))
        self.assertEqual({}, self.cache.get_many(['a', 'b'], now=71))
        import sqlite3
        conn = sqlite3.connect(self.cache.db_path)
        try:
            mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        finally:
            conn.close()
        self.assertEqual('wal', mode.lower())

    def test_only_damaged_file_errors_count_as_corruption(self):
        import sqlite3
        for exc, corrupt in (
                (sqlite3.DatabaseError('database disk image is malformed'), True),
                (sqlite3.DatabaseError('file is not a database'), True),
                (sqlite3.OperationalError('database corrupt at page 7'), True),
                (sqlite3.IntegrityError('UNIQUE constraint failed: cache.key'), False),
                (sqlite3.IntegrityError('malformed constraint'), False),
                (sqlite3.ProgrammingError('Cannot operate on a closed database.'), False),
                (sqlite3.InterfaceError('Error binding parameter 0'), False),
                (sqlite3.OperationalError('database is locked'), False),
                (sqlite3.OperationalError('disk I/O error'), False),
                (sqlite3.DatabaseError('unknown'), False)):
            with self.subTest(exc=repr(exc)):
                self.assertIs(corrupt, library._is_corrupt_db(exc))

    def test_a_constraint_error_keeps_the_cache_file(self):
        import sqlite3
        self.cache.set('k', 1, 60, now=0)
        before = os.stat(self.cache.db_path).st_ino
        conn = self.cache._connect()
        with patch.object(self.cache, '_connect', return_value=_Raising(
                conn, sqlite3.IntegrityError('UNIQUE constraint failed'))):
            self.cache.set('other', 2, 60, now=0)
            self.assertEqual({}, self.cache.get_many(['k'], now=1))
        self.assertEqual(before, os.stat(self.cache.db_path).st_ino)
        self.assertEqual({'k': 1}, self.cache.get_many(['k'], now=1))

    def test_a_replaced_cache_file_gets_a_new_connection(self):
        self.cache.set('k', 1, 60, now=0)
        other = library.Cache(self.cache.directory)  # another process
        self.addCleanup(other.close)
        other.set('k', 1, 60, now=0)
        other._reset_corrupt()
        other.set('fresh', 2, 60, now=0)

        self.cache.set('after', 3, 60, now=0)

        self.assertEqual({'fresh': 2, 'after': 3},
                         other.get_many(['k', 'fresh', 'after'], now=1))
        self.assertTrue(os.path.exists(self.cache.db_path + '-wal'),
                        'the stale connection must not delete the new WAL')
        self.assertEqual(1, len(self.cache._orphaned))
        for conn in self.cache._orphaned:
            conn.close()

    def test_store_update_skips_rewrite_when_unchanged(self):
        store = library.Store(str(Path(self.tmp.name) / 'profile'))
        store.add('follows', {'id': CHANNEL, 'title': 'Name', 'thumbnail': 'art'})
        path = Path(self.tmp.name, 'profile', 'follows.json')
        before = path.stat().st_ino
        store.update('follows', {CHANNEL: {'id': CHANNEL, 'title': 'Name', 'thumbnail': 'art'}})
        self.assertEqual(before, path.stat().st_ino)


class _Raising(object):
    """A connection whose statements fail with one SQLite error."""

    def __init__(self, conn, exc):
        self._conn, self._exc = conn, exc

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, *args):
        raise self._exc

    executemany = execute


if __name__ == '__main__':
    unittest.main()
