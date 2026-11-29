"""Coordinate staged lyric searches and report the selected match."""

import json
from pathlib import Path

from .. import lyrics
from ..styles import LYRIC_SOURCES, normalized_source_order
from .cache import _LyricsCache
from .parser import MAX_INPUT, MAX_TIME
from .providers import PROVIDER_LABELS, _LyricProviders


class LyricsFinder(_LyricsCache, _LyricProviders):
    def __init__(self, cache_dir=None):
        self.session = lyrics.requests.Session()
        self.session.headers["User-Agent"] = "MoonLyrics/0.1 (https://github.com/mooneverun/MoonLyrics)"
        self.cache = {}
        self.cache_path = Path(cache_dir) / "lyrics.sqlite3" if cache_dir is not None else None
        self.alias_cache = {}
        self.artist_cache = {}
        self.artist_round_cache = {}
        self.profile_requests = 0
        self.stage_deadline = None
        self.failures = set()
        self.apple_records = {}
        self.album_cache = {}
        self.candidate_albums = {}
        self.round_cache = {}
        self.plain_found = self.uncertain_found = False
        self.lrclib_next = 0.
        self.lrclib_retry_at = 0.
        self.candidates = {}
        self.cover_cache = {}
        self.artist_albums = {}
        self.current_track = None
        self.current_storefront = "tr"
        self.retryable = True
        self.diagnostics = {}
        self.attempted_lyrics = set()
        self.request_count = 0
        self.selected_candidate = None
        self.last_choices = []
        self.lookup_key = None
        self.lookup_started = 0.
        self.endpoint_retry_at = {}

    def close(self):
        self.session.close()

    def _check(self):
        if self.cancelled():
            raise lyrics.SearchCancelled()
        now = lyrics.time.monotonic()
        if now >= self.deadline:
            raise TimeoutError("歌词匹配超时，可以重新尝试")
        if self.stage_deadline is not None and now >= self.stage_deadline:
            raise lyrics.StageExpired()

    def _run_stage(self, operation, *args, budget=4., **kwargs):
        previous = self.stage_deadline
        self.stage_deadline = min(self.deadline, lyrics.time.monotonic() + budget)
        try:
            self._check()
            result = operation(*args, **kwargs)
            if result is not None:
                self.stage_deadline = previous
            self._check()
            return result
        except lyrics.StageExpired:
            name = getattr(operation, "__name__", type(operation).__name__)
            self.failures.add(name)
            lyrics.LOG.info("Lyric stage timed out: stage=%s; continuing with other sources", name)
            return None
        finally:
            self.stage_deadline = previous

    def _search_sources(self, aliases, providers, tolerance=5, reserve=0.):
        for index, provider in enumerate(providers):
            remaining = self.deadline - lyrics.time.monotonic() - reserve
            budget = min(4., max(.1, remaining / (len(providers) - index)))
            found = self._run_stage(provider, aliases, tolerance=tolerance, budget=budget)
            if found:
                return found
        return None

    @staticmethod
    def _choice(candidate, reason):
        track = candidate.track
        fields = {"kugou": ("accesskey",), "lrclib": ("syncedLyrics", "plainLyrics")}
        payload = tuple((key, value) for key in fields.get(candidate.provider, ())
                        if isinstance(value := candidate.payload.get(key), str) and len(value) <= MAX_INPUT)
        duration = track.duration if 0 < track.duration <= MAX_TIME else 0.
        return lyrics.CandidateChoice(candidate.provider, PROVIDER_LABELS[candidate.provider], candidate.identifier,
                                      track.title[:1024], track.artist[:1024], track.album[:1024], duration, reason, payload)

    def _start_manual(self, cancelled):
        self.cancelled, self.deadline = cancelled, lyrics.time.monotonic() + 25
        self.lookup_key = None
        self.round_cache.clear()
        self.attempted_lyrics.clear()
        self.candidates.clear()
        self.failures.clear()
        self.last_choices = []
        self.selected_candidate = None
        self.reachable = self.plain_found = False
        self.request_count = 0
        self._check()

    def search_manual(self, keyword, source_order=None, cancelled=lambda: False):
        self._start_manual(cancelled)
        keyword = keyword.strip()
        if not keyword or len(keyword) > 256:
            return []
        order = normalized_source_order(source_order)
        for provider in (*order, *(source for source in LYRIC_SOURCES if source not in order)):
            self._run_stage(getattr(self, "_" + provider), (), keyword=keyword, budget=4.)
        self.last_choices = [self._choice(item, "search_result") for item in self.candidates.values()]
        return self.last_choices.copy()

    def _save_manual(self, track, storefront, source_order, document, selected):
        order = normalized_source_order(source_order)
        key = track, storefront, order
        if key not in self.cache and len(self.cache) >= 64:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = document
        self._cache_lyrics(track, storefront, order, document, selected)

    def apply_candidate(self, track, storefront, source_order, choice, cancelled=lambda: False):
        self._start_manual(cancelled)
        selected_track = lyrics.Track(choice.title, choice.artist, choice.album, track.duration or choice.duration)
        candidate = lyrics.LyricCandidate(choice.provider, choice.identifier, selected_track, (), dict(choice.payload),
                                         proof="manual_selection")
        document = self._run_stage(self._download, candidate, budget=8.)
        self._check()
        if document is None:
            return None, "无法取得所选候选的同步歌词"
        selected = dict(source=choice.provider, identifier=choice.identifier, title=choice.title, artist=choice.artist,
                        album=choice.album, duration=choice.duration, proof=candidate.proof)
        self._save_manual(track, storefront, source_order, document, selected)
        return document, "已应用所选歌词"

    def import_local_lyrics(self, track, storefront, source_order, file_path, cancelled=lambda: False):
        if cancelled():
            raise lyrics.SearchCancelled()
        path = Path(file_path)
        parsers = {".lrc": lyrics.parse_synced_lrc, ".yrc": lyrics.parse_synced_yrc, ".krc": lyrics.parse_synced_krc}
        parser = parsers.get(path.suffix.lower())
        if parser is None:
            return None, "请选择 LRC、YRC 或 KRC 文件"
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_INPUT + 1)
            if len(raw) > MAX_INPUT:
                return None, "歌词文件超过 1 MB"
            if path.suffix.lower() == ".krc" and raw.startswith(b"krc1"):
                data = raw
            else:
                try:
                    data = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    data = raw.decode("gb18030")
        except (OSError, ValueError):
            return None, "无法读取歌词文件"
        lines = parser(data, track.duration)
        if cancelled():
            raise lyrics.SearchCancelled()
        if not lines:
            return None, "文件中没有可用的同步歌词"
        document = lyrics.Lyrics(lines, "本地歌词", track.title, track.artist)
        self._save_manual(track, storefront, source_order, document, dict(source="local", proof="local_import"))
        return document, "已导入本地歌词"

    def find(self, track, storefront="tr", cancelled=lambda: False, force=False, source_order=None):
        started = lyrics.time.monotonic()
        resume = (not force and self.lookup_key == (track, storefront) and self.retryable
                  and started - self.lookup_started < 90)
        if not resume:
            self.round_cache.clear()
            self.lookup_started = started
        self.lookup_key = track, storefront
        self.cancelled, self.deadline, self.reachable = cancelled, started + 30, False
        self.current_track, self.current_storefront = track, storefront
        self.candidates.clear()
        self.attempted_lyrics.clear()
        self.request_count = 0
        self.selected_candidate = None
        self.last_choices = []
        self.retryable = True
        self.failures = set()
        self.candidate_albums.clear()
        self.plain_found = self.uncertain_found = False
        self.profile_requests = 0
        self.artist_round_cache.clear()
        self._check()
        order = normalized_source_order(source_order)
        key = track, storefront, order
        alias_key = track, storefront
        aliases = self.alias_cache.get(alias_key, [track])
        def finish(document, message, outcome):
            self.retryable = document is None and bool(self.failures)
            decisions = []
            choices = []
            chosen = self.selected_candidate
            candidates = dict(self.candidates)
            if chosen:
                candidates[chosen.provider, chosen.identifier] = chosen
            for item in candidates.values():
                facts = lyrics.recording_evidence(item.track, aliases)
                reason = ("recording_conflict" if facts.conflict else "title_unverified" if not facts.title and not facts.fragment
                          else "duration_unverified" if facts.gap > 1.5
                          else "no_timed_lyrics" if (item.provider, item.identifier) in self.attempted_lyrics
                          else "credits_or_release_unverified")
                if item is chosen:
                    reason = "selected"
                if (item.provider, item.identifier) in self.candidates:
                    decisions.append(dict(source=item.provider, title=item.track.title, artist=item.track.artist, reason=reason))
                rank = (item is not chosen, not facts.title, not facts.fragment, facts.gap)
                choices.append((rank, self._choice(item, reason)))
            self.last_choices = [choice for _, choice in sorted(choices, key=lambda entry: entry[0])[:40]]
            selected = (dict(source=chosen.provider, identifier=chosen.identifier, title=chosen.track.title,
                             artist=chosen.track.artist, album=chosen.track.album, duration=chosen.track.duration,
                             proof=chosen.proof or ("verified_title_full_credits_duration" if lyrics.recording_evidence(chosen.track, aliases).title
                                                   else "bilingual_fragment_album_full_credits_precise_duration")) if chosen else None)
            self.diagnostics = dict(outcome=outcome, selected=selected, requests=self.request_count, candidates=len(self.candidates),
                                    elapsed=round(lyrics.time.monotonic() - started, 3), retryable=self.retryable,
                                    incomplete=sorted(self.failures), decisions=decisions)
            lyrics.LOG.info("Lyric decision: %s", json.dumps(self.diagnostics, ensure_ascii=False))
            return document, message
        if not force and key in self.cache:
            cached = self.cache[key]
            return finish(cached, f"已匹配 · {cached.source} · {len(cached.lines)} 行（缓存）", "cached")
        if not force:
            cached = self._cached_lyrics(track, storefront, order)
            self._check()
            if cached is not None:
                if len(self.cache) >= 64:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = cached
                return finish(cached, f"已匹配 · {cached.source} · {len(cached.lines)} 行（缓存）", "disk_cached")
        if force:
            self.alias_cache.pop(alias_key, None)
            self.artist_cache.clear()
        self.cache.pop(key, None)
        try:
            self._check()
            base_aliases = [track]
            aliases = self.alias_cache.get(alias_key, base_aliases)
            providers = tuple(getattr(self, "_" + source) for source in order)
            result = self._run_stage(providers[0], aliases, budget=3.)
            if result is None:
                aliases = self._run_stage(self._aliases, track, storefront, budget=3.) or self.alias_cache.get(alias_key, aliases)
                result = self._run_stage(self._resolve_candidates, aliases, order, budget=2.)
                if result is None:
                    result = self._search_sources(aliases, providers if aliases != base_aliases else providers[1:], reserve=12.)
            if result is None:
                expanded = (self._run_stage(self._album_aliases, track, storefront, aliases, budget=5.) or aliases) if "netease" in order else aliases
                if expanded != aliases:
                    aliases = expanded
                    result = self._run_stage(self._resolve_candidates, aliases, order, budget=2.)
                    if result is None:
                        result = self._search_sources(aliases, providers, reserve=5.)
            if result is None:
                plausible = any(not lyrics.recording_evidence(item.track, aliases).conflict
                                and lyrics.recording_evidence(item.track, aliases).fragment
                                and lyrics.recording_evidence(item.track, aliases).album for item in self.candidates.values())
                if plausible and alias_key not in self.apple_records:
                    try:
                        self._run_stage(self._artist_catalog, track, storefront, budget=4.)
                    except (lyrics.requests.RequestException, ValueError, TypeError, KeyError):
                        self.failures.add("Apple artist catalog")
                result = self._run_stage(self._resolve_candidates, aliases, order, deep=True, budget=5.)
            if result is None:
                expanded = (self._run_stage(self._catalog_aliases, aliases, budget=2.) or aliases) if "kugou" in order else aliases
                if expanded != aliases:
                    result = self._search_sources(expanded, providers, tolerance=2)
                    if result is not None:
                        self.alias_cache[alias_key] = expanded
            self._check()
            if result:
                if len(self.cache) >= 64:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = result
                reply = finish(result, f"已匹配 · {result.source} · {len(result.lines)} 行", "matched")
                self._cache_lyrics(track, storefront, order, result, self.diagnostics["selected"])
                return reply
            if self.failures:
                return finish(None, "部分曲目或歌词查询暂未完成，可重新匹配", "incomplete")
            if self.plain_found:
                return finish(None, "已找到歌词，但没有时间轴，无法同步滚动", "untimed")
            if self.uncertain_found:
                return finish(None, "候选歌手署名或发行版本尚未核实，未自动采用", "unverified")
            return finish(None, "未找到可靠的同步歌词" if self.reachable else "歌词服务暂时不可用，可点击重新匹配", "not_found")
        except TimeoutError as exc:
            self.failures.add("Search timeout")
            return finish(None, str(exc), "incomplete")


def lyrics_probe(values, report_path, album="", cache_dir=None):
    import json
    from pathlib import Path
    finder = lyrics.LyricsFinder(cache_dir=cache_dir)
    try:
        track = lyrics.Track(values[0], values[1], album, duration=float(values[2]))
        result, message = finder.find(track)
        report = dict(ok=result is not None, version=lyrics.__version__, message=message, source=result.source if result else None,
                      title=result.title if result else None, artist=result.artist if result else None,
                      lines=len(result.lines) if result else 0,
                      first_time=result.lines[0].time if result else None,
                      last_time=result.lines[-1].time if result else None, diagnostics=finder.diagnostics)
        if report_path:
            Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=True), flush=True)
        return 0 if result else 1
    finally:
        finder.close()
