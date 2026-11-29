import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock
import zlib

import requests

from moonlyrics.lyrics import (
    CandidateChoice, LyricsFinder, LyricWord, Track, decode_krc, parse_krc, parse_lrc, parse_yrc,
)
from moonlyrics.styles import DEFAULTS


LRC = "[00:01.00]臺灣\n[00:04.00]還有月光"
YRC = "[1000,1400](1000,800,0)臺(1900,500,0)灣\n[4000,1000](4000,1000,0)還有月光"
KRC = "[offset:200]\n[1000,1400]<0,800,0>臺<900,500,0>灣\n[4000,1000]<0,1000,0>還有月光"
KEY = b"@Gaw^2tGQ61-\xce\xd2ni"


def encode_krc(text):
    compressed = zlib.compress(text.encode("utf-8"))
    return b"krc1" + bytes(value ^ KEY[index % 16] for index, value in enumerate(compressed))


class WordParserTests(unittest.TestCase):
    def test_enhanced_lrc_preserves_text_offsets_repeats_and_cues(self):
        lines = parse_lrc("[offset:+500]\n[00:00.20][00:07.00]<00:00.250>遠 <00:01.500>飛\n[00:03.50]普通")
        self.assertEqual([(line.time, line.text) for line in lines], [(0., "远 飞"), (3., "普通"), (6.5, "远 飞")])
        self.assertEqual(lines[0].words, (LyricWord(0., 1., "远 "), LyricWord(1., 3., "飞")))
        self.assertEqual(lines[1].words, ())
        self.assertAlmostEqual(lines[2].words[0].start, 6.55)
        self.assertAlmostEqual(lines[2].words[-1].end, 8.55)
        line = parse_lrc("[00:01]<00:01>飛<00:02>\n[00:03]結束")[0]
        self.assertEqual(line.words, (LyricWord(1., 2., "飞"),))

    def test_yrc_skips_metadata_and_malformed_rows_and_checks_bounds(self):
        lines = parse_yrc('{"t":0,"c":[{"tx":"Meta"}]}\n[4,5]oops\n[99999999,2](0,1,0)Bad\n' + YRC)
        self.assertEqual([line.text for line in lines], ["台湾", "还有月光"])
        self.assertEqual(lines[0].words, (LyricWord(1., 1.8, "台"), LyricWord(1.9, 2.4, "湾")))
        self.assertEqual(parse_yrc(YRC + "字" * 340_000), ())
        self.assertEqual(parse_yrc(YRC + "\nignored" * 8000), ())
        self.assertEqual(parse_yrc("[0,3](28800000,1,0)Over"), ())

    def test_krc_decodes_xor_and_zlib_and_enforces_output_bound(self):
        encoded = encode_krc(KRC)
        self.assertEqual(decode_krc(encoded), KRC)
        self.assertEqual(parse_krc(encoded), parse_krc(KRC))
        self.assertEqual(parse_krc(encoded)[0].words, (LyricWord(.8, 1.6, "台"), LyricWord(1.7, 2.2, "湾")))
        for invalid in (b"", b"lrc1" + encoded[4:], encoded[:-1], encoded + b"x", encode_krc("x" * 2_000_001)):
            self.assertEqual(decode_krc(invalid), "")


class WordProviderTests(unittest.TestCase):
    def setUp(self):
        self.finder = LyricsFinder()
        self.addCleanup(self.finder.close)
        self.track = Track("Moon", "Singer", duration=100)
        self.order = DEFAULTS["lyric_source_order"]

    def apply(self, provider, payload=()):
        choice = CandidateChoice(provider, provider, "1", self.track.title, self.track.artist, "", 100, "search_result", payload)
        return self.finder.apply_candidate(self.track, "cn", self.order, choice)[0]

    def test_netease_prefers_word_timing_and_falls_back_to_lrc(self):
        for raw in (YRC, YRC.splitlines()[0], "invalid", None):
            with self.subTest(yrc=raw):
                self.finder._json = Mock(return_value=dict(code=200, yrc=dict(lyric=raw), lrc=dict(lyric=LRC)))
                result = self.apply("netease")
                self.assertEqual(result.lines[0].text, "台湾")
                self.assertEqual(bool(result.lines[0].words), raw == YRC)
                self.assertEqual(self.finder._json.call_args.kwargs["yv"], -1)
        self.finder._json = Mock(return_value=dict(code=200, yrc=dict(lyric=YRC)))
        self.assertTrue(self.apply("netease").lines[0].words)

    def test_kugou_prefers_krc_and_recognizes_lrc_in_krc_response(self):
        for data in (encode_krc(KRC), LRC.encode("utf-8")):
            self.finder._json = Mock(return_value=dict(content=base64.b64encode(data)))
            result = self.apply("kugou", (("accesskey", "key"),))
            self.assertEqual(bool(result.lines[0].words), data.startswith(b"krc1"))
            self.finder._json.assert_called_once()
            self.assertEqual(self.finder._json.call_args.kwargs["fmt"], "krc")

    def test_kugou_bad_and_missing_krc_fall_back_without_provider_failure(self):
        for bad in (b"bad header", b"krc1broken", encode_krc(KRC.rsplit("\n", 1)[0]), None):
            with self.subTest(krc=bad):
                def response(url, *, fmt, **params):
                    if fmt == "krc" and bad is None:
                        self.finder.failures.add(url)
                        raise requests.HTTPError("KRC unavailable")
                    return dict(content=base64.b64encode(bad if fmt == "krc" else LRC.encode("utf-8")))
                self.finder._json = Mock(side_effect=response)
                self.assertEqual(self.apply("kugou", (("accesskey", "key"),)).lines, parse_lrc(LRC))
                self.assertEqual([call.kwargs["fmt"] for call in self.finder._json.call_args_list], ["krc", "lrc"])
                self.assertEqual(self.finder.failures, set())


class WordCacheTests(unittest.TestCase):
    def test_dense_word_timing_persists_when_serialized_cache_is_larger_than_input(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = LyricsFinder(directory), LyricsFinder(directory)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            path = Path(directory) / "moon.krc"
            text = "\n".join(f"[{index * 2000},2000]" + "<999,8,0>月" * 1200 for index in range(100))
            path.write_bytes(encode_krc(text))
            track, order = Track("Moon", "Singer", duration=240), DEFAULTS["lyric_source_order"]
            document, _ = first.import_local_lyrics(track, "cn", order, path)
            self.assertEqual(len(document.lines[0].words), 1200)
            self.assertGreater(first.cache_path.stat().st_size, 1_000_000)
            self.assertEqual(second.find(track, "cn")[0], document)

    def test_local_word_timing_round_trips_and_rejects_invalid_values(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = LyricsFinder(directory), LyricsFinder(directory)
            self.addCleanup(first.close)
            self.addCleanup(second.close)
            path = Path(directory) / "moon.yrc"
            path.write_text(YRC, encoding="utf-8")
            track, order = Track("Moon", "Singer", duration=100), DEFAULTS["lyric_source_order"]
            document, _ = first.import_local_lyrics(track, "cn", order, path)
            self.assertEqual(document.source, "本地歌词")
            self.assertEqual(second.find(track, "cn")[0], document)
            with closing(sqlite3.connect(first.cache_path)) as db:
                record = json.loads(db.execute("SELECT data FROM lyrics").fetchone()[0])
                self.assertEqual(record["selected"]["proof"], "local_import")
                for invalid in (float("inf"), float("nan"), -1, True, 28801, "1"):
                    record["lines"][0][2][0][0] = invalid
                    with db:
                        db.execute("UPDATE lyrics SET data=?", (json.dumps(record),))
                    self.assertIsNone(second._cached_lyrics(track, "cn", order))
