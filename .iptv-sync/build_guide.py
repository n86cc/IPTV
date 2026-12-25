"""
build_guide.py - build guide.xml.gz (XMLTV) for Bro's three playlists.

The playlists use iptv-org tvg-ids (e.g. "DR1.dk@SD", "7thHeaven.se@DK"), which
no public EPG uses. This script takes public guides and rewrites their channel
ids to the tvg-ids in the playlists, so Kodi IPTV Simple can match them 1:1.
The playlists themselves are only read, never changed.

Matching (first hit wins, per tvg-id):
  1. Pluto TV   : stream URL jmp2.uk/plu-<id>   -> i.mjh.nz/PlutoTV/all.xml.gz  channel <id>
  2. Samsung TV+: stream URL jmp2.uk/stvp-<id>  -> i.mjh.nz/SamsungTVPlus/all.xml.gz channel <id>
  3. Exact tvg-id including feed, then unambiguous tvg-id without "@feed", compared on letters/digits only (DR1.dk@SD ~ DR1.dk,
     TV2Bornholm.dk ~ TV.2.Bornholm.dk; epgshare "us2"-style suffixes count as "us")
     against ID_SOURCES in order (epgshare01 DK1, iptv-org grabber output, UK1, DE1,
     US2, US_SPORTS1, ALL_SOURCES1). Roku (jmp2.uk/rok-) is also matched on stream URL.
  4. Fallback: normalised display-name (unique per source, country must agree)
     against NAME_SOURCES in order (adds i.mjh.nz Plex/Roku/Pluto/Samsung).
  A source channel only counts if it has programmes in the window; each playlist
  channel gets programmes from exactly one source (first hit).
Runs every 4 hours (.github/workflows/epg-guide.yml) because the Pluto/Samsung
guides only cover roughly the next 12-18 hours. The result is force-pushed as the
single commit of branch 'epg' (no history), so the repo does not grow.
Only channels present in the playlists are written, and only programmes that end
after now-1d and start before now+1d.

Usage: python3 build_guide.py [--repo-dir .] [--out guide.xml.gz] [--cache DIR]
"""
import argparse
import collections
import datetime as dt
import gzip
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TypedDict, cast
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo


@dataclass(init=False)
class Arguments(argparse.Namespace):
    repo_dir: str
    out: str
    cache: str
    report: str | None
    prepare_grab: str | None


class ChannelInfo(TypedDict):
    name: str
    urlkeys: set[tuple[str, str]]
    lists: set[str]


LISTS = ["iptv-org-dansk-all.m3u", "sport.m3u", "iptv-org-index-all.m3u"]
EPG = "https://epgshare01.online/epgshare01/epg_ripper_"
SOURCES = [  # (key, url) - also the priority order
    ("pluto", "https://i.mjh.nz/PlutoTV/all.xml.gz"),
    ("samsung", "https://i.mjh.nz/SamsungTVPlus/all.xml.gz"),
    ("roku", "https://i.mjh.nz/Roku/all.xml.gz"),
    ("dk1", EPG + "DK1.xml.gz"),
    ("grab", "file:///tmp/out/grab.xml"),   # iptv-org/epg grabber output (workflow), optional
    ("uk1", EPG + "UK1.xml.gz"),
    ("de1", EPG + "DE1.xml.gz"),
    ("us2", EPG + "US2.xml.gz"),
    ("ussports", EPG + "US_SPORTS1.xml.gz"),
    ("all", EPG + "ALL_SOURCES1.xml.gz"),
    ("plex", "https://i.mjh.nz/Plex/all.xml.gz"),
]
ID_SOURCES = ["dk1", "grab", "uk1", "de1", "us2", "ussports", "all"]   # normalised tvg-id, in order
NAME_SOURCES = ["dk1", "grab", "uk1", "de1", "us2", "ussports", "all", "plex", "roku", "pluto", "samsung"]
URL_SOURCES = {"plu": "pluto", "stvp": "samsung", "rok": "roku"}
PAST = dt.timedelta(days=1)
FUTURE = dt.timedelta(days=1)
MIN_PROGRAMMES = 20000
DK_TZ = ZoneInfo("Europe/Copenhagen")
UA = "Mozilla/5.0 (n86cc/IPTV guide builder)"


def norm_id(i: str):
    i = i.split("@")[0].lower()
    m = re.match(r"^(.*)\.([a-z]{2})\d*$", i)
    if m:
        i = m.group(1) + "." + m.group(2)
    return re.sub(r"[^a-z0-9]", "", i)


def norm_name(n: str):
    n = re.sub(r"\(.*?\)|\[.*?\]", " ", n.lower())
    n = re.sub(r"\b(hd|fhd|uhd|4k|sd|tv|channel)\b", " ", n)
    return re.sub(r"[^a-z0-9]", "", n)


def id_country(i: str):
    m = re.match(r"^.*\.([a-z]{2})\d*$", i.split("@")[0].lower())
    return m.group(1) if m else None


def read_lists(repo: str | Path):
    chans: dict[str, ChannelInfo] = {}      # tvg-id -> {"name":..., "urlkeys": set(), "lists": set()}
    for lst in LISTS:
        lines = (Path(repo) / lst).read_text(encoding="utf-8", errors="replace").splitlines()
        for n, line in enumerate(lines):
            if not line.startswith("#EXTINF"):
                continue
            m = re.search(r'tvg-id="([^"]+)"', line)
            if not m:
                continue
            tid = m.group(1)
            name = line.partition('",')[-1].strip() if '",' in line else line.partition(",")[-1].strip()
            url = ""
            for i in range(n + 1, len(lines)):
                nxt = lines[i]
                if nxt.startswith("#EXTINF"):
                    break
                if nxt and not nxt.startswith("#"):
                    url = nxt.strip(); break
            c = chans.setdefault(tid, {"name": name, "urlkeys": set(), "lists": set()})
            c["lists"].add(lst)
            u = re.search(r"jmp2\.uk/(plu|stvp|rok)-([A-Za-z0-9_-]+)", url)
            if u:
                c["urlkeys"].add((URL_SOURCES[u.group(1)], u.group(2)))
    return chans


def fetch(key: str, url: str, cache: str | Path) -> Path:
    path = Path(cache) / (key + ".xml.gz")
    tag = path.with_suffix(".etag")
    headers = {"User-Agent": UA}
    if path.exists() and tag.exists():
        headers["If-None-Match"] = tag.read_text().strip()
    tmp = path.with_suffix(".part")
    attempt = 0
    while True:
        try:
            req = urllib.request.Request(url, headers=headers)
            with cast(http.client.HTTPResponse, urllib.request.urlopen(req, timeout=60)) as r, tmp.open("wb") as f:
                while chunk := r.read(1 << 20):
                    _ = f.write(chunk)
                etag = r.headers.get("ETag")
            tag.unlink(missing_ok=True)
            _ = tmp.replace(path)
            if etag:
                _ = tag.write_text(etag)
            return path
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 304 and path.exists():
                return path
            if attempt == 2:
                raise
        except (OSError, EOFError, http.client.HTTPException):
            if attempt == 2:
                raise
        finally:
            tmp.unlink(missing_ok=True)
        attempt += 1
        time.sleep(5)


def load_source(key: str, url: str, cache: str | Path, lo: dt.datetime, hi: dt.datetime) -> tuple[Path | None, dict[str, list[str]], str | None]:
    local = url.startswith("file://")
    try:
        path = Path(url[7:]) if local else fetch(key, url, cache)
        ids = channel_ids(path, lo, hi)
        if not ids:
            raise ValueError("no programmes in time window")
        return path, ids, None
    except (OSError, EOFError, ET.ParseError, ValueError, LookupError,
            zlib.error, http.client.HTTPException) as exc:
        if not local:
            (Path(cache) / (key + ".xml.etag")).unlink(missing_ok=True)
        return None, {}, f"{type(exc).__name__}: {exc}"


def opener(path: Path):
    with open(path, "rb") as f:
        magic = f.read(2)
    return gzip.open(path, "rb") if magic == b"\x1f\x8b" else open(path, "rb")


@lru_cache(maxsize=32768)
def parse_time(s: str | None):
    s = (s or "").strip()
    try:
        t = dt.datetime.strptime(s[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    off = s[14:].strip()
    if re.match(r"^[+-]\d{4}$", off):
        sign = 1 if off[0] == "+" else -1
        hours, minutes = int(off[1:3]), int(off[3:5])
        if hours > 23 or minutes > 59:
            return None
        try:
            t -= sign * dt.timedelta(hours=hours, minutes=minutes)
        except OverflowError:
            return None
    return t.replace(tzinfo=dt.UTC)


def elements(path: Path):
    # Detach processed entries from the root as well as clearing their children.
    with opener(path) as stream:
        events = cast(Iterator[tuple[str, ET.Element]], ET.iterparse(stream, events=("start", "end")))
        _, root = next(events)
        if root.tag != "tv":
            raise ValueError("expected XMLTV root")
        for event, el in events:
            if event == "end" and el.tag in ("channel", "programme"):
                yield el
                el.clear()
                root.clear()


def channel_ids(path: Path, lo: dt.datetime, hi: dt.datetime):
    """id -> [display-names], only channels with programmes inside the window."""
    ids: dict[str, list[str]] = {}
    cnt: collections.Counter[str] = collections.Counter()
    for el in elements(path):
        if el.tag == "channel":
            ids[el.get("id", "")] = [d.text or "" for d in el.findall("display-name")]
        elif el.tag == "programme":
            s, e = parse_time(el.get("start")), parse_time(el.get("stop"))
            if s and (e or s) > lo and s < hi:
                cnt[el.get("channel", "")] += 1
    return {i: n for i, n in ids.items() if cnt[i]} | {i: [] for i in cnt if i not in ids}


def prepare_grab(repo: str | Path, output: str | Path):
    """Keep inactive definitions in Git, but only fetch active feeds."""
    channels = read_lists(repo)
    tree = ET.parse(Path(repo) / ".iptv-sync" / "grab.channels.xml")
    root = tree.getroot()
    for channel in list(root):
        if channel.get("xmltv_id") not in channels:
            root.remove(channel)
    if len(root):
        tree.write(output, encoding="utf-8", xml_declaration=True)
    else:
        Path(output).unlink(missing_ok=True)
    print(f"{len(root)} active grabber definitions")


def main():
    ap = argparse.ArgumentParser()
    _ = ap.add_argument("--repo-dir", default=".")
    _ = ap.add_argument("--out", default="guide.xml.gz")
    _ = ap.add_argument("--cache", default="/tmp/epg-cache")
    _ = ap.add_argument("--report", default=None)
    _ = ap.add_argument("--prepare-grab", metavar="FILE", help="write active grabber definitions and exit")
    a = ap.parse_args(namespace=Arguments())
    if a.prepare_grab:
        prepare_grab(a.repo_dir, a.prepare_grab)
        return
    t0 = time.monotonic()
    os.makedirs(a.cache, exist_ok=True)
    now = dt.datetime.now(dt.UTC)
    lo, hi = now - PAST, now + FUTURE

    chans = read_lists(a.repo_dir)
    print(f"{len(chans)} unique tvg-ids in the lists", flush=True)

    print("Downloading sources:", flush=True)
    paths: dict[str, Path | None] = {}
    cids: dict[str, dict[str, list[str]]] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {k: pool.submit(load_source, k, u, a.cache, lo, hi) for k, u in SOURCES}
        for k, task in tasks.items():
            paths[k], cids[k], error = task.result()
            if error:
                errors[k] = error
                print(f"  {k}: skipped: {error}", flush=True)

    # source channel (key, id) -> list of tvg-ids
    want: collections.defaultdict[tuple[str, str], list[str]] = collections.defaultdict(list)
    matched: dict[str, str] = {}
    for tid, c in chans.items():
        for key, sid in sorted(c["urlkeys"]):
            if paths.get(key) and sid in cids[key]:
                want[(key, sid)].append(tid); matched[tid] = key; break
    # Resolve exact feeds across all sources before attempting a weaker match.
    for key in ID_SOURCES:
        for tid in chans:
            if tid not in matched and tid in cids.get(key, {}):
                want[(key, tid)].append(tid)
                matched[tid] = key

    normalized = {tid: norm_id(tid) for tid in chans}
    counts = collections.Counter(normalized.values())
    for key in ID_SOURCES:
        byn: collections.defaultdict[str, list[str]] = collections.defaultdict(list)
        for sid in cids.get(key, {}):
            byn[norm_id(sid)].append(sid)
        for tid, nid in normalized.items():
            if tid in matched or not nid or counts[nid] != 1 or len(byn.get(nid, [])) != 1:
                continue
            sid = byn[nid][0]
            if "@" not in sid or sid.partition("@")[2] == tid.partition("@")[2]:
                want[(key, sid)].append(tid)
                matched[tid] = key

    # fallback: normalised display-name (unique names only; country must agree if both known)
    byname: dict[str, list[str]] = {}
    for tid, c in chans.items():
        key_ = norm_name(c["name"])
        if len(key_) >= 3:
            byname.setdefault(key_, []).append(tid)
    for key in NAME_SOURCES:
        if not paths.get(key):
            continue
        idx: collections.defaultdict[str, set[str]] = collections.defaultdict(set)
        for sid, names in cids[key].items():
            for n in names:
                nn = norm_name(n)
                if nn:
                    idx[nn].add(sid)
        for nn, tids in byname.items():
            sids = idx.get(nn)
            if not sids or len(sids) != 1 or len(tids) != 1:
                continue
            sid = next(iter(sids))
            for tid in tids:
                if tid in matched or counts[normalized[tid]] != 1:
                    continue
                if "@" in sid and sid.partition("@")[2] != tid.partition("@")[2]:
                    continue
                cs, ct = id_country(sid), id_country(tid)
                if cs and ct and cs != ct and not (cs == "uk" and ct == "gb"):
                    continue
                want[(key, sid)].append(tid); matched[tid] = key + ":name"

    # stream programmes, rewrite channel id, keep window
    # Dedup pairs with the same channel, start, stop and title; keep the richer copy.
    # Same timeslot with different titles (e.g. translations) is kept as unique.
    tmp = a.out + ".tmp"
    have: collections.Counter[str] = collections.Counter()           # tvg-id -> programmes written
    today: collections.Counter[str] = collections.Counter()
    dk_today = now.astimezone(DK_TZ).date()
    nprog = 0
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as out:
        _ = out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        _ = out.write(f'<tv generator-info-name="n86cc/IPTV build_guide.py" date="{now:%Y%m%d%H%M%S} +0000">\n')
        for tid, c in chans.items():
            if tid in matched:
                _ = out.write(f'<channel id={quoteattr(tid)}><display-name>{escape(c["name"])}</display-name></channel>\n')
        for key, _ in SOURCES:
            path = paths.get(key)
            if not path:
                continue
            keyed = {sid: tids for (k, sid), tids in want.items() if k == key}
            if not keyed:
                continue
            best: dict[tuple[str, dt.datetime, dt.datetime | None, str], tuple[tuple[int, int], str, dt.datetime, dt.datetime | None]] = {}  # Each tvg-id belongs to exactly one source.
            for el in elements(path):
                if el.tag != "programme":
                    continue
                tids = keyed.get(el.get("channel", ""))
                if tids:
                    s, e = parse_time(el.get("start")), parse_time(el.get("stop"))
                    if s and (e or s) > lo and s < hi:
                        for tid in tids:
                            el.set("channel", tid)
                            line = ET.tostring(el, encoding="unicode").strip() + "\n"
                            title_el = el.find("title")
                            title = (title_el.text or "") if title_el is not None else ""
                            dkey = (tid, s, e, title)
                            score = (len(line), len(el))
                            prev = best.get(dkey)
                            if prev is None or score > prev[0]:
                                best[dkey] = (score, line, s, e)
            for (tid, _st, _sp, _title), (_score, line, s, e) in best.items():
                _ = out.write(line)
                have[tid] += 1
                nprog += 1
                if s.astimezone(DK_TZ).date() == dk_today or (s <= now and (e or s) >= now):
                    today[tid] += 1
        _ = out.write("</tv>\n")
    if nprog < MIN_PROGRAMMES:
        os.remove(tmp)
        sys.exit(f"Only {nprog} programmes - refusing to publish a near-empty guide")
    os.replace(tmp, a.out)

    list_stats: dict[str, dict[str, int]] = {}
    rep = {"built_utc": now.strftime("%Y-%m-%d %H:%M"), "seconds": round(time.monotonic() - t0),
           "size_bytes": os.path.getsize(a.out), "programmes": nprog,
           "source_errors": errors,
           "sources": {k: bool(p) for k, p in paths.items()},
           "matched_by_source": dict(collections.Counter(matched.values())), "lists": list_stats}
    for lst in LISTS:
        ids = [t for t, c in chans.items() if lst in c["lists"]]
        list_stats[lst] = {"tvg_ids": len(ids), "with_guide": sum(1 for t in ids if have[t]),
                             "with_programmes_today": sum(1 for t in ids if today[t])}
    print(json.dumps(rep, indent=1))
    if a.report:
        _ = Path(a.report).write_text(json.dumps(rep, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
