"""Persistent cache for verified synchronized lyrics."""

from contextlib import closing
from hashlib import sha256
import json
import math
import unicodedata

from .. import lyrics
from .parser import MAX_LINES, MAX_TEXT, MAX_TIME, MAX_WORDS


CACHE_LIMIT, CACHE_BYTES, CACHE_AGE = 500, 20 * 1024 * 1024, 30 * 86400
MATCHER_CACHE_VERSION = 3
MAX_ENTRY_BYTES = 10 * 1024 * 1024


def _valid_time(value):
    return type(value) in (int, float) and 0 <= value <= MAX_TIME


def _cached_words(data):
    if not isinstance(data, list) or len(data) > MAX_WORDS:
        raise ValueError("Invalid cached word list")
    words = []
    for word in data:
        if (not isinstance(word, list) or len(word) != 3
                or not _valid_time(word[0]) or not _valid_time(word[1]) or word[0] > word[1]
                or not isinstance(word[2], str) or not 0 < len(word[2]) <= MAX_TEXT
                or words and word[0] < words[-1].start):
            raise ValueError("Invalid cached lyric word")
        words.append(lyrics.LyricWord(*word))
    return tuple(words)


def _cache_line(line):
    fields = [line.time, line.text]
    if line.words:
        fields.append([(word.start, word.end, word.text) for word in line.words])
    return fields


class _LyricsCache:
    """SQLite storage used by LyricsFinder alongside its in-memory cache."""

    def _cache_key(self, track, storefront, order):
        # Keep punctuation and version labels. Matcher changes recheck old decisions.
        names = [" ".join(unicodedata.normalize("NFKC", name).casefold().split())
                 for name in (track.title, track.artist, track.album)]
        return sha256(json.dumps([lyrics.MATCHER_CACHE_VERSION, names, storefront, order],
                                 ensure_ascii=False).encode()).hexdigest()

    def _cached_lyrics(self, track, storefront, order):
        if self.cache_path is None or track.duration <= 0:
            return None
        try:
            if not self.cache_path.is_file():
                return None
            with closing(lyrics.sqlite3.connect(self.cache_path, timeout=.1)) as db, db:
                db.execute("PRAGMA cache_size=-256")
                row = db.execute("SELECT duration, data FROM lyrics WHERE identity=? AND ABS(duration-?)<=0.25 "
                                 "AND saved>=? AND length(CAST(data AS BLOB))<=? "
                                 "ORDER BY ABS(duration-?) LIMIT 1",
                                 (self._cache_key(track, storefront, order), track.duration,
                                  lyrics.time.time() - lyrics.CACHE_AGE, MAX_ENTRY_BYTES, track.duration)).fetchone()
                if row is None:
                    return None
                data = json.loads(row[1])
                if (not isinstance(data, dict) or data.get("source") not in ("酷狗", "LRCLIB", "网易云音乐", "QQ音乐", "本地歌词")
                        or any(not isinstance(data.get(key), str) or not 0 < len(data[key]) <= 1024
                               for key in ("title", "artist"))
                        or not isinstance(data.get("lines"), list) or not 2 <= len(data["lines"]) <= MAX_LINES):
                    return None
                lines = []
                for line in data["lines"]:
                    if (not isinstance(line, list) or len(line) not in (2, 3) or not _valid_time(line[0])
                            or not isinstance(line[1], str) or len(line[1]) > MAX_TEXT
                            or lines and line[0] <= lines[-1].time):
                        return None
                    words = _cached_words(line[2]) if len(line) == 3 else ()
                    if words and "".join(word.text for word in words) != line[1]:
                        return None
                    lines.append(lyrics.LyricLine(line[0], line[1], words))
                if sum(bool(line.text.strip()) and line.time <= track.duration + 5 for line in lines) < 2:
                    return None
                db.execute("UPDATE lyrics SET used=? WHERE identity=? AND duration=?",
                           (lyrics.time.time(), self._cache_key(track, storefront, order), row[0]))
                return lyrics.Lyrics(tuple(lines), data["source"], data["title"], data["artist"])
        except (OSError, lyrics.sqlite3.Error, ValueError, TypeError, RecursionError):
            lyrics.LOG.warning("Local lyric cache unavailable; continuing with online matching")
        return None

    def _cache_lyrics(self, track, storefront, order, document, selected):
        if self.cache_path is None or selected is None or not math.isfinite(track.duration) or track.duration <= 0:
            return
        try:
            data = json.dumps(dict(source=document.source, title=document.title, artist=document.artist,
                                   lines=[_cache_line(line) for line in document.lines], selected=selected),
                              ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(data.encode("utf-8")) > MAX_ENTRY_BYTES:
                return
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(lyrics.sqlite3.connect(self.cache_path, timeout=.1)) as db, db:
                db.execute("PRAGMA cache_size=-256")
                db.execute("CREATE TABLE IF NOT EXISTS lyrics (identity TEXT NOT NULL, duration REAL NOT NULL, "
                           "data TEXT NOT NULL, saved REAL NOT NULL, used REAL NOT NULL, PRIMARY KEY(identity,duration))")
                now = lyrics.time.time()
                db.execute("INSERT OR REPLACE INTO lyrics VALUES(?,?,?,?,?)",
                           (self._cache_key(track, storefront, order), track.duration, data, now, now))
                db.execute("DELETE FROM lyrics WHERE saved<?", (now - lyrics.CACHE_AGE,))
                rows = db.execute("SELECT identity,duration,length(CAST(data AS BLOB)) FROM lyrics ORDER BY used DESC").fetchall()
                size = 0
                for index, (identity, duration, length) in enumerate(rows):
                    size += length
                    if index >= lyrics.CACHE_LIMIT or size > lyrics.CACHE_BYTES:
                        db.execute("DELETE FROM lyrics WHERE identity=? AND duration=?", (identity, duration))
        except (OSError, lyrics.sqlite3.Error, ValueError, TypeError):
            lyrics.LOG.warning("Could not save local lyrics; playback is unaffected")

    def clear_cache(self):
        self.cache.clear()
        self.round_cache.clear()
        self.candidates.clear()
        if self.cache_path is not None:
            try:
                self.cache_path.unlink(missing_ok=True)
            except OSError:
                lyrics.LOG.warning("Could not clear local lyric cache")
                return False
        return True
