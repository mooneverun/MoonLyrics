from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import Mock

from moonlyrics.lyrics import LyricsFinder, LyricLine, SearchCancelled, Track
from moonlyrics.styles import DEFAULTS


LRC = "[00:01.00]臺灣\n[00:04.00]還有月光"


class ManualFinderTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.finder = LyricsFinder(self.temp.name)
        self.addCleanup(self.finder.close)
        self.track = Track("Moon", "Luna", "Original", 120)
        self.order = DEFAULTS["lyric_source_order"]

    def test_raw_query_searches_all_sources_in_priority_order_without_downloading(self):
        keyword = "別名 Moon (Live)"
        hit = dict(id=1, trackName="Unrelated", artistName="Someone", albumName="Album", duration=800, syncedLyrics=LRC)

        def response(url, **params):
            if "lrclib" in url:
                self.assertEqual(params["q"], keyword)
                return [hit, hit, *[dict(hit, id=i) for i in range(2, 30)]]
            if "netease" in url or "163.com" in url:
                self.assertEqual(params["s"], keyword)
                return dict(code=200, result=dict(songs=[dict(id=2, name="NetEase", duration=123000,
                            artists=[dict(name="Singer")], album=dict(name="Album"))]))
            if "kugou" in url:
                self.assertEqual(params["keyword"], keyword)
                return dict(status=200, candidates=[dict(id="3", song="Kugou", singer="Singer", accesskey="token")])
            self.assertEqual(params["body"]["req"]["param"]["query"], keyword)
            return dict(code=0, req=dict(code=0, data=dict(body=dict(song=dict(list=[
                dict(mid="QQ1", title="QQ", interval=3, singer=[dict(name="Singer")], album=dict(name="Album"))])))))

        self.finder._json = Mock(side_effect=response)
        self.finder._download = Mock()
        choices = self.finder.search_manual(f" {keyword} ", ("qq", "kugou", "netease"))
        self.assertEqual([choice.provider for choice in choices[:3]], ["qq", "kugou", "netease"])
        self.assertEqual([choice.identifier for choice in choices[3:]], list(range(1, 11)))
        self.assertEqual(choices[3].title, "Unrelated")
        self.assertTrue(all(choice.reason == "search_result" for choice in choices))
        self.assertEqual(self.finder._json.call_count, 4)
        self.finder._download.assert_not_called()
        self.assertEqual(self.finder.search_manual("  "), [])
        with self.assertRaises(SearchCancelled):
            self.finder.search_manual(keyword, cancelled=lambda: True)

    def test_auto_choices_rank_selected_first_and_manual_apply_persists(self):
        alternate = dict(id=1, trackName="Moon", artistName="Cover", albumName="Different", duration=119, syncedLyrics=LRC)
        match = dict(id=2, trackName="Moon", artistName="Luna", albumName="Original", duration=120,
                     syncedLyrics="[00:01.00]<00:01.00>首<00:02.00>选\n[00:04.00]结束")
        self.finder._json = Mock(return_value=[alternate, match, dict(alternate, id=3, trackName="Different", duration=118)])
        order = ("lrclib", "netease", "kugou")
        auto, _ = self.finder.find(self.track, "cn", source_order=order)
        choices = self.finder.last_choices
        self.assertEqual([choice.identifier for choice in choices], [2, 1, 3])
        self.assertEqual(choices[0].reason, "selected")
        self.assertEqual(auto.lines[0], LyricLine(1, "首选"))
        selected, _ = self.finder.apply_candidate(self.track, "cn", order, choices[1])
        self.assertEqual(selected.artist, "Cover")
        self.assertEqual(self.finder.find(self.track, "cn", source_order=order)[0], selected)
        second = LyricsFinder(self.temp.name)
        self.addCleanup(second.close)
        self.assertEqual(second.find(self.track, "cn", source_order=order)[0], selected)
        self.assertEqual(second.diagnostics["requests"], 0)
        with closing(sqlite3.connect(second.cache_path)) as db:
            record = json.loads(db.execute("SELECT data FROM lyrics").fetchone()[0])
            self.assertEqual(record["selected"]["proof"], "manual_selection")

    def test_local_import_accepts_supported_encodings_and_rejects_invalid_files(self):
        folder = Path(self.temp.name)
        for extension, raw in ((".lrc", LRC.encode("utf-8")), (".lrc", LRC.encode("utf-8-sig")),
                               (".LRC", LRC.encode("gb18030"))):
            with self.subTest(extension=extension):
                path = folder / ("moon" + extension)
                path.write_bytes(raw)
                document, _ = self.finder.import_local_lyrics(self.track, "cn", self.order, path)
                self.assertEqual((document.source, document.title, document.artist), ("本地歌词", "Moon", "Luna"))
                self.assertEqual(document.lines, (LyricLine(1, "台湾"), LyricLine(4, "还有月光")))
                second = LyricsFinder(self.temp.name)
                self.addCleanup(second.close)
                self.assertEqual(second.find(self.track, "cn", source_order=self.order)[0], document)
                self.assertEqual(second.diagnostics["requests"], 0)
        for name, raw in (("plain.lrc", b"un-timed"), ("bad.lrc", b"\xff"),
                          ("large.lrc", b"x" * 1_000_001), ("wrong.txt", LRC.encode())):
            path = folder / name
            path.write_bytes(raw)
            self.assertIsNone(self.finder.import_local_lyrics(self.track, "cn", self.order, path)[0])
        self.assertIsNone(self.finder.import_local_lyrics(self.track, "cn", self.order, folder / "missing.lrc")[0])
        self.assertEqual(self.finder.find(self.track, "cn", source_order=self.order)[0], document)
