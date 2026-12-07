# -*- coding: utf-8 -*-
"""
    SmartTube for Kodi - local library.

    Subscriptions, watch history, Watch later, saved playlists and search
    history live in JSON files in the add-on profile, so the app sections
    work signed out. Network responses are cached in the same profile
    because every plugin call runs in a new process.

    SPDX-License-Identifier: GPL-2.0-only
"""

import contextlib
import csv
import io
import json
import os
import random
import sqlite3
import tempfile
import threading
import time
from xml.etree import ElementTree

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt

import innertube

LIMITS = {
    'follows': innertube.MAX_CHANNELS,
    'history': 500,
    'watch_later': 500,
    'playlists': 200,
    'searches': 50,
}
# Search terms match without case; YouTube IDs are case-sensitive.
_MATCH = {'searches': lambda key: key.casefold()}

CONTINUE_MIN_SECONDS = 30
WATCHED_FRACTION = 0.9
# Playback progress appends to history.log; past this size the log merges
# into history.json. Each save reads the log, and each merge rewrites up to
# 150 KB of history.json: about 30 saves (15 minutes of playback) per merge
# keep the sum of both costs near the lowest point.
HISTORY_LOG_LIMIT = 8 * 1024


def write_text(path, text):
    """Replace path atomically; each writer uses its own temporary file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle, temporary = tempfile.mkstemp(
        dir=os.path.dirname(path), prefix=os.path.basename(path), suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as output:
            output.write(text)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def _write_json(path, data):
    write_text(path, json.dumps(data, ensure_ascii=False))


@contextlib.contextmanager
def _locked(directory):
    """Serialize changes between the plugin processes and the service."""
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, 'store.lock'), 'a+') as handle:
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_EX)
        else:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(handle, fcntl.LOCK_UN)
            else:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _identity(stat):
    """A file version: a replaced or appended file gets a new identity."""
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class Store(object):
    """Local lists; every change reads and writes the list under one lock.

    A list file is parsed once per file version, so repeated listings in the
    reused plugin interpreter and the service read unchanged lists from memory.
    Playback progress appends to history.log instead of a rewrite of
    history.json; a logged entry updates and moves up an entry that
    history.json has, and never adds one.
    """

    def __init__(self, directory):
        self.directory = directory
        self._parsed = {}

    def _path(self, name):
        if name not in LIMITS:
            raise ValueError('Unknown list: %s' % name)
        return os.path.join(self.directory, name + '.json')

    def _log_path(self):
        return os.path.join(self.directory, 'history.log')

    def _read(self, path):
        """Return (file version, valid entries); callers must not change the entries."""
        try:
            with open(path, encoding='utf-8') as handle:
                identity = _identity(os.fstat(handle.fileno()))
                cached = self._parsed.get(path)
                if cached is not None and cached[0] == identity:
                    return cached
                entries = json.load(handle)
            if not isinstance(entries, list):
                raise ValueError('not a list')
        except FileNotFoundError:
            self._parsed.pop(path, None)
            return None, []
        except ValueError:
            # Keep an unreadable file for inspection instead of overwriting it.
            self._parsed.pop(path, None)
            os.replace(path, path + '.bad')
            return None, []
        entries = [entry for entry in entries
                   if isinstance(entry, dict) and isinstance(entry.get('id'), str)]
        self._parsed[path] = (identity, entries)
        return identity, entries

    def _read_history(self):
        base_identity, base = self._read(self._path('history'))
        path = self._log_path()
        try:
            with open(path, encoding='utf-8') as handle:
                identity = (base_identity, _identity(os.fstat(handle.fileno())))
                cached = self._parsed.get(path)
                if cached is not None and cached[0] == identity:
                    return cached[1]
                lines = handle.read().splitlines()
        except FileNotFoundError:
            return base
        # The newest entry comes last in this map and first in the history.
        latest = dict((entry['id'], entry) for entry in reversed(base))
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # an empty line or a write cut by a power loss
            if isinstance(entry, dict) and entry.get('id') in latest:
                del latest[entry['id']]
                latest[entry['id']] = entry
        entries = list(reversed(latest.values()))
        self._parsed[path] = (identity, entries)
        return entries

    def load(self, name):
        entries = self._read_history() if name == 'history' else self._read(self._path(name))[1]
        return [dict(entry) for entry in entries]

    def _save(self, name, entries):
        _write_json(self._path(name), entries[:LIMITS[name]])
        if name == 'history':
            # history.json now holds every logged change.
            try:
                os.remove(self._log_path())
            except FileNotFoundError:
                pass

    def add(self, name, entry):
        match = _MATCH.get(name, lambda key: key)
        key = match(entry['id'])
        with _locked(self.directory):
            entries = [old for old in self.load(name) if match(old['id']) != key]
            self._save(name, [entry] + entries)

    def update(self, name, changes):
        """Merge changes[id] into the entries with that id; keep the order."""
        if not changes:
            return
        with _locked(self.directory):
            entries = self.load(name)
            updated = [dict(entry, **changes[entry['id']])
                       if entry['id'] in changes else entry
                       for entry in entries]
            if updated != entries:
                self._save(name, updated)

    def remove(self, name, entry_id):
        with _locked(self.directory):
            entries = self.load(name)
            kept = [entry for entry in entries if entry['id'] != entry_id]
            if len(kept) != len(entries):
                self._save(name, kept)

    def clear(self, name):
        with _locked(self.directory):
            self._save(name, [])

    def record_progress(self, item, position=None, total=None, now=None, create=True):
        """Move the video to the top of the history with its playback position.

        Without a position the stored resume point stays. With create=False a
        video that the user removed from the history stays removed.
        """
        with _locked(self.directory):
            entries = self._read_history()
            previous = next((entry for entry in entries if entry['id'] == item['id']), None)
            if previous is None and not create:
                return
            entry = dict(previous or {}, **item)
            if position is None:
                position = entry.get('position', 0)
            if total is None:
                total = entry.get('total') or entry.get('duration') or 0
            entry.update(position=max(0, int(position)), total=max(0, int(total)),
                         watched_at=int(time.time() if now is None else now))
            path = self._log_path()
            try:
                logged = os.path.getsize(path)
            except FileNotFoundError:
                logged = 0
            if previous is not None and logged < HISTORY_LOG_LIMIT:
                # Each record starts on a new line, after any line a power loss cut.
                with open(path, 'a', encoding='utf-8') as handle:
                    handle.write('\n' + json.dumps(entry, ensure_ascii=False))
                return
            self._save('history', [entry] + [old for old in entries if old['id'] != item['id']])

    def migrate_follows(self, read_legacy):
        """Import the channel IDs of the former settings field once."""
        if os.path.exists(self._path('follows')):
            return
        ids = []
        for channel_id in read_legacy().replace(',', ' ').split():
            try:
                ids += innertube.channel_ids([channel_id])
            except ValueError:
                continue
        with _locked(self.directory):
            if not os.path.exists(self._path('follows')):
                self._save('follows', [{'id': channel_id, 'title': '', 'thumbnail': ''}
                                       for channel_id in innertube.channel_ids(ids)])

    def import_follows(self, channels):
        """Add new channels and keep known ones; return the number added."""
        with _locked(self.directory):
            entries = self.load('follows')
            known = set(entry['id'] for entry in entries)
            added = [dict(channel, thumbnail=channel.get('thumbnail', ''))
                     for channel in channels if channel['id'] not in known]
            added = added[:max(0, LIMITS['follows'] - len(entries))]
            self._save('follows', entries + added)
        return len(added)


def _in_progress(entry, minimum):
    return (not entry.get('is_live') and entry.get('total')
            and minimum <= entry.get('position', 0) < WATCHED_FRACTION * entry['total'])


def legacy_setting(profile, setting_id):
    """Read a setting value that the settings schema no longer defines."""
    try:
        root = ElementTree.parse(os.path.join(profile, 'settings.xml')).getroot()
    except (OSError, ElementTree.ParseError):
        return ''
    node = root.find("setting[@id='%s']" % setting_id)
    return (node.text or '') if node is not None else ''


def resume_points(history):
    """Resume positions of unfinished videos, keyed by video ID."""
    return dict((entry['id'], (entry['position'], entry['total']))
                for entry in history if _in_progress(entry, 1))


def continue_items(history):
    """Videos with real progress that are not yet watched to the end."""
    return [entry for entry in history if _in_progress(entry, CONTINUE_MIN_SECONDS)]


def recommended(history, fetch_related, sources=3):
    """Interleave the related videos of the newest watched videos."""
    seeds = [entry['id'] for entry in history if not entry.get('is_live')][:sources]
    results, _ = innertube._parallel(fetch_related, seeds)
    watched = set(entry['id'] for entry in history)
    lists = [results[seed] for seed in seeds if seed in results]
    items = []
    for row in range(max([len(related) for related in lists] or [0])):
        for related in lists:
            if row < len(related) and related[row]['id'] not in watched:
                watched.add(related[row]['id'])
                items.append(related[row])
    return items


def parse_takeout_csv(text):
    """Read subscriptions.csv from Google Takeout (YouTube and YouTube Music)."""
    rows = list(csv.reader(io.StringIO(text.lstrip('﻿'))))
    if not rows or [cell.strip() for cell in rows[0][:1]] != ['Channel Id']:
        raise ValueError('Choose subscriptions.csv from Google Takeout')
    channels = []
    seen = set()
    for row in rows[1:]:
        if len(row) < 3 or row[0].strip() in seen:
            continue
        try:
            channel_id, = innertube.channel_ids([row[0].strip()])
        except ValueError:
            continue
        seen.add(channel_id)
        channels.append({'id': channel_id, 'title': row[2].strip()})
    return channels


_CACHE_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS cache ('
    'key TEXT PRIMARY KEY, '
    'value TEXT NOT NULL, '
    'stored_at REAL NOT NULL, '
    'expires_at REAL NOT NULL)'
)
_CACHE_INDEX = 'CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache (expires_at)'
_BATCH_SIZE = 500
# Queued background work that the service has not done in a day is dropped.
JOB_TTL = 86400


def _is_corrupt_db(exc):
    """Only a damaged file justifies a delete: never a constraint, API or lock error."""
    if (not isinstance(exc, sqlite3.DatabaseError)
            or isinstance(exc, (sqlite3.IntegrityError, sqlite3.ProgrammingError,
                                sqlite3.InterfaceError))):
        return False
    message = str(exc).lower()
    return any(token in message for token in ('malformed', 'not a database', 'corrupt'))


def _file_identity(path):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def _jittered_ttl(ttl):
    return ttl * random.uniform(0.95, 1.05) if ttl > 0 else 0


class Cache(object):
    """SQLite WAL response cache shared by plugin runs and the service."""

    def __init__(self, directory):
        self.directory = directory
        self.db_path = os.path.join(directory, 'cache.db')
        self._local = threading.local()
        self._lock = threading.Lock()
        self._conns = []
        # Connections to a cache.db that another process replaced or removed.
        # Closing one deletes "cache.db-wal" by name, the WAL of the new file.
        self._orphaned = []
        self._generation = 0
        self._schema_gen = -1

    def _connect(self):
        conn = getattr(self._local, 'conn', None)
        gen = getattr(self._local, 'gen', -1)
        if conn is not None and gen == self._generation:
            if _file_identity(self.db_path) == getattr(self._local, 'identity', None):
                return conn
            with self._lock:
                if conn in self._conns:
                    self._conns.remove(conn)
                self._orphaned.append(conn)
            self._local.conn = None
            conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None
        os.makedirs(self.directory, exist_ok=True)
        # Each thread uses a separate connection; close() may run on another
        # thread after that thread ended, for example the service's refresh thread.
        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('PRAGMA busy_timeout=5000')
            conn.execute('PRAGMA temp_store=MEMORY')
            with self._lock:
                current_gen = self._generation
                if self._schema_gen != current_gen:
                    conn.execute(_CACHE_SCHEMA)
                    conn.execute(_CACHE_INDEX)
                    conn.commit()
                    self._schema_gen = current_gen
                self._conns.append(conn)
        except BaseException:
            conn.close()
            raise
        self._local.conn = conn
        self._local.gen = current_gen
        self._local.identity = _file_identity(self.db_path)
        return conn

    def _reset_corrupt(self):
        with self._lock:
            self._generation += 1
            self._schema_gen = -1
            conns = list(self._conns)
            self._conns.clear()
        self._local.conn = None
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        for suffix in ('', '-wal', '-shm'):
            try:
                os.unlink(self.db_path + suffix)
            except OSError:
                pass

    def __del__(self):
        self.close()

    def close(self):
        """Close every SQLite connection held by this Cache instance."""
        with self._lock:
            self._generation += 1
            conns = list(self._conns)
            self._conns.clear()
        self._local.conn = None
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def stored(self, keys, now=None):
        """Return {key: (value, stored_at)} for every unexpired key in one batch lookup."""
        unique = list(dict.fromkeys(keys or ()))
        if not unique or not os.path.exists(self.db_path):
            return {}
        actual_now = time.time() if now is None else now
        found = {}
        try:
            conn = self._connect()
            for start in range(0, len(unique), _BATCH_SIZE):
                chunk = unique[start:start + _BATCH_SIZE]
                placeholders = ','.join('?' for _ in chunk)
                rows = conn.execute(
                    'SELECT key, value, stored_at FROM cache WHERE key IN (%s) AND expires_at >= ?'
                    % placeholders,
                    chunk + [actual_now],
                ).fetchall()
                for key, raw, stored_at in rows:
                    try:
                        found[key] = (json.loads(raw), stored_at)
                    except (ValueError, TypeError):
                        continue
        except sqlite3.DatabaseError as exc:
            if _is_corrupt_db(exc):
                self._reset_corrupt()
            return {}
        except (OSError, sqlite3.Error):
            return {}
        return found

    def get_many(self, keys, now=None):
        """Return {key: value} for every unexpired key in one batch lookup."""
        return {key: value for key, (value, _) in self.stored(keys, now=now).items()}

    def enqueue(self, prefix, ids, ttl=JOB_TTL):
        """Queue work for the background service: one key prefix + ID per ID."""
        self.set_many({prefix + item_id: None for item_id in ids}, ttl)

    def take(self, prefix, limit, now=None):
        """Remove and return up to limit queued IDs under prefix, oldest first."""
        if not os.path.exists(self.db_path):
            return []
        actual_now = time.time() if now is None else now
        # Every key with the prefix sorts between the prefix and this bound.
        bound = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        try:
            conn = self._connect()
            with conn:
                rows = conn.execute(
                    'SELECT key FROM cache WHERE key >= ? AND key < ? AND expires_at >= ? '
                    'ORDER BY stored_at LIMIT ?', (prefix, bound, actual_now, limit)).fetchall()
                conn.executemany('DELETE FROM cache WHERE key = ?', rows)
        except sqlite3.DatabaseError as exc:
            if _is_corrupt_db(exc):
                self._reset_corrupt()
            return []
        except (OSError, sqlite3.Error):
            return []
        return [key[len(prefix):] for key, in rows]

    def set_many(self, entries, ttl, now=None):
        """Store every (key, value) pair in one transaction."""
        items = list(entries.items()) if isinstance(entries, dict) else list(entries or ())
        if not items:
            return
        stored_at = time.time() if now is None else now
        rows = [
            (key, json.dumps(value, ensure_ascii=False), stored_at,
             stored_at + (_jittered_ttl(ttl) if now is None else ttl))
            for key, value in items
        ]
        for attempt in range(2):
            try:
                conn = self._connect()
                with conn:
                    conn.executemany(
                        'INSERT OR REPLACE INTO cache (key, value, stored_at, expires_at) '
                        'VALUES (?, ?, ?, ?)',
                        rows,
                    )
                return
            except sqlite3.DatabaseError as exc:
                if _is_corrupt_db(exc) and attempt == 0:
                    self._reset_corrupt()
                    continue
                return
            except (OSError, sqlite3.Error):
                return

    def set(self, key, value, ttl, now=None):
        """Store one cached value under key."""
        self.set_many({key: value}, ttl, now=now)

    def get(self, key, ttl, fetch, now=None, store=None):
        """Return a cached value younger than ttl seconds, else fetch and store.

        With store, a fetched value is cached only when store(value) is true.
        """
        actual_now = time.time() if now is None else now
        if os.path.exists(self.db_path):
            try:
                conn = self._connect()
                row = conn.execute(
                    'SELECT value, stored_at, expires_at FROM cache WHERE key = ?',
                    (key,),
                ).fetchone()
                if row is not None:
                    raw, stored_at, expires_at = row
                    fresh = (expires_at >= actual_now if now is None
                             else actual_now - stored_at <= ttl)
                    if fresh:
                        return json.loads(raw)
            except sqlite3.DatabaseError as exc:
                if _is_corrupt_db(exc):
                    self._reset_corrupt()
            except (OSError, sqlite3.Error, ValueError, TypeError):
                pass
        value = fetch()
        if store is None or store(value):
            self.set(key, value, ttl, now=now)
        return value

    def prune(self, max_age, now=None):
        """Delete expired or aged cache rows and old legacy JSON cache files."""
        actual_now = time.time() if now is None else now
        limit = actual_now - max_age
        if os.path.exists(self.db_path):
            try:
                conn = self._connect()
                with conn:
                    conn.execute(
                        'DELETE FROM cache WHERE expires_at < ? OR stored_at < ?',
                        (actual_now, limit),
                    )
                conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
            except sqlite3.DatabaseError as exc:
                if _is_corrupt_db(exc):
                    self._reset_corrupt()
            except (OSError, sqlite3.Error):
                pass
        try:
            names = os.listdir(self.directory)
        except OSError:
            return
        for name in names:
            if not name.endswith('.json'):
                continue
            path = os.path.join(self.directory, name)
            try:
                if os.path.getmtime(path) < limit:
                    os.remove(path)
            except OSError:
                continue
