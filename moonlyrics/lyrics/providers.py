"""Provider requests and evidence used to select synchronized lyrics."""

import base64
from datetime import datetime, timezone
import html
from itertools import islice
import json
import re

from .. import lyrics
from ..playback import finite


PROVIDER_LABELS = {"netease": "网易云音乐", "qq": "QQ音乐", "kugou": "酷狗", "lrclib": "LRCLIB"}


class _LyricProviders:
    """Provider implementations used by LyricsFinder during a search."""

    def _remember(self, provider, identifier, track, records=(), payload=None, *, manual=False):
        if (not identifier or type(identifier) not in (int, str, tuple) or not track.title or not track.artist
                or (track.duration <= 0 and not manual)):
            return
        if manual and ((provider, identifier) in self.candidates
                       or sum(source == provider for source, _ in self.candidates) >= 10):
            return
        self.candidates[provider, identifier] = lyrics.LyricCandidate(provider, identifier, track, tuple(records), payload or {})
        if len(self.candidates) > 64:
            aliases = self.alias_cache.get((self.current_track, self.current_storefront), [self.current_track])
            def relevance(key):
                item = self.candidates[key]
                if not self.current_track:
                    return (True, True, item.track.duration)
                facts = lyrics.recording_evidence(item.track, aliases)
                return (not facts.title, not facts.fragment, facts.gap)
            self.candidates.pop(max(reversed(self.candidates), key=relevance))

    def _kugou_download(self, candidate, fmt):
        data = self._json("https://lyrics.kugou.com/download", ver=1, client="pc", id=candidate.identifier,
                          accesskey=candidate.payload["accesskey"], fmt=fmt, charset="utf8")
        if not isinstance(data, dict):
            raise ValueError("Invalid Kugou lyric response")
        return base64.b64decode(data.get("content", ""), validate=True)

    def _kugou_words(self, candidate):
        # Reserve time and a separate backoff bucket for the regular LRC request.
        previous = self.stage_deadline
        now = lyrics.time.monotonic()
        remaining = min(self.deadline, previous or self.deadline) - now
        self.stage_deadline = now + min(2., remaining / 2)
        failures = self.failures.copy()
        try:
            raw = self._kugou_download(candidate, "krc")
            if raw.startswith(b"krc1"):
                return lyrics.parse_synced_krc(raw, candidate.track.duration)
            # Some servers return timed LRC even when KRC is requested.
            return lyrics.parse_synced_lrc(html.unescape(raw.decode("utf-8-sig")), candidate.track.duration)
        except (lyrics.StageExpired, lyrics.requests.RequestException, ValueError, TypeError, KeyError):
            return ()
        finally:
            self.stage_deadline = previous
            self.failures.intersection_update(failures)

    def _download(self, candidate):
        key = candidate.provider, candidate.identifier
        if key in self.attempted_lyrics:
            return None
        provider, identifier = key
        raw, lines = "", ()
        try:
            if provider == "netease":
                data = self._json("https://music.163.com/api/song/lyric", headers={"Referer": "https://music.163.com/"},
                                  id=identifier, lv=-1, kv=-1, tv=-1, yv=-1)
                if not isinstance(data, dict) or data.get("code") != 200:
                    raise ValueError("Invalid NetEase lyric response")
                if not data.get("nolyric"):
                    yrc, lrc = data.get("yrc"), data.get("lrc")
                    if isinstance(yrc, dict) and yrc.get("lyric"):
                        lines = lyrics.parse_synced_yrc(yrc["lyric"], candidate.track.duration)
                    if not lines and isinstance(lrc, dict):
                        raw = lrc.get("lyric") or ""
                    elif not lines and not isinstance(yrc, dict):
                        raise ValueError("Invalid NetEase lyric response")
            elif provider == "qq":
                data = self._json("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
                                  headers={"Referer": "https://y.qq.com/"}, songmid=identifier, format="json", nobase64=1)
                if not isinstance(data, dict) or data.get("code") != 0:
                    raise ValueError("Invalid QQ lyric response")
                raw = data.get("lyric") or ""
            elif provider == "kugou":
                lines = self._kugou_words(candidate)
                if not lines:
                    raw = self._kugou_download(candidate, "lrc").decode("utf-8-sig")
            else:
                raw = candidate.payload.get("syncedLyrics") or candidate.payload.get("plainLyrics") or ""
            if not lines:
                raw = html.unescape(raw)
                lines = lyrics.parse_synced_lrc(raw, candidate.track.duration)
            if lines:
                self.selected_candidate = candidate
                return lyrics.Lyrics(lines, PROVIDER_LABELS[provider],
                              candidate.track.title, candidate.track.artist)
            self.attempted_lyrics.add(key)
            self.plain_found |= len(raw.strip()) >= 20 and not lyrics._stamp.search(raw)
        except (lyrics.requests.RequestException, ValueError, TypeError, KeyError, UnicodeError):
            self.failures.add(provider + " lyrics")
        return None

    def _resolve_candidates(self, aliases, order, *, deep=False):
        for provider in order:
            retained = [item for item in self.candidates.values() if item.provider == provider]
            matches = []
            for item in retained:
                facts = lyrics.recording_evidence(item.track, aliases)
                if facts.conflict:
                    continue
                rank = (not facts.title, not facts.album, facts.gap)
                matches.append((rank, item.identifier, item.track, item.records))
            accepted = (self._source_matches(provider, matches, aliases) if provider in ("netease", "qq")
                        else (row[:3] for row in sorted(matches, key=lambda row: row[0])
                              if lyrics.match_rank(row[2], aliases) is not None))
            for _, identifier, _ in islice(accepted, 2):
                result = self._download(self.candidates[provider, identifier])
                if result:
                    return result
            if deep and provider in ("netease", "qq"):
                verified = [item for item in retained if self._verify_single(item, aliases)]
                # Several different credit sets remain ambiguous even when their releases look alike.
                credits = {tuple(sorted(lyrics.normalize(record.get("name")) for record in item.records)) for item in verified}
                if len(credits) > 1:
                    self.uncertain_found = True
                    continue
                for item in verified[:2]:
                    result = self._download(item)
                    if result:
                        return result
        return None

    def _artist_catalog(self, track, storefront):
        if not track.album:
            return
        payload = self._json("https://itunes.apple.com/search", term=track.artist,
                             country=storefront, entity="musicArtist", limit=10)
        rows = payload.get("results", []) if isinstance(payload, dict) else []
        artists = [row for row in rows[:10] if isinstance(row, dict) and type(row.get("artistId")) is int
                   and row["artistId"] > 0 and lyrics.same_artists(str(row.get("artistName") or ""), track.artist)]
        if not artists:
            return
        artists.sort(key=lambda row: row["artistName"].casefold() != track.artist.casefold())
        matches = []
        for artist in artists[:3]:
            key = artist["artistId"], storefront
            albums = self.artist_albums.get(key)
            if albums is None:
                data = self._json("https://itunes.apple.com/lookup", id=artist["artistId"], country=storefront,
                                  entity="album", limit=200)
                albums = data.get("results", []) if isinstance(data, dict) else []
                if not isinstance(albums, list):
                    continue
                if len(self.artist_albums) >= 16:
                    self.artist_albums.pop(next(iter(self.artist_albums)))
                self.artist_albums[key] = albums
            matches.extend(row for row in albums[:200] if isinstance(row, dict) and type(row.get("collectionId")) is int
                           and row["collectionId"] > 0 and lyrics.name_forms(row.get("collectionName"), album=True)
                           & lyrics.name_forms(track.album, album=True)
                           and lyrics.same_artists(str(row.get("artistName") or ""), track.artist))
        verified = []
        for album in matches[:2]:
            data = self._json("https://itunes.apple.com/lookup", id=album["collectionId"], country=storefront,
                              entity="song", limit=200)
            for row in data.get("results", []) if isinstance(data, dict) else []:
                if not isinstance(row, dict) or row.get("collectionId") != album["collectionId"]:
                    continue
                for identifier, candidate in self._apple_tracks(dict(results=[row])):
                    if identifier and lyrics.match_rank(candidate, [track], tolerance=1.5) is not None:
                        verified.append(row)
        if len({row["trackId"] for row in verified}) == 1:
            if len(self.apple_records) >= 64:
                self.apple_records.pop(next(iter(self.apple_records)))
            self.apple_records[track, storefront] = verified[0]

    def _same_cover(self, left, right):
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QImage
        signatures = []
        for url in (left, right):
            if not isinstance(url, str):
                return False
            url = url.replace("http://", "https://", 1)
            if not re.fullmatch(r"https://(?:is\d-ssl\.mzstatic\.com|p\d\.music\.126\.net|y\.gtimg\.cn)/[^\s]{1,1500}", url):
                return False
            if re.match(r"https://p\d\.music\.126\.net/", url) and "?" not in url:
                url += "?param=100y100"
            if url not in self.cover_cache:
                self._check()
                remaining = min(self.deadline, self.stage_deadline or self.deadline) - lyrics.time.monotonic()
                self.request_count += 1
                response = self.session.get(url, timeout=max(.1, min(2., remaining)))
                response.raise_for_status()
                if len(response.content) > 1_000_000:
                    return False
                image = QImage.fromData(response.content)
                if image.isNull() or max(image.width(), image.height()) > 4096:
                    return False
                image = image.scaled(16, 16, transformMode=Qt.TransformationMode.SmoothTransformation)
                signature = tuple(channel for y in range(16) for x in range(16)
                                  for channel in image.pixelColor(x, y).getRgb()[:3])
                if len(self.cover_cache) >= 32:
                    self.cover_cache.pop(next(iter(self.cover_cache)))
                self.cover_cache[url] = signature
                self._check()
            signatures.append(self.cover_cache[url])
        left, right = signatures
        # Flat placeholder art cannot establish a release identity.
        if any(sum(sum((value - sum(values[channel::3]) / 256) ** 2 for value in values[channel::3])
                       for channel in range(3)) / len(values) < 100 for values in signatures):
            return False
        return sum(abs(a - b) for a, b in zip(left, right)) / len(left) <= 8

    def _verify_single(self, item, aliases):
        facts = lyrics.recording_evidence(item.track, aliases)
        original = self.apple_records.get((self.current_track, self.current_storefront))
        if (facts.conflict or not facts.fragment or not facts.album or facts.gap > .5 or not original
                or original.get("trackCount") != 1 or item.provider not in ("netease", "qq")):
            return False
        source = lyrics.artist_parts(item.track.artist + " & " + lyrics.split_credit(item.track.title)[1])
        rosters = lyrics.recording_rosters(aliases)
        partial = False
        for expected in rosters:
            small, large = sorted((source, expected), key=len)
            partial |= bool(small) and len(small) != len(large) and all(
                sum(bool(part & other) for other in large) == 1 for part in small)
        if not partial:
            return False
        identities = [self._artist_id(item.provider, record) for record in item.records]
        if None in identities or len(set(identities)) != len(identities):
            return False
        try:
            if item.provider == "netease":
                album_id = item.payload.get("album", item.payload.get("al", {})).get("id")
                if type(album_id) is not int or not 0 < album_id < 10 ** 15:
                    return False
                data = self._json(f"https://music.163.com/api/album/{album_id}", id=album_id,
                                  headers={"Referer": "https://music.163.com/"})
                album = data.get("album") if isinstance(data, dict) and data.get("code") == 200 else None
                songs = data.get("songs", album.get("songs")) if isinstance(album, dict) else None
                if (not isinstance(album, dict) or album.get("id") != album_id or not isinstance(songs, list)
                        or len(songs) != 1 or not isinstance(songs[0], dict) or songs[0].get("id") != item.identifier):
                    return False
                candidate, _ = self._netease_record(songs[0])
                source_day = datetime.fromtimestamp(finite(album.get("publishTime")) / 1000, timezone.utc).date()
                cover = album.get("picUrl")
            else:
                album = item.payload.get("album", {})
                mid = album.get("mid")
                if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", mid):
                    return False
                body = dict(comm=dict(ct="19", cv="1859", uin="0"),
                            req=dict(module="music.musichallAlbum.AlbumInfoServer", method="GetAlbumDetail",
                                     param=dict(albumMid=mid)))
                data = self._json("https://u.y.qq.com/cgi-bin/musicu.fcg", headers={"Referer": "https://y.qq.com/"}, body=body)
                request = data.get("req") if isinstance(data, dict) and data.get("code") == 0 else None
                details = request.get("data") if isinstance(request, dict) and request.get("code") == 0 else None
                info = details.get("basicInfo") if isinstance(details, dict) else None
                if not isinstance(info, dict):
                    raise ValueError("Invalid QQ album detail response")
                if info.get("albumMid") != mid or info.get("albumType") != "Single":
                    return False
                body = dict(body, req=dict(module="music.musichallAlbum.AlbumSongList", method="GetAlbumSongList",
                            param=dict(albumMid=mid, albumID=album.get("id"), begin=0, num=10, order=2)))
                data = self._json("https://u.y.qq.com/cgi-bin/musicu.fcg", headers={"Referer": "https://y.qq.com/"}, body=body)
                request = data.get("req") if isinstance(data, dict) and data.get("code") == 0 else None
                listing = request.get("data") if isinstance(request, dict) and request.get("code") == 0 else None
                if not isinstance(listing, dict):
                    raise ValueError("Invalid QQ album song response")
                songs = listing.get("songList", [])
                if (listing.get("albumMid") != mid or listing.get("totalNum") != 1 or not isinstance(songs, list)
                        or len(songs) != 1 or not isinstance(songs[0], dict)):
                    return False
                song = songs[0].get("songInfo", {})
                if not isinstance(song, dict) or not isinstance(song.get("album"), dict):
                    return False
                if song.get("mid") != item.identifier or song["album"].get("mid") != mid:
                    return False
                records = song.get("singer", [])
                if not isinstance(records, list) or not all(isinstance(record, dict) and isinstance(record.get("name"), str)
                                                          for record in records):
                    return False
                candidate = lyrics.Track(str(song.get("title") or song.get("name") or ""),
                                  " & ".join(record["name"] for record in records),
                                  str(song.get("album", {}).get("name") or ""), finite(song.get("interval")))
                source_day = datetime.fromisoformat(info["publishDate"]).date()
                cover = f"https://y.gtimg.cn/music/photo_new/T002R300x300M000{mid}.jpg"
            original_duration = finite(original.get("trackTimeMillis")) / 1000
            if (candidate is None or lyrics.title_name(candidate.title) != lyrics.title_name(item.track.title)
                    or not lyrics.same_artists(candidate.artist, item.track.artist)
                    or abs(candidate.duration - original_duration) > (.15 if item.provider == "netease" else 1.)
                    or not original.get("releaseDate")):
                return False
            apple_day = datetime.fromisoformat(original["releaseDate"].replace("Z", "+00:00")).date()
            verified = source_day == apple_day and self._same_cover(original.get("artworkUrl100"), cover)
            if verified:
                item.proof = "single_release_artwork_date_timing_credits"
            return verified
        except (lyrics.requests.RequestException, ValueError, TypeError, KeyError, OverflowError, OSError):
            self.failures.add("Single release verification")
            return False

    def _json(self, url, *, body=None, headers=None, **params):
        self._check()
        key = url, json.dumps((params, body, headers), sort_keys=True, ensure_ascii=True)
        endpoint = url + "?fmt=krc" if params.get("fmt") == "krc" else url
        if key in self.round_cache:
            return self.round_cache[key]
        if lyrics.time.monotonic() < self.endpoint_retry_at.get(endpoint, 0):
            self.failures.add(endpoint)
            raise lyrics.requests.RequestException("Endpoint is temporarily limited; respecting backoff")
        if "lrclib.net/" in url:
            delay = self.lrclib_next - lyrics.time.monotonic()
            if delay > 0:
                lyrics.time.sleep(min(delay, .5))
                self._check()
            self.lrclib_next = lyrics.time.monotonic() + .25
        response = None
        try:
            remaining = min(self.deadline, self.stage_deadline or self.deadline) - lyrics.time.monotonic()
            if remaining <= .1:
                if self.deadline - lyrics.time.monotonic() <= .1:
                    raise TimeoutError("歌词匹配超时，可以重新尝试")
                raise lyrics.StageExpired()
            options = dict(timeout=(min(1.5, remaining * .35), min(3., remaining * .65)))
            self.request_count += 1
            if headers:
                options["headers"] = headers
            response = (self.session.get(url, params=params, **options) if body is None
                        else self.session.post(url, params=params, json=body, **options))
            response.raise_for_status()
            if len(response.content) > 3_000_000:
                raise ValueError("Lyrics response is too large")
            data = response.json()
            if isinstance(data, dict) and data.get("code") in (-462, 301):
                self.endpoint_retry_at[url] = lyrics.time.monotonic() + 60
                raise lyrics.requests.RequestException("Anonymous catalog access is temporarily limited")
        except (lyrics.requests.RequestException, ValueError) as exc:
            self.failures.add(endpoint)
            if getattr(response, "status_code", None) in (429, 503):
                try:
                    seconds = max(2., min(120., float(response.headers.get("Retry-After", "15"))))
                except (ValueError, TypeError):
                    seconds = 15.
                self.endpoint_retry_at[endpoint] = lyrics.time.monotonic() + seconds
            lyrics.LOG.info("Lyric request failed: endpoint=%s status=%s error=%s",
                     url, getattr(response, "status_code", None), type(exc).__name__)
            raise
        if (len(self.round_cache) < 96 and (not isinstance(data, dict)
                or data.get("code", 0) in (0, 200) and data.get("status", 200) in (1, 200)
                and (not isinstance(data.get("req"), dict) or data["req"].get("code", 0) == 0))):
            self.round_cache[key] = data
        self._check()
        return data

    @staticmethod
    def _apple_tracks(payload):
        if not isinstance(payload, dict):
            return []
        return [(item.get("trackId"), lyrics.Track(str(item.get("trackName") or ""),
                str(item.get("artistName") or ""), str(item.get("collectionName") or ""),
                finite(item.get("trackTimeMillis")) / 1000))
                for item in payload.get("results", []) if isinstance(item, dict) and item.get("kind") == "song"]

    def _aliases(self, track, storefront):
        key = track, storefront
        if key in self.alias_cache:
            return self.alias_cache[key]
        aliases = [track]
        try:
            try:
                payload = self._json("https://itunes.apple.com/search", term=f"{track.title} {track.artist}",
                                     country=storefront, entity="song", limit=25)
            except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                self.failures.add("Apple song search")
                payload = dict(results=[])
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                self.failures.add("Apple")
                payload = dict(results=[])
            matches = [(lyrics.match_rank(candidate, [track]), identifier, candidate)
                       for identifier, candidate in self._apple_tracks(payload)]
            catalog_records = payload["results"]
            matches = [item for item in matches if item[0] is not None and item[1]]
            if not matches and lyrics.normalize(track.album) and track.duration > 0:
                # Song search may omit the vocal recording while the public album still lists it.
                catalog = self._json("https://itunes.apple.com/search", term=f"{track.artist} {track.album}",
                                     country=storefront, entity="song", limit=25)
                albums = catalog.get("results") if isinstance(catalog, dict) else None
                if not isinstance(albums, list):
                    self.failures.add("Apple album names")
                    albums = []
                identifiers = []
                for album in albums[:10]:
                    if (not isinstance(album, dict) or lyrics.normalize(album.get("collectionName")) != lyrics.normalize(track.album)
                            or not isinstance(album.get("artistName"), str) or not lyrics.same_artists(album["artistName"], track.artist)):
                        continue
                    identifier = album.get("collectionId")
                    if type(identifier) is int and 0 < identifier < 10 ** 15 and identifier not in identifiers:
                        identifiers.append(identifier)
                for album_id in identifiers[:2]:
                    try:
                        catalog = self._json("https://itunes.apple.com/lookup", id=album_id, country=storefront, entity="song")
                        songs = catalog.get("results") if isinstance(catalog, dict) else None
                        if not isinstance(songs, list):
                            self.failures.add("Apple album names")
                            continue
                        songs = [item for item in songs if isinstance(item, dict) and item.get("collectionId") == album_id]
                        matches = [(lyrics.match_rank(candidate, [track]), identifier, candidate)
                                   for identifier, candidate in self._apple_tracks(dict(results=songs))]
                        matches = [item for item in matches if item[0] is not None and item[1]]
                        if matches:
                            catalog_records = songs
                            lyrics.LOG.info("Recording recovered from Apple album: album_id=%s", album_id)
                            break
                    except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                        self.failures.add("Apple album names")
            if matches:
                _, identifier, original = min(matches, key=lambda item: item[0])
                record = next((item for item in catalog_records if isinstance(item, dict)
                               and item.get("trackId") == identifier), {})
                if type(record.get("collectionId")) is int and record["collectionId"] > 0:
                    if len(self.apple_records) >= 64:
                        self.apple_records.pop(next(iter(self.apple_records)))
                    self.apple_records[key] = record
                names = track.title + track.artist + track.album
                japanese = storefront == "jp" or lyrics.has_japanese(names)
                japanese_title = japanese and (lyrics.has_japanese(track.title) or lyrics.has_chinese(track.title))
                chinese = lyrics.has_chinese(names) and not japanese
                countries = ("hk", "tw", "kr") if chinese else ("kr", "jp", "hk", "tw")
                if japanese:
                    countries = ("jp", "us", "kr", "hk", "tw")

                def chinese_alias(alias):
                    return (not lyrics.has_japanese(alias.title + alias.artist)
                            and lyrics.has_chinese(alias.title) and lyrics.has_chinese(alias.artist))

                checked_korean = False
                for country in countries:
                    if country == "tw" and any(chinese_alias(alias) for alias in aliases):
                        continue
                    checked_korean |= country == "kr"
                    try:
                        localized = self._json("https://itunes.apple.com/lookup", id=identifier, country=country, entity="song")
                        if not isinstance(localized, dict) or not isinstance(localized.get("results"), list):
                            self.failures.add("Apple localized names")
                            continue
                        for found_id, candidate in self._apple_tracks(localized):
                            if (found_id != identifier or not candidate.title or not candidate.artist
                                    or abs(candidate.duration - original.duration) > 1):
                                continue
                            if not any(lyrics.normalize(candidate.title) == lyrics.normalize(alias.title)
                                       and lyrics.normalize(candidate.artist) == lyrics.normalize(alias.artist) for alias in aliases):
                                aliases.append(candidate)
                                if key not in self.alias_cache and len(self.alias_cache) >= 64:
                                    self.alias_cache.pop(next(iter(self.alias_cache)))
                                self.alias_cache[key] = aliases
                    except (lyrics.requests.RequestException, ValueError, TypeError, KeyError) as error:
                        self.failures.add("Apple localized names")
                        lyrics.LOG.info("Localized name lookup failed: country=%s error=%s", country, type(error).__name__)
                    if japanese:
                        if japanese_title:
                            if any(re.search(r"[A-Za-z]", alias.title) and not
                                   (lyrics.has_japanese(alias.title) or lyrics.has_chinese(alias.title)
                                    or lyrics.has_korean(alias.title)) for alias in aliases[1:]):
                                break
                        elif any(lyrics.has_japanese(alias.title + alias.artist)
                                 or country == "jp" and lyrics.has_chinese(alias.title) for alias in aliases[1:]):
                            break
                    elif any(lyrics.has_japanese(alias.title + alias.artist) or lyrics.has_korean(alias.title + alias.artist)
                             or checked_korean and chinese_alias(alias) for alias in aliases):
                        break
                paired = self.album_cache.get((record.get("collectionId"), storefront), ())
                for apple, source, _ in paired:
                    if apple["trackId"] == identifier and source not in aliases:
                        aliases.append(source)
        except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
            lyrics.LOG.debug("Apple localized name lookup unavailable", exc_info=True)
        self._check()
        return aliases

    def _catalog_aliases(self, aliases):
        expanded = list(aliases)
        artists = {lyrics.normalize(track.artist): track.artist for track in aliases if lyrics.has_chinese(track.artist)}
        for artist in list(artists.values())[:2]:
            try:
                data = self._json("https://songsearch.kugou.com/song_search_v2",
                                  keyword=lyrics._simplified.convert(artist), page=1, pagesize=30)
                if not isinstance(data, dict) or data.get("status") != 1 or not isinstance(data.get("data"), dict):
                    self.failures.add("catalog")
                    continue
                records = data["data"].get("lists")
                if not isinstance(records, list):
                    self.failures.add("catalog")
                    continue
                candidates = {}
                for item in records[:30]:
                    if not isinstance(item, dict) or not isinstance(item.get("SingerName"), str):
                        continue
                    name = html.unescape(re.sub(r"<[^>]+>", "", item["SingerName"])).strip()
                    identifiers = item.get("SingerId")
                    if (len(name) > 128 or not lyrics.related_artist_name(artist, name)
                            or not isinstance(identifiers, list) or len(identifiers) != 1):
                        continue
                    identifier = identifiers[0]
                    if not isinstance(identifier, int) or isinstance(identifier, bool) or identifier <= 0:
                        continue
                    key = lyrics.normalize(name)
                    if key not in candidates:
                        candidates[key] = (name, set())
                    candidates[key][1].add(identifier)
                # Multiple names or performer IDs are ambiguous, even when their spelling is close.
                if len(candidates) != 1:
                    continue
                name, identifiers = next(iter(candidates.values()))
                if len(identifiers) != 1:
                    continue
                for track in aliases:
                    candidate = lyrics.Track(track.title, name, track.album, track.duration)
                    if candidate not in expanded:
                        expanded.append(candidate)
            except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                lyrics.LOG.debug("Artist catalog lookup unavailable", exc_info=True)
        return expanded

    def _kugou(self, aliases, tolerance=5, *, keyword=None):
        queries = [keyword] if keyword is not None else list(dict.fromkeys(
            lyrics._simplified.convert(f"{t.artist} - {title}").strip() for t in reversed(aliases)
            for title in (lyrics.split_credit(t.title)[0], t.title)))
        for query in queries[:4]:
            try:
                data = self._json("https://lyrics.kugou.com/search", ver=1, man="yes", client="pc", keyword=query,
                                  duration=round(aliases[0].duration * 1000) if keyword is None else 0)
                if not isinstance(data, dict) or data.get("status") != 200:
                    self.failures.add("KuGou")
                    continue
                self.reachable = True
                matches = []
                candidates = data.get("candidates")
                if not isinstance(candidates, list):
                    self.failures.add("KuGou")
                    continue
                for item in candidates[:50]:
                    if not isinstance(item, dict):
                        continue
                    candidate = lyrics.Track(str(item.get("song") or ""), str(item.get("singer") or ""),
                                      str(item.get("album") or "") if keyword is not None else "",
                                      duration=finite(item.get("duration")) / 1000)
                    if keyword is not None:
                        if isinstance(item.get("accesskey"), str) and item["accesskey"]:
                            self._remember("kugou", item.get("id"), candidate, payload=item, manual=True)
                        continue
                    if abs(candidate.duration - aliases[0].duration) <= tolerance and item.get("accesskey"):
                        self._remember("kugou", item.get("id"), candidate, payload=item)
                    rank = lyrics.match_rank(candidate, aliases, tolerance)
                    if rank is not None and item.get("id") and item.get("accesskey"):
                        matches.append((rank, item, candidate))
                lyrics.LOG.info("Lyric search: provider=KuGou candidates=%s accepted=%s", len(candidates), len(matches))
                for _, item, candidate in sorted(matches, key=lambda item: item[0])[:2]:
                    result = self._download(lyrics.LyricCandidate("kugou", item["id"], candidate, (), item))
                    if result:
                        return result
            except (lyrics.requests.RequestException, ValueError, TypeError, KeyError, UnicodeError):
                lyrics.LOG.debug("KuGou lyrics unavailable", exc_info=True)
        return None

    def _lrclib(self, aliases, tolerance=5, *, keyword=None):
        if lyrics.time.monotonic() < self.lrclib_retry_at:
            self.failures.add("LRCLIB rate limit")
            return None
        queries = []
        for track in aliases:
            title = lyrics.split_credit(track.title)[0]
            if not lyrics.has_chinese(title):
                queries.append((title, track.artist))
            queries.append((title, None))
        for track in aliases:
            for title in (track.title, lyrics._simplified.convert(track.title), lyrics._traditional.convert(track.title)):
                if not lyrics.has_chinese(title):
                    queries.append((title, track.artist))
                queries.append((title, None))
        for title, artist in ([(None, None)] if keyword is not None else list(dict.fromkeys(queries))[:6]):
            try:
                params = dict(q=keyword) if keyword is not None else dict(track_name=title)
                if artist is not None:
                    params["artist_name"] = artist
                data = self._json("https://lrclib.net/api/search", **params)
                if not isinstance(data, list):
                    self.failures.add("LRCLIB")
                    continue
                self.reachable = True
                matches = []
                for index, item in enumerate(data[:200]):
                    if not isinstance(item, dict) or item.get("instrumental") is True:
                        continue
                    candidate = lyrics.Track(str(item.get("trackName") or ""), str(item.get("artistName") or ""),
                                      str(item.get("albumName") or ""), finite(item.get("duration")))
                    identifier = item.get("id") or (candidate.title, candidate.artist, candidate.album, candidate.duration)
                    if keyword is not None:
                        self._remember("lrclib", identifier, candidate, payload=item, manual=True)
                        continue
                    if not item.get("id"):
                        identifier = (*identifier, index)
                    if abs(candidate.duration - aliases[0].duration) <= tolerance:
                        self._remember("lrclib", identifier, candidate, payload=item)
                    rank = lyrics.match_rank(candidate, aliases, tolerance)
                    if rank is not None:
                        matches.append((rank, identifier, item, candidate))
                lyrics.LOG.info("Lyric search: provider=LRCLIB candidates=%s accepted=%s", len(data), len(matches))
                for _, identifier, item, candidate in sorted(matches, key=lambda item: item[0]):
                    result = self._download(lyrics.LyricCandidate("lrclib", identifier, candidate, (), item))
                    if result:
                        return result
            except (lyrics.requests.RequestException, ValueError, TypeError, KeyError) as error:
                lyrics.LOG.debug("LRCLIB lyrics unavailable", exc_info=True)
                if getattr(getattr(error, "response", None), "status_code", None) == 429:
                    try:
                        seconds = max(1., float(error.response.headers.get("Retry-After", "60")))
                    except (TypeError, ValueError):
                        seconds = 60.
                    self.lrclib_retry_at = lyrics.time.monotonic() + seconds
                    break
        return None

    @staticmethod
    def _netease_record(item):
        records = item.get("artists", item.get("ar"))
        album = item.get("album", item.get("al"))
        if (not isinstance(records, list) or not 0 < len(records) <= 16 or not isinstance(album, dict)
                or not all(isinstance(artist, dict) and isinstance(artist.get("name"), str)
                           and artist["name"].strip() for artist in records)):
            return None, []
        return lyrics.Track(str(item.get("name") or ""), " & ".join(artist["name"] for artist in records),
                     str(album.get("name") or ""), finite(item.get("duration", item.get("dt"))) / 1000,
                     lyrics.catalog_names(item)), records

    @staticmethod
    def _align_album(apple, source):
        """A whole album's timing and multiple title anchors establish the recording, never a lone duration."""
        if not 6 <= len(apple) == len(source) <= 60:
            return None
        if len({item.get("id") for item in source if isinstance(item, dict)}) != len(source):
            return None
        pairs, anchors, precise = [], 0, 0
        for index, (original, item) in enumerate(zip(apple, source)):
            if not isinstance(item, dict) or type(item.get("id")) is not int or not 0 < item["id"] < 10 ** 15:
                return None
            candidate, records = lyrics.LyricsFinder._netease_record(item)
            expected = next((track for _, track in lyrics.LyricsFinder._apple_tracks(dict(results=[original]))), None)
            number = item.get("no")
            if (expected is None or candidate is None or candidate.duration <= 0 or expected.duration <= 0
                    or type(number) is not int or number not in (original.get("trackNumber"), index + 1)
                    or lyrics.recording_version(expected.title) != lyrics.recording_version(candidate.title)
                    or lyrics.recording_version(expected.album) & lyrics._album_versions != lyrics.recording_version(candidate.album) & lyrics._album_versions):
                return None
            difference = abs(expected.duration - candidate.duration)
            if difference > 1.5:
                return None
            precise += difference <= .5
            # An incomplete credit on another track must not discard the album; never learn that track's names.
            if (len(lyrics.artist_parts(candidate.artist)) == len(lyrics.artist_parts(expected.artist + " & " + lyrics.split_credit(expected.title)[1]))
                    and all(lyrics.LyricsFinder._artist_id("netease", record) is not None for record in records)
                    and len({record["id"] for record in records}) == len(records)):
                anchors += lyrics.metadata_rank(candidate, [expected], tolerance=1.5) is not None
                localized = lyrics.Track(lyrics.split_credit(candidate.title)[0], candidate.artist, candidate.album, candidate.duration,
                                  candidate.title_aliases)
                pairs.append((original, localized, records))
        if anchors < 2 or precise < max(6, len(apple) * .8):
            return None
        return pairs

    def _album_aliases(self, track, storefront, aliases):
        original = self.apple_records.get((track, storefront))
        if not original:
            return aliases
        album_id, identifier = original["collectionId"], original["trackId"]
        key = album_id, storefront
        pairs = self.album_cache.get(key)
        if pairs is None:
            payload = self._json("https://itunes.apple.com/lookup", id=album_id, country=storefront,
                                 entity="song", limit=200)
            records = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(records, list):
                return aliases
            apple = [row for row in records if isinstance(row, dict) and row.get("kind") == "song"
                     and row.get("collectionId") == album_id]
            if (not 6 <= len(apple) <= 60 or len({row.get("trackId") for row in apple}) != len(apple)
                    or any(row.get("trackCount") != len(apple) for row in apple)
                    or not any(row.get("trackId") == identifier for row in apple)):
                return aliases
            positions = [(row.get("discNumber"), row.get("trackNumber")) for row in apple]
            if (any(type(disc) is not int or type(number) is not int or min(disc, number) < 1
                    for disc, number in positions) or len(set(positions)) != len(positions)):
                return aliases
            apple.sort(key=lambda row: (row["discNumber"], row["trackNumber"]))
            # Guest tracks are useful cross-language anchors; search titles only, then verify the entire album.
            anchors = sorted(apple, key=lambda row: (not bool(lyrics.split_credit(row["trackName"])[1]),
                bool(lyrics.recording_version(row["trackName"])), -len(lyrics.split_credit(row["trackName"])[0])))
            album_ids = []
            for row in anchors[:2]:
                title = lyrics.split_credit(row["trackName"])[0]
                data = self._json("https://music.163.com/api/search/get", headers={"Referer": "https://music.163.com/"},
                                  s=title, type=1, limit=20)
                songs = data.get("result", {}).get("songs", []) if isinstance(data, dict) else []
                expected = next((t for _, t in self._apple_tracks(dict(results=[row]))), None)
                if not isinstance(songs, list) or expected is None:
                    continue
                for song in songs[:20]:
                    if not isinstance(song, dict):
                        continue
                    candidate, _ = self._netease_record(song)
                    album = song.get("album", song.get("al", {}))
                    source_id = album.get("id") if isinstance(album, dict) else None
                    if (candidate and lyrics.metadata_rank(candidate, [expected], tolerance=1.5) is not None
                            and type(source_id) is int and 0 < source_id < 10 ** 15 and source_id not in album_ids):
                        album_ids.append(source_id)
            album_ids.extend(key for key, _ in sorted(self.candidate_albums.items(), key=lambda item: item[1])
                             if key not in album_ids)
            verified = []
            for source_id in album_ids[:3]:
                try:
                    data = self._json(f"https://music.163.com/api/album/{source_id}", id=source_id,
                                      headers={"Referer": "https://music.163.com/"})
                    album = data.get("album") if isinstance(data, dict) and data.get("code") == 200 else None
                    if not isinstance(album, dict) or type(album.get("id")) is not int or album["id"] != source_id:
                        continue
                    songs = data.get("songs", album.get("songs"))
                    if not isinstance(songs, list):
                        continue
                    aligned = self._align_album(apple, songs)
                    if aligned:
                        verified.append(aligned)
                except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                    self.failures.add("Album identity")
            if not verified:
                return aliases
            signatures = {tuple(tuple(sorted(self._artist_id("netease", record) or 0 for record in records))
                                for _, _, records in alignment) for alignment in verified}
            if len(signatures) != 1:
                self.uncertain_found = True
                return aliases
            pairs = verified[0]
            if len(self.album_cache) >= 16:
                self.album_cache.pop(next(iter(self.album_cache)))
            self.album_cache[key] = pairs
            # Learn a solo primary artist only when one source identity is common to every album track.
            leads = {lyrics.normalize(row["artistName"]) for row, _, _ in pairs}
            common = set.intersection(*({self._artist_id("netease", record) for record in records}
                                        for _, _, records in pairs)) - {None}
            if len(leads) == len(common) == 1 and all(len(lyrics.artist_parts(row["artistName"])) == 1 for row, _, _ in pairs):
                identity = next(iter(common))
                names = {lyrics.normalize(record["name"]) for _, _, records in pairs for record in records
                         if self._artist_id("netease", record) == identity}
                if len(self.artist_cache) >= 256:
                    self.artist_cache.pop(next(iter(self.artist_cache)))
                self.artist_cache["netease", identity] = frozenset(names | leads) | self.artist_cache.get(("netease", identity), frozenset())
            lyrics.LOG.info("Album identity verified: apple=%s tracks=%s", album_id, len(pairs))
        translated = next((source for row, source, _ in pairs if row["trackId"] == identifier), None)
        if translated is not None and abs(translated.duration - track.duration) <= 1.5 and translated not in aliases:
            aliases = [*aliases, translated]
            if len(self.alias_cache) >= 64:
                self.alias_cache.pop(next(iter(self.alias_cache)))
            self.alias_cache[track, storefront] = aliases
        return aliases

    @staticmethod
    def _search_queries(aliases):
        queries = [lyrics._simplified.convert(f"{track.artist} {lyrics.split_credit(track.title)[0]}").strip() for track in aliases]
        titles = [lyrics._simplified.convert(lyrics.split_credit(track.title)[0]).strip() for track in aliases]
        return list(dict.fromkeys(queries[:3] + titles[:3]))

    @staticmethod
    def _artist_id(provider, record):
        identifier = record.get("id" if provider == "netease" else "mid")
        if provider == "netease":
            return identifier if type(identifier) is int and 0 < identifier < 10 ** 15 else None
        return identifier if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9]{1,64}", identifier) else None

    def _artist_profile(self, provider, record):
        self._check()
        identifier = self._artist_id(provider, record)
        if identifier is None:
            return None
        key = provider, identifier
        anchor = {lyrics.normalize(name) for name in (record["name"], *lyrics.bilingual_parts(record["name"]))}
        if key in self.artist_cache or key in self.artist_round_cache:
            names = self.artist_cache.get(key, self.artist_round_cache.get(key))
            if names & anchor:
                return names
        if self.profile_requests >= 6:
            self.failures.add("Artist profile budget")
            return None
        self.profile_requests += 1
        try:
            if provider == "netease":
                data = self._json(f"https://music.163.com/api/artist/{identifier}", headers={"Referer": "https://music.163.com/"})
                artist = data.get("artist") if isinstance(data, dict) and data.get("code") == 200 else None
                if not isinstance(artist, dict) or type(artist.get("id")) is not int or artist["id"] != identifier:
                    raise ValueError("Artist identity mismatch")
                values = [artist.get("name"), artist.get("trans")]
                for field in ("alias", "transNames"):
                    extra = artist.get(field, [])
                    if not isinstance(extra, list) or len(extra) > 32:
                        raise ValueError("Invalid artist aliases")
                    values.extend(extra)
            else:
                body = dict(comm=dict(ct="19", cv="1859", uin="0"), req=dict(method="GetSingerDetail",
                    module="music.musichallSinger.SingerInfoInter", param=dict(singer_mids=[identifier],
                    ex_singer=1, wiki_singer=1, group_singer=0, pic=0, photos=0)))
                data = self._json("https://u.y.qq.com/cgi-bin/musicu.fcg", headers={"Referer": "https://y.qq.com/"}, body=body)
                request = data.get("req") if isinstance(data, dict) and data.get("code") == 0 else None
                details = request.get("data") if isinstance(request, dict) and request.get("code") == 0 else None
                singers = details.get("singer_list") if isinstance(details, dict) else None
                if not isinstance(singers, list) or len(singers) != 1 or not isinstance(singers[0], dict):
                    raise ValueError("Invalid artist profile")
                artist, extra = singers[0].get("basic_info"), singers[0].get("ex_info", {})
                if not isinstance(artist, dict) or artist.get("singer_mid") != identifier or not isinstance(extra, dict):
                    raise ValueError("Artist identity mismatch")
                if record.get("id") is not None and (type(record["id"]) is not int
                        or type(artist.get("singer_id")) is not int or artist["singer_id"] != record["id"]):
                    raise ValueError("Artist numeric identity mismatch")
                values = [artist.get("name"), extra.get("foreign_name")]
            if not isinstance(artist.get("name"), str) or not artist["name"].strip():
                raise ValueError("Missing artist name")
            names = set()
            for value in values:
                if value is None or value == "":
                    continue
                if not isinstance(value, str) or len(value) > 128:
                    raise ValueError("Invalid artist name")
                names.update(lyrics.normalize(name) for name in (value, *lyrics.bilingual_parts(value)) if lyrics.normalize(name))
            if not names & anchor:
                raise ValueError("Artist name does not anchor to the search result")
            names = frozenset(names)
            self.artist_round_cache[key] = names
            if names - anchor:
                if len(self.artist_cache) >= 256:
                    self.artist_cache.pop(next(iter(self.artist_cache)))
                self.artist_cache[key] = names
            lyrics.LOG.info("Artist aliases verified: provider=%s artist_id=%s names=%s", provider, identifier, len(names))
            return names
        except (lyrics.requests.RequestException, ValueError, TypeError, KeyError) as error:
            self.failures.add(provider + " artist profile")
            lyrics.LOG.info("Artist profile unavailable: provider=%s error=%s", provider, type(error).__name__)
            return None

    def _source_matches(self, provider, matches, aliases):
        rosters = lyrics.recording_rosters(aliases)
        known = set().union(*(part for roster in rosters for part in roster))
        known_guests = set().union(*(part for alias in aliases for part in lyrics.artist_parts(lyrics.split_credit(alias.title)[1]))) or known
        weak_titles = set()
        for _, _, candidate, _ in matches:
            facts = lyrics.recording_evidence(candidate, aliases)
            if (not facts.conflict and not facts.title and facts.fragment and facts.album and facts.gap <= .5
                    and any(lyrics.same_artist_groups(lyrics.artist_parts(candidate.artist + " & " + lyrics.split_credit(candidate.title)[1]), roster)
                            for roster in rosters)):
                weak_titles.add(lyrics.title_name(candidate.title))
        # Verify and download lazily: a slow later profile must not discard an earlier valid song.
        ordered = sorted(matches, key=lambda item: (lyrics.match_rank(item[2], aliases) is None,
            not any(lyrics.same_artist_groups(lyrics.artist_parts(item[2].artist + " & " + lyrics.split_credit(item[2].title)[1]), roster)
                    for roster in rosters), item[0]))
        for rank, identifier, candidate, records in ordered[:6]:
            self._check()
            facts = lyrics.recording_evidence(candidate, aliases)
            if facts.conflict or not (facts.title or facts.fragment and facts.album and facts.gap <= .5):
                continue
            if facts.gap > 1.5:
                self.uncertain_found = True
                continue
            if not facts.title and len(weak_titles) > 1:
                self.uncertain_found = True
                continue
            self.uncertain_found |= lyrics.match_rank(candidate, aliases) is None
            groups, identities = [], []
            for record in records:
                identity = self._artist_id(provider, record)
                names = {lyrics.normalize(name) for value in lyrics.catalog_names(record)
                         for name in (value, *lyrics.bilingual_parts(value)) if lyrics.normalize(name)}
                if identity is not None and identity in identities:
                    groups[identities.index(identity)].update(names)
                else:
                    identities.append(identity)
                    groups.append(names)
            if any(left & right for index, left in enumerate(groups) for right in groups[index + 1:]):
                continue
            if len(identities) == len(records) and lyrics.match_rank(candidate, aliases) is not None:
                yield rank, identifier, candidate
                continue
            # Only featured credits may carry "of <group>"; primary artist names stay intact.
            guests = lyrics.artist_parts(lyrics.split_credit(candidate.title)[1], affiliations=True)
            if (not rosters or len(groups) > len(rosters[0])
                    or len(groups) + len(guests) < len(rosters[0]) or len(groups) > 16):
                continue
            unresolved_guests = any(not any(part & names for names in groups) for part in guests)
            for index, identity in enumerate(identities):
                needs_credit_alias = unresolved_guests and bool(groups[index] & known_guests)
                if identity is None or (groups[index] & known and not needs_credit_alias):
                    continue
                record = next(record for record in records if self._artist_id(provider, record) == identity)
                names = self._artist_profile(provider, record)
                if names:
                    groups[index].update(names)
            groups.extend(part for part in guests if not any(part & names for names in groups))
            if any(lyrics.same_artist_groups(groups, roster) for roster in rosters):
                yield rank, identifier, candidate
            else:
                self.uncertain_found = True

    def _netease(self, aliases, tolerance=5, *, keyword=None):
        headers = {"Referer": "https://music.163.com/"}
        valid_query = False
        rejected_query = False
        for query in ([keyword] if keyword is not None else self._search_queries(aliases)):
            try:
                data = self._json("https://music.163.com/api/search/get", headers=headers, s=query, type=1, limit=20)
                result = data.get("result") if isinstance(data, dict) else None
                if not isinstance(data, dict) or data.get("code") != 200 or not isinstance(result, dict):
                    rejected_query = True
                    lyrics.LOG.info("Lyric service unavailable: provider=NetEase code=%s", data.get("code") if isinstance(data, dict) else None)
                    if isinstance(data, dict) and data.get("code") in (301, -462):
                        self.failures.add("网易云音乐")
                        return None
                    continue
                songs = result.get("songs", [])
                if not isinstance(songs, list):
                    rejected_query = True
                    continue
                valid_query = True
                self.reachable = True
                matches = []
                for item in songs[:50]:
                    if not isinstance(item, dict):
                        continue
                    candidate, records = self._netease_record(item)
                    if candidate is None:
                        continue
                    identifier = item.get("id")
                    identifier_valid = type(identifier) is int and 0 < identifier < 10 ** 15
                    if keyword is not None:
                        if identifier_valid:
                            self._remember("netease", identifier, candidate, manual=True)
                        continue
                    album = item.get("album", item.get("al", {}))
                    album_id = album.get("id")
                    difference = min(abs(candidate.duration - alias.duration) for alias in aliases)
                    if (type(album_id) is int and 0 < album_id < 10 ** 15 and difference <= 1.5
                            and (album_id in self.candidate_albums or len(self.candidate_albums) < 12)):
                        self.candidate_albums[album_id] = min(difference, self.candidate_albums.get(album_id, difference))
                    rank = lyrics.metadata_rank(candidate, aliases, tolerance)
                    if difference <= tolerance and identifier_valid:
                        self._remember("netease", identifier, candidate, records, item)
                        matches.append((rank if rank is not None else (True, difference), identifier, candidate, records))
                lyrics.LOG.info("Lyric search: provider=NetEase candidates=%s recordings=%s", len(songs), len(matches))
                for _, identifier, candidate in islice(self._source_matches("netease", matches, aliases), 2):
                    result = self._download(lyrics.LyricCandidate("netease", identifier, candidate, (), {}))
                    if result:
                        return result
            except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                self.failures.add("网易云音乐")
        if rejected_query and not valid_query:
            self.failures.add("网易云音乐")
        return None

    def _qq(self, aliases, tolerance=5, *, keyword=None):
        headers = {"Referer": "https://y.qq.com/"}
        valid_query = False
        rejected_query = False
        for query in ([keyword] if keyword is not None else self._search_queries(aliases)):
            try:
                body = dict(comm=dict(ct="19", cv="1859", uin="0"), req=dict(method="DoSearchForQQMusicDesktop",
                    module="music.search.SearchCgiService", param=dict(grp=1, num_per_page=20, page_num=1, query=query, search_type=0)))
                data = self._json("https://u.y.qq.com/cgi-bin/musicu.fcg", headers=headers, body=body)
                request = data.get("req") if isinstance(data, dict) else None
                if not isinstance(data, dict) or data.get("code") != 0 or not isinstance(request, dict) or request.get("code") != 0:
                    rejected_query = True
                    lyrics.LOG.info("Lyric service unavailable: provider=QQMusic code=%s", request.get("code") if isinstance(request, dict) else None)
                    continue
                container = request
                for key in ("data", "body", "song"):
                    container = container.get(key) if isinstance(container, dict) else None
                songs = container.get("list") if isinstance(container, dict) else None
                if not isinstance(songs, list):
                    rejected_query = True
                    continue
                valid_query = True
                self.reachable = True
                matches = []
                for item in songs[:50]:
                    if not isinstance(item, dict) or not isinstance(item.get("singer"), list):
                        continue
                    names = [artist.get("name") for artist in item["singer"] if isinstance(artist, dict)]
                    album = item.get("album")
                    if (not names or len(names) != len(item["singer"])
                            or not all(isinstance(name, str) and name for name in names) or not isinstance(album, dict)):
                        continue
                    candidate = lyrics.Track(str(item.get("title") or item.get("name") or ""), " & ".join(names), str(album.get("name") or ""),
                                      finite(item.get("interval")), lyrics.catalog_names(item))
                    mid = item.get("mid")
                    identifier_valid = isinstance(mid, str) and re.fullmatch(r"[A-Za-z0-9]{1,64}", mid)
                    if keyword is not None:
                        if identifier_valid:
                            self._remember("qq", mid, candidate, manual=True)
                        continue
                    rank = lyrics.metadata_rank(candidate, aliases, tolerance)
                    difference = min(abs(candidate.duration - alias.duration) for alias in aliases)
                    if difference <= tolerance and identifier_valid:
                        self._remember("qq", mid, candidate, item["singer"], item)
                        matches.append((rank if rank is not None else (True, difference), mid, candidate, item["singer"]))
                lyrics.LOG.info("Lyric search: provider=QQMusic candidates=%s recordings=%s", len(songs), len(matches))
                for _, mid, candidate in islice(self._source_matches("qq", matches, aliases), 2):
                    result = self._download(lyrics.LyricCandidate("qq", mid, candidate, (), {}))
                    if result:
                        return result
            except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                self.failures.add("QQ音乐")
        if rejected_query and not valid_query:
            self.failures.add("QQ音乐")
        return None
