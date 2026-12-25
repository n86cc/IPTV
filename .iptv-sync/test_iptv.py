"""Offline regression tests. All writes go to temporary directories."""
import datetime as dt
import gzip
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast
from unittest.mock import patch

import build_guide as guide
import sync

if TYPE_CHECKING:
    from typing import override
else:
    from sync import override


def entry(tid: str, group: str, url: str):
    return f'#EXTINF:-1 tvg-id="{tid}" group-title="{group}",Test\n{url}\n'


HEADER = "#EXTM3U\n"
URL = "https://example.org/live.m3u8"


class Response(io.BytesIO):
    status: int = 200
    headers: ClassVar[dict[str, str]] = {"ETag": '"abc"'}


class SyncTests(unittest.TestCase):
    def test_category_projection_and_manual_edits(self):
        cfg = sync.TARGETS["iptv-org-index-all.m3u"]
        base = sync.units_from_upstream(HEADER + entry("a", "Kids;Music", URL), True)[1]
        upstream = [base[0].copy()]
        upstream[0]["groups"] = ("News", "Music")
        for group, expected, manual in [("Kids", ("News", "Music"), 0), ("Custom", ("Custom",), 1)]:
            cur = sync.units_from_target(HEADER + entry("a", group, URL), True)[1]
            records, stats, changes = sync.merge(cfg, cur, base, upstream, False)
            published = records[0]["pub"]
            assert published is not None
            self.assertEqual(published["groups"], expected)
            self.assertEqual(stats["kept_manual"], manual)
            if manual:
                change = changes["manual"][0]
                assert isinstance(change, dict)
                self.assertEqual(change["fields"], ["groups"])
        records, stats, _ = sync.merge(cfg, base, base, upstream, False)
        self.assertEqual(records[0]["pub"], upstream[0])
        self.assertEqual(stats["kept_manual"], 0)

    def test_sport_duplicates(self):
        a = entry("a", "Sports", URL)
        b = entry("b", "Sports", URL + "2")
        result, info = sync.union_category(HEADER + a + a, HEADER + a + b + b, "Sports")
        self.assertEqual(result, HEADER + a + b)
        self.assertEqual(info["union"], 2)

    def test_failure_dates_and_partial_run(self):
        fails, dates = {"other": 4}, {"other": "2026-01-01"}
        for day, expected in [(1, 1), (1, 1), (2, 2), (4, 1)]:
            sync.update_health({URL: "dead:404"}, fails, dates, dt.date(2026, 1, day), False)
            self.assertEqual(fails, {"other": 4, URL: expected})
        sync.update_health({URL: "unsure"}, fails, dates, dt.date(2026, 1, 5), True)
        self.assertEqual(fails, {URL: 1})
        sync.update_health({URL: "alive"}, fails, dates, dt.date(2026, 1, 5), True)
        self.assertEqual((fails, dates), ({}, {}))

    def test_hidden_until_confirmed_alive(self):
        with tempfile.TemporaryDirectory() as repo, redirect_stdout(io.StringIO()):
            target = Path(repo) / "iptv-org-dansk-all.m3u"
            state = Path(repo) / ".iptv-sync/state"
            state.mkdir(parents=True)
            hidden = state / (target.name + ".hidden")
            _ = target.write_text(HEADER)
            _ = hidden.write_text(HEADER + entry("a", "Danske kanaler", URL))
            _ = (state / (target.name + ".base")).write_text(hidden.read_text())
            _ = (state / "health.json").write_text(json.dumps({"fails": {URL: 2, "other": 4}}))
            _ = (Path(repo) / "countries_dk.m3u").write_text(hidden.read_text())
            args = ["sync", "--repo-dir", repo, "--upstream-dir", repo, "--only", target.name, "--in-place"]
            for result in [None, "unsure", "alive"]:
                argv = args + (["--check-links"] if result else [])
                with patch.object(sys, "argv", argv), patch.object(sync, "check_all", return_value={URL: result}):
                    sync.main()
                self.assertEqual(hidden.exists(), result != "alive")
                self.assertEqual(URL in target.read_text(), result == "alive")
                self.assertEqual(json.loads((state / "health.json").read_text())["fails"]["other"], 4)

    def test_link_body(self):
        for body, expected in [(b"", "unsure"), (b"<html>", "unsure"), (b"error", "unsure"),
                               (b"\xef\xbb\xbf#EXTM3U\n", "alive")]:
            with patch.object(urllib.request.OpenerDirector, "open", return_value=Response(body)):
                self.assertEqual(sync.check_url(URL, {}, 5), expected)


class GuideTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest"):
        super().__init__(methodName)
        self.root: Path = Path()
        self.out: Path = Path()
        self.report: Path = Path()
        self.sources: list[tuple[str, str]] = []
        self.now: dt.datetime = dt.datetime.now(dt.UTC)

    @override
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "guide.xml.gz"
        self.report = self.root / "report.json"
        for name in guide.LISTS:
            _ = (self.root / name).write_text(HEADER)

    def source(self, key: str, channels: list[tuple[str, str]]):
        xml = ET.Element("tv")
        for tid, title in channels:
            el = ET.SubElement(xml, "programme", channel=tid, start=self.now.strftime("%Y%m%d%H%M%S +0000"),
                               stop=(self.now + dt.timedelta(hours=1)).strftime("%Y%m%d%H%M%S +0000"))
            ET.SubElement(el, "title").text = title
        path = self.root / key
        _ = path.write_bytes(gzip.compress(ET.tostring(xml)))
        self.sources.append((key, path.as_uri()))

    def build(self, minimum: int = 1):
        args = ["guide", "--repo-dir", str(self.root), "--cache", str(self.root),
                "--out", str(self.out), "--report", str(self.report)]
        with patch.object(sys, "argv", args), patch.object(guide, "SOURCES", self.sources), \
                patch.object(guide, "MIN_PROGRAMMES", minimum), redirect_stdout(io.StringIO()):
            guide.main()

    def test_exact_feed_priority_and_ambiguous_fallback(self):
        tids = ["Sport.uk@DE", "Sport.uk@FR", "Sport.uk@IT", "DR1.dk@SD"]
        _ = (self.root / guide.LISTS[0]).write_text(HEADER + "".join(entry(t, "Test", URL) for t in tids))
        self.source("dk1", [("Sport.uk", "Wrong"), ("DR.1.dk", "Dansk")])
        self.source("grab", [(tids[0], "Deutsch"), (tids[1], "Français"), (tids[1], "Français")])
        self.build()
        xml = ET.fromstring(gzip.decompress(self.out.read_bytes()))
        self.assertEqual(len(xml.findall("programme")), 3)
        self.assertEqual({e.get("channel"): e.findtext("title") for e in xml.findall("programme")},
                         {tids[0]: "Deutsch", tids[1]: "Français", tids[3]: "Dansk"})

    def test_bad_sources_are_isolated(self):
        _ = (self.root / guide.LISTS[0]).write_text(HEADER + entry("a", "Test", URL))
        for key, data in [("grab", b"<tv>"), ("all", b"\x1f\x8b"), ("uk1", b"<html/>")]:
            path = self.root / key
            _ = path.write_bytes(data)
            self.sources.append((key, path.as_uri()))
        self.source("dk1", [("a", "Valid")])
        self.build()
        report = cast(dict[str, dict[str, str]], json.loads(self.report.read_text()))
        self.assertEqual(set(report["source_errors"]), {"grab", "all", "uk1"})

    def test_grabber_only_fetches_active_feeds(self):
        _ = (self.root / guide.LISTS[0]).write_text(HEADER + entry("a@FR", "Test", URL))
        config = self.root / ".iptv-sync/grab.channels.xml"
        config.parent.mkdir()
        _ = config.write_text('<channels><channel xmltv_id="a@DE"/><channel xmltv_id="a@FR"/></channels>')
        output = self.root / "active.channels.xml"
        with redirect_stdout(io.StringIO()):
            guide.prepare_grab(self.root, output)
        self.assertEqual([el.get("xmltv_id") for el in ET.parse(output).getroot()], ["a@FR"])
        self.assertEqual(len(ET.parse(config).getroot()), 2)

    def test_summer_and_winter(self):
        for month, hour in [("07", 0), ("12", 23)]:
            timestamp = guide.parse_time(f"2026{month}01223000 +0000")
            assert timestamp is not None
            self.assertEqual(timestamp.astimezone(guide.DK_TZ).hour, hour)

    def test_cached_download(self):
        url = "https://example.org/guide.xml.gz"
        with patch.object(urllib.request, "urlopen") as request:
            request.return_value = Response(b"cached")
            path = guide.fetch("dk1", url, self.root)
            request.side_effect = urllib.error.HTTPError(url, 304, "unchanged", Message(), None)
            self.assertEqual(guide.fetch("dk1", url, self.root), path)
            sent = cast(urllib.request.Request, request.call_args.args[0])
            self.assertEqual(sent.get_header("If-none-match"), '"abc"')
            self.assertEqual(path.read_bytes(), b"cached")

    def test_empty_guide_preserves_previous_files(self):
        _ = self.out.write_bytes(b"old guide")
        _ = self.report.write_text("old report")
        with self.assertRaises(SystemExit):
            self.build()
        self.assertEqual(self.out.read_bytes(), b"old guide")
        self.assertEqual(self.report.read_text(), "old report")
        self.assertFalse(Path(str(self.out) + ".tmp").exists())
