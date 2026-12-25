"""
sync.py - keep n86cc/IPTV playlists in step with iptv-org, keeping Bro's format,
          and publish only channels whose stream answers.

Playlists (target file <- iptv-org source):
  iptv-org-dansk-all.m3u  <- countries/dk.m3u
        every entry gets group-title="Danske kanaler", header #EXTM3U
  iptv-org-index-all.m3u  <- index.m3u
        each channel published in its first category, full categories retained in state
        (upstream "A;B;C" split on ';', "Undefined" -> "General");
        his header line (#EXTM3U x-tvg-url=...) is kept
  (main group names are TARGETS[...]["main"]; the old name "All" is still read)
  sport.m3u               <- categories/sports.m3u  UNION  index.m3u entries
        with "Sports" among their ';' categories whose URL is missing from
        sports.m3u (dedup by URL, sports.m3u order); group-title removed and
        group-title="Sport" put right after "#EXTINF:-1"; header as upstream

Merge (per list, every night):
  * channels he has: URL, name, logo, user-agent/referrer, EXTVLCOPT and
    categories follow upstream, EXCEPT fields he changed by hand. Manual edits
    are detected against state/<list>.base, which holds the plain
    upstream-derived version of every channel (never his overrides), so an
    edit stays detected night after night.
  * channels he added himself are kept; channels he deleted are remembered in
    the base (tombstone) and never re-added while upstream has them.
  * new upstream channels are added in upstream position.
  * channels removed upstream are kept (subject to the link check below);
    --drop-removed deletes them.

Link check (--check-links, used by the workflow):
  * every candidate channel of all three lists is checked; identical URLs are
    checked once. GET with the channel's own http-user-agent / http-referrer
    (EXTINF attrs or #EXTVLCOPT), else a Chrome user agent; TLS not verified
    (players don't either); 128 parallel workers, max 12 at a time per host
    (redirects followed by hand, each hop counts for its own host); timeout
    10 s, reads the first bytes; whole check capped at 30 min (anything not
    reached counts as UNSURE).
  * ALIVE  : final HTTP status < 400, and also 401/403/451 (token/geo
             protected - it may work from Denmark/Kodi, so it is kept)
    UNSURE : 429, empty/HTML responses, invalid HLS, non-http URLs - kept,
             fail counter untouched
    DEAD   : 404/410/other 4xx, 5xx, DNS/connection errors, timeouts.
  * a failing URL is retried twice in the same run (after 5 s and 20 s, 15 s
    timeout). Still failing = one failed night.
  * state/health.json keeps a per-URL count of consecutive failed nights.
    A channel is LEFT OUT when its URL has failed 2 nights in a row
    (HIDE_AFTER). It is reset to 0 the first time it answers again.
  * left-out channels are stored in state/<list>.hidden (with his edits) and are
    re-checked every night; they come back automatically when they answer.
    They are NOT treated as deletions by him. A left-out channel that is also
    gone upstream is forgotten after 14 failed nights in a row (PURGE_AFTER).

Logos (.iptv-sync/logo-overrides.json, keyed by full tvg-id incl. feed, e.g. "Diema.bg@SD"):
  * {"<tvg-id>": {"logo": URL, "source": "...", "replaces": [dead URLs]}}
  * applied to upstream, his list, base and hidden channels alike, but ONLY when the
    channel's tvg-logo is empty or one of "replaces" (known dead). A logo upstream
    provides later wins automatically; a logo he set by hand is never touched.
  * --logos-only rewrites the playlists and state files in place with just the
    overrides (nothing else changes, no network) - use after editing the json.

Usage:
  python3 sync.py --in-place --check-links   # GitHub Actions (repo checkout)
  python3 sync.py                            # fetch repo + upstream, write ./out
  python3 sync.py --repo-dir ~/IPTV --upstream-dir DIR --out DIR --state DIR
  python3 sync.py --pure                     # plain regeneration from upstream
  python3 sync.py --only sport.m3u ...
Line endings follow his current file.
In-place mode writes playlists in the repo, state in .iptv-sync/state/ and
.iptv-sync/report.json. A one-time .iptv-sync/seed/<list>.m3u is merged into
the hidden set (fail count 1) and then deleted.
Stdlib only, deterministic output.
"""
import argparse
import datetime as dt
import http.client
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import repeat
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from typing import override
else:  # Keep runtime support for Python 3.11.
    from typing import TypeVar

    _T = TypeVar("_T")

    def override(method: _T) -> _T:
        return method


@dataclass(init=False)
class Arguments(argparse.Namespace):
    repo_dir: str | None
    upstream_dir: str | None
    state: str | None
    out: str
    in_place: bool
    check_links: bool
    drop_removed: bool
    pure: bool
    only: list[str] | None
    logos_only: bool


class Health(TypedDict, total=False):
    fails: dict[str, int]
    last_failed: dict[str, str]


class Logo(TypedDict):
    logo: str
    replaces: NotRequired[list[str]]


class Target(TypedDict):
    src: str
    cats: bool
    main: str
    single: NotRequired[bool]
    group_first: NotRequired[bool]
    union_from: NotRequired[tuple[str, str]]


class Channel(TypedDict):
    dur: str
    attrs: str
    name: str
    extra: tuple[str, ...]
    url: str
    groups: tuple[str, ...]
    _noall: NotRequired[bool]


class Record(TypedDict):
    pub: Channel | None
    base: Channel | None
    upstream: bool
    deleted: bool


class Playlist(TypedDict):
    cfg: Target
    nl: str
    header: str
    up_header: str
    uinfo: dict[str, int] | None
    hidden_urls: set[str]
    seeded: NotRequired[int]
    recs: list[Record]
    st: dict[str, int]
    ch: dict[str, list[str | dict[str, object]]]


UP = "https://iptv-org.github.io/iptv/"
RAW = "https://raw.githubusercontent.com/n86cc/IPTV/main/"
TARGETS: dict[str, Target] = {
    "iptv-org-dansk-all.m3u": {"src": "countries/dk.m3u", "cats": False, "main": "Danske kanaler"},
    "iptv-org-index-all.m3u": {"src": "index.m3u", "cats": True, "main": "Alle IPTV-kanaler", "single": True},
    "sport.m3u": {"src": "categories/sports.m3u", "union_from": ("index.m3u", "Sports"),
                  "cats": False, "main": "Sport", "group_first": True},
}
# Former main-group names. Files/state written before the rename still use them;
# they are read as the main group and written back with the list's current name.
LEGACY_MAIN = ("All",)
HIDE_AFTER = 2      # consecutive failed nights before a channel is left out
PURGE_AFTER = 14    # failed nights before a left-out, gone-upstream channel is forgotten
WORKERS, PER_HOST, TIMEOUT = 128, 12, 10
TIME_BUDGET = 30 * 60  # seconds for the whole link check; leftovers count as "unsure"
RETRIES = ((5, 15), (20, 15))  # (wait seconds, timeout) for each retry round
CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")
CAT_MAP = {"Undefined": "General"}
EXTINF = re.compile(r'^#EXTINF:(-?\d+)((?:\s+[\w-]+="[^"]*")*)\s*,(.*)$')
GROUP = re.compile(r'\s+group-title="[^"]*"')
FIELDS = ("attrs", "name", "extra", "url", "groups")
LOGO_OVERRIDES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo-overrides.json")
LOGO = re.compile(r'(\stvg-logo=")([^"]*)(")')
TVGID = re.compile(r'\stvg-id="([^"]*)"')


def load_logo_overrides(path: str = LOGO_OVERRIDES) -> dict[str, Logo]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        logos = cast(dict[str, Logo], json.load(f))
        return {k: v for k, v in logos.items() if not k.startswith("_") and v.get("logo")}


def fix_logo(s: str, ov: dict[str, Logo]):
    """Fill tvg-logo in an attrs string or #EXTINF line from the overrides, only
    when it is empty or a known-dead URL listed in "replaces"."""
    if not ov:
        return s
    m = TVGID.search(s)
    o = ov.get(m.group(1)) if m else None
    if not o:
        return s
    lm = LOGO.search(s)
    if not lm or not (lm.group(2) == "" or lm.group(2) in o.get("replaces", ())):
        return s
    return s[:lm.start(2)] + o["logo"] + s[lm.end(2):]


def fix_logos(units: list[Channel], ov: dict[str, Logo]):
    for u in units:
        u["attrs"] = fix_logo(u["attrs"], ov)
    return units


def fix_logo_text(text: str, ov: dict[str, Logo]):
    """Text-level variant for --logos-only: touches only #EXTINF lines, keeps line endings."""
    return "".join(fix_logo(l, ov) if l.startswith("#EXTINF") else l for l in text.splitlines(True))


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "n86cc-iptv-sync/1.0"})
    with cast(http.client.HTTPResponse, urllib.request.urlopen(req, timeout=120)) as r:
        return r.read().decode("utf-8")


def read(path_or_url: str) -> str:
    if re.match(r"https?://", path_or_url):
        return fetch(path_or_url)
    with open(path_or_url, encoding="utf-8", newline="") as f:
        return f.read()


def parse_blocks(text: str):
    lines = text.replace("\r\n", "\n").split("\n")
    header = lines[0] if lines and lines[0].startswith("#EXTM3U") else "#EXTM3U"
    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for l in lines[1:]:
        if l.startswith("#EXTINF"):
            cur = [l]
        elif cur is not None and l.strip():
            cur.append(l)
            if not l.startswith("#"):
                blocks.append(cur)
                cur = None
    return header, blocks


def split_block(b: list[str]) -> tuple[Channel, str]:
    m = EXTINF.match(b[0])
    if not m:
        raise ValueError("bad EXTINF: " + b[0])
    dur, attrs, name = m.groups()
    g = re.search(r'group-title="([^"]*)"', attrs)
    group = g.group(1) if g else ""
    attrs = GROUP.sub("", attrs)
    return {"dur": dur, "attrs": attrs, "name": name, "extra": tuple(b[1:-1]), "url": b[-1], "groups": ()}, group


def tvg_id(u: Channel):
    m = re.search(r'tvg-id="([^"]*)"', u["attrs"])
    return m.group(1) if m else ""


def norm_name(n: str):
    n = re.sub(r"\s*\(\d+[pi]\)|\s*\[[^\]]*\]", "", n)
    return re.sub(r"\s+", " ", n).strip().casefold()


def units_from_upstream(text: str, cats: bool):
    header, blocks = parse_blocks(text)
    out: list[Channel] = []
    for b in blocks:
        s, group = split_block(b)
        groups = ()
        if cats:
            gs = [CAT_MAP.get(g, g) for g in group.split(";") if g] or ["General"]
            groups = tuple(dict.fromkeys(gs))
        s["groups"] = groups
        out.append(s)
    return header, out


def units_from_target(text: str, cats: bool, main: str = "All"):
    """His format: main-group block (Danske kanaler / Alle IPTV-kanaler / Sport) followed by
    its category blocks (same channel). LEGACY_MAIN names count as the main group too."""
    header, blocks = parse_blocks(text)
    mains = {main, *LEGACY_MAIN}
    out: list[Channel] = []
    cur: Channel | None = None
    for b in blocks:
        s, group = split_block(b)
        if (cats and cur is not None and group not in mains
                and all(cur.get(k) == s.get(k) for k in ("dur", "attrs", "name", "extra", "url"))):
            cur["groups"] += (group,)
            continue
        s["groups"] = () if group in mains else (group,)
        if group not in mains:
            s["_noall"] = True  # entry without the main group block (manual edit)
        out.append(s)
        cur = s
    return header, out


def render(header: str, units: list[Channel], _cats: bool, nl: str = "\n", main: str = "All",
           group_first: bool = False, single: bool = False):
    out = [header]
    for u in units:
        groups = ([main] if not u.get("_noall") else []) + list(u["groups"])
        if single:  # published list: each channel once, in its first category
            groups = [u["groups"][0] if u["groups"] else main]
        for g in groups:
            if group_first:
                out.append(f'#EXTINF:{u["dur"]} group-title="{g}"{u["attrs"]},{u["name"]}')
            else:
                out.append(f'#EXTINF:{u["dur"]}{u["attrs"]} group-title="{g}",{u["name"]}')
            out.extend(u["extra"])
            out.append(u["url"])
    return nl.join(out) + nl


def sig(u: Channel):
    return (u["dur"], u["attrs"], u["name"], u["extra"], u["url"], u["groups"], bool(u.get("_noall")))


def match(A: list[Channel], B: list[Channel]):
    """Pair units of A with units of B. Returns dict index_a -> index_b."""
    pa: dict[int, int] = {}
    pb: set[int] = set()
    passes: list[Callable[[Channel], tuple[str, ...] | None]] = [
        lambda u: ("url", u["url"]),
        lambda u: ("idname", tvg_id(u), norm_name(u["name"])) if tvg_id(u) else None,
        lambda u: ("id", tvg_id(u)) if tvg_id(u) else None,
        lambda u: ("name", norm_name(u["name"])) if not tvg_id(u) else None,
    ]
    for i, key in enumerate(passes):
        idx: dict[tuple[str, ...], list[int]] = {}
        for j, u in enumerate(B):
            if j in pb:
                continue
            k = key(u)
            if k is not None:
                idx.setdefault(k, []).append(j)
        cand: dict[tuple[str, ...], list[int]] = {}
        for a, u in enumerate(A):
            if a in pa:
                continue
            k = key(u)
            if k is not None and k in idx:
                cand.setdefault(k, []).append(a)
        for k, alist in cand.items():
            blist = [j for j in idx[k] if j not in pb]
            if i >= 2 and (len(alist) != 1 or len(blist) != 1):
                continue  # loose keys only when unambiguous
            for a, b in zip(alist, blist):
                pa[a] = b
                pb.add(b)
    return pa


def load_upstream(src: str, upstream_dir: str | None = None):
    if upstream_dir:
        p = os.path.join(upstream_dir, src)
        if not os.path.exists(p):
            p = os.path.join(upstream_dir, src.replace("/", "_"))
        return read(p)
    return read(UP + src)


def union_category(main_text: str, index_text: str, cat: str):
    """main list (e.g. categories/sports.m3u) + every entry of index.m3u whose
    ';'-separated group-title contains `cat` and whose URL is not already in the
    main list. Extra entries go right after their predecessor in index order
    (both lists are sorted the same way upstream), else at the end."""
    nl = "\r\n" if "\r\n" in main_text else "\n"
    header, mb = parse_blocks(main_text)
    _, ib = parse_blocks(index_text)
    unique: dict[str, list[str]] = {}
    for block in mb:
        _ = unique.setdefault(block[-1], block)
    mb = list(unique.values())
    urls = set(unique)
    pos = {b[-1]: i for i, b in enumerate(mb)}
    after: dict[int, list[list[str]]] = {}
    prev = -1
    n_cat = extra = 0
    for b in ib:
        g = re.search(r'group-title="([^"]*)"', b[0])
        if not g or cat not in g.group(1).split(";"):
            continue
        n_cat += 1
        if b[-1] in urls:
            prev = pos.get(b[-1], prev)
            continue
        urls.add(b[-1])
        after.setdefault(prev, []).append(b)
        extra += 1
    out = [header] + [l for b in after.get(-1, []) for l in b]
    for i, b in enumerate(mb):
        out += b
        for e in after.get(i, []):
            out += e
    info = {"main_list": len(mb), "index_" + cat: n_cat, "only_in_index": extra, "union": len(mb) + extra}
    return nl.join(out) + nl, info




def label(u: Channel):
    return f'{u["name"]} [{tvg_id(u) or "-"}] {u["url"]}'


# ---------------------------------------------------------------- link check
_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE
_host_sem: dict[str | None, threading.BoundedSemaphore] = {}
_host_lock = threading.Lock()


def headers_for(u: Channel):
    h: dict[str, str] = {}
    extra = "\n".join(u["extra"])
    m = re.search(r'http-user-agent="([^"]*)"', u["attrs"]) or re.search(r"#EXTVLCOPT:http-user-agent=(.*)", extra)
    h["User-Agent"] = m.group(1).strip() if m else CHROME_UA
    m = re.search(r'http-referrer="([^"]*)"', u["attrs"]) or re.search(r"#EXTVLCOPT:http-referrer=(.*)", extra)
    if m and m.group(1).strip():
        h["Referer"] = m.group(1).strip()
    return h


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    @override
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ctx))
_deadline = [float("inf")]


def _sem(host: str | None):
    with _host_lock:
        if host not in _host_sem:
            _host_sem[host] = threading.BoundedSemaphore(PER_HOST)
        return _host_sem[host]


def check_url(url: str, hdrs: dict[str, str], timeout: float):
    """Return 'alive', 'unsure' or 'dead:<reason>'. Redirects are followed by
    hand (max 5 hops) so each hop only holds its own host's slot."""
    for _ in range(6):
        try:
            p = urllib.parse.urlsplit(url)
        except ValueError:
            return "unsure"
        if p.scheme not in ("http", "https"):
            return "unsure"
        if time.monotonic() > _deadline[0]:
            return "unsure"  # out of time budget: don't count as a failure
        with _sem(p.hostname):
            remaining = _deadline[0] - time.monotonic()
            if remaining <= 0:
                return "unsure"
            try:
                req = urllib.request.Request(url, headers=dict(hdrs, Accept="*/*"))
                with cast(http.client.HTTPResponse, _opener.open(req, timeout=min(timeout, remaining))) as r:
                    body = r.read(512).removeprefix(b"\xef\xbb\xbf").lstrip()
                    if not body or body.lower().startswith((b"<!doctype html", b"<html")):
                        return "unsure"
                    if p.path.lower().endswith(".m3u8") and not body.startswith(b"#EXTM3U"):
                        return "unsure"
                    return "alive" if r.status < 400 else f"dead:{r.status}"
            except urllib.error.HTTPError as e:
                e.close()
                if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                    try:
                        url = urllib.parse.urljoin(url, e.headers["Location"])
                    except ValueError:
                        return "unsure"
                    continue
                if e.code in (401, 403, 451):
                    return "alive"
                if e.code == 429:
                    return "unsure"
                return f"dead:{e.code}"
            except (OSError, ValueError, EOFError, http.client.HTTPException, OverflowError) as e:
                return "dead:" + type(e).__name__
    return "dead:too_many_redirects"


def check_all(jobs: dict[str, dict[str, str]], log: Callable[[str], None] = lambda msg: print(msg, flush=True)):
    """jobs: {url: headers}. Returns {url: status}."""
    def interleave(urls: Iterable[str]):  # round-robin by host so per-host limits don't idle workers
        by: dict[str | None, deque[str]] = {}
        for u in sorted(urls):
            try:
                host = urllib.parse.urlsplit(u).hostname
            except ValueError:
                host = None
            by.setdefault(host, deque()).append(u)
        out: list[str] = []
        lists = deque(by.values())
        while lists:
            queue = lists.popleft()
            out.append(queue.popleft())
            if queue:
                lists.append(queue)
        return out

    t0 = time.monotonic()
    _deadline[0] = t0 + TIME_BUDGET
    res: dict[str, str] = {}
    todo = interleave(jobs)
    for rnd, (wait, tmo) in enumerate(((0, TIMEOUT),) + RETRIES):
        if not todo:
            break
        if time.monotonic() + wait >= _deadline[0]:
            res.update(dict.fromkeys(todo, "unsure"))
            break
        time.sleep(wait)
        with ThreadPoolExecutor(WORKERS) as ex:
            results = ex.map(check_url, todo, map(jobs.__getitem__, todo), repeat(tmo))
            for url, st in zip(todo, results):
                res[url] = st
        todo = interleave([u for u in todo if res[u].startswith("dead")])
        progress = f"{len(res) - len(todo)}/{len(res)} ok/unsure"
        log(f"link check round {rnd + 1}: {progress}, {len(todo)} failing, {time.monotonic() - t0:.0f}s")
    return res


# ---------------------------------------------------------------- merge
def merge(cfg: Target, C: list[Channel], B: list[Channel], U: list[Channel], drop_removed: bool):
    """C: his channels (+ previously hidden), B: base, U: upstream.
    Returns records [{pub, base, upstream, deleted}] in output order + stats."""
    cb = match(C, B)
    manual: dict[int, set[str] | None] = {}
    for ci, c in enumerate(C):
        if ci not in cb:
            manual[ci] = None
        elif sig(c) != sig(B[cb[ci]]):
            b = B[cb[ci]]
            fields = {f for f in FIELDS + ("dur", "_noall") if c.get(f) != b.get(f)}
            # Single-category output omits the main group and secondary categories.
            # Hidden records may still have the full representation.
            if cfg.get("single") and c.get("_noall"):
                fields.discard("_noall")
                if c["groups"] == b["groups"][:1]:
                    fields.discard("groups")
            manual[ci] = fields
    used_b = set(cb.values())
    deleted = [B[j] for j in range(len(B)) if j not in used_b]
    cu = match(C, U)
    uc = {v: k for k, v in cu.items()}
    dmatch = match(U, deleted) if deleted else {}

    st = {"upstream": len(U), "unchanged": 0, "updated": 0, "added": 0, "removed_upstream": 0,
              "kept_manual": 0, "user_deleted": 0}
    ch: dict[str, list[str | dict[str, object]]] = {"updated": [], "added": [], "removed_upstream": [], "manual": [], "user_deleted": []}
    recs: list[Record] = []
    placed: dict[int, int] = {}
    for ui, u in enumerate(U):
        if ui in uc:
            ci = uc[ui]
            c = C[ci]
            new = u.copy()
            m = manual.get(ci, set())
            if m is None:
                m = set(FIELDS) | {"dur", "_noall"}
            if m:
                if "dur" in m:
                    new["dur"] = c["dur"]
                if "attrs" in m:
                    new["attrs"] = c["attrs"]
                if "name" in m:
                    new["name"] = c["name"]
                if "extra" in m:
                    new["extra"] = c["extra"]
                if "url" in m:
                    new["url"] = c["url"]
                if "groups" in m:
                    new["groups"] = c["groups"]
                if "_noall" in m:
                    if "_noall" in c:
                        new["_noall"] = c["_noall"]
                    else:
                        _ = new.pop("_noall", None)
                st["kept_manual"] += 1
                ch["manual"].append({"channel": label(c), "fields": sorted(m)})
            # Compare against the same representation that was read from disk.
            shown = new
            if cfg.get("single") and c.get("_noall"):
                shown = new.copy()
                shown["groups"] = new["groups"][:1]
                shown["_noall"] = True
            if sig(shown) == sig(c):
                st["unchanged"] += 1
            else:
                st["updated"] += 1
                ch["updated"].append({"channel": label(c), "changes":
                                      {f: [str(c.get(f)), str(shown.get(f))] for f in FIELDS + ("dur",) if c.get(f) != shown.get(f)}})
            recs.append({"pub": new, "base": u, "upstream": True, "deleted": False})
            placed[ci] = len(recs) - 1
        elif ui in dmatch:
            st["user_deleted"] += 1
            ch["user_deleted"].append(label(u))
            recs.append({"pub": None, "base": u, "upstream": True, "deleted": True})  # tombstone
        else:
            st["added"] += 1
            ch["added"].append(label(u))
            recs.append({"pub": u.copy(), "base": u, "upstream": True, "deleted": False})
    by_anchor: dict[int, list[Record]] = {}
    anchor = -1
    for ci, c in enumerate(C):
        if ci in cu:
            anchor = placed[ci]
            continue
        if manual.get(ci, 0) is None:
            st["kept_manual"] += 1
            ch["manual"].append({"channel": label(c), "fields": ["own channel"]})
            base = None
        else:
            st["removed_upstream"] += 1
            ch["removed_upstream"].append(label(c))
            if drop_removed:
                continue
            base = B[cb[ci]]
        by_anchor.setdefault(anchor, []).append({"pub": c, "base": base, "upstream": False, "deleted": False})
    out = list(by_anchor.get(-1, []))
    for i, r in enumerate(recs):
        out.append(r)
        out.extend(by_anchor.get(i, []))
    return out, st, ch


def write(path: str, text: str):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        _ = f.write(text)


def update_health(status: dict[str, str], fails: dict[str, int], dates: dict[str, str],
                  today: dt.date, full_run: bool):
    yesterday = (today - dt.timedelta(days=1)).isoformat()
    date = today.isoformat()
    for url, result in status.items():
        if result == "alive":
            _ = fails.pop(url, None)
            _ = dates.pop(url, None)
        elif result.startswith("dead") and dates.get(url) != date:
            # Undated legacy counts are carried forward on the first run.
            previous = fails.get(url, 0) if dates.get(url) in (None, yesterday) else 0
            fails[url] = previous + 1
            dates[url] = date
    if full_run:
        for url in fails.keys() - status.keys():
            _ = fails.pop(url)
            _ = dates.pop(url, None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    here = os.path.dirname(os.path.abspath(__file__))
    _ = ap.add_argument("--repo-dir", help="local clone of n86cc/IPTV (default: fetch raw from GitHub main)")
    _ = ap.add_argument("--upstream-dir", help="local iptv-org playlist copies")
    _ = ap.add_argument("--state", help="state dir (default ./state, or .iptv-sync/state with --in-place)")
    _ = ap.add_argument("--out", default=os.path.join(here, "out"))
    _ = ap.add_argument("--in-place", action="store_true", help="CI mode, see above")
    _ = ap.add_argument("--check-links", action="store_true", help="check every stream and leave out dead ones")
    _ = ap.add_argument("--drop-removed", action="store_true", help="delete channels removed upstream")
    _ = ap.add_argument("--pure", action="store_true", help="plain regeneration from upstream")
    _ = ap.add_argument("--only", choices=list(TARGETS), action="append")
    _ = ap.add_argument("--logos-only", action="store_true",
                    help="apply logo-overrides.json to the repo lists + state in place, nothing else")
    a = ap.parse_args(namespace=Arguments())
    if a.pure and a.in_place:
        ap.error("--pure requires a separate output directory to protect state")
    t_start = time.monotonic()
    ov = load_logo_overrides()

    if a.logos_only:
        repo = a.repo_dir or "."
        st_dir = a.state or os.path.join(repo, ".iptv-sync", "state")
        for n in a.only or list(TARGETS):
            for p in (os.path.join(repo, n), os.path.join(st_dir, n + ".base"), os.path.join(st_dir, n + ".hidden")):
                if os.path.exists(p):
                    old = read(p)
                    new = fix_logo_text(old, ov)
                    if new != old:
                        write(p, new)
                        print("logos:", p)
        return

    report_path = os.path.join(a.out, "report.json")
    seed_dir = None
    if a.in_place:
        a.repo_dir = a.repo_dir or "."
        a.out = a.repo_dir
        a.state = a.state or os.path.join(a.repo_dir, ".iptv-sync", "state")
        report_path = os.path.join(a.repo_dir, ".iptv-sync", "report.json")
        seed_dir = os.path.join(a.repo_dir, ".iptv-sync", "seed")
    a.state = a.state or os.path.join(here, "state")
    names = a.only or list(TARGETS)

    hp = os.path.join(a.state, "health.json")
    health: Health = cast(Health, json.loads(read(hp))) if os.path.exists(hp) else {}
    fails = health.get("fails", {})
    dates = health.get("last_failed", {})
    today = dt.datetime.now(ZoneInfo("Europe/Copenhagen")).date()

    lists: dict[str, Playlist] = {}
    up_cache: dict[str, str] = {}

    def up(src: str):
        if src not in up_cache:
            text = load_upstream(src, a.upstream_dir).removeprefix("\ufeff")
            if not text.startswith("#EXTM3U") or "\n#EXTINF:" not in text:
                raise ValueError(f"Empty or invalid playlist: {src}")
            up_cache[src] = text
        return up_cache[src]

    for n in names:
        cfg = TARGETS[n]
        cats, main_g = cfg["cats"], cfg.get("main", "All")
        cur = read(os.path.join(a.repo_dir, n) if a.repo_dir else RAW + n)
        nl = "\r\n" if cur.split("\n", 1)[0].endswith("\r") else "\n"
        uptext, uinfo = up(cfg["src"]), None
        if union := cfg.get("union_from"):
            src2, cat = union
            uptext, uinfo = union_category(uptext, up(src2), cat)
        up_header, U = units_from_upstream(uptext, cats)
        cur_header, C = units_from_target(cur, cats, main_g)
        _ = fix_logos(U, ov)
        _ = fix_logos(C, ov)
        playlist: Playlist = {
            "cfg": cfg, "nl": nl, "header": cur_header, "up_header": up_header,
            "uinfo": uinfo, "hidden_urls": set(), "recs": [], "st": {}, "ch": {},
        }
        if a.pure:
            playlist["recs"] = [{"pub": u, "base": u, "upstream": True, "deleted": False} for u in U]
            playlist["st"], playlist["ch"] = {"upstream": len(U)}, {}
            lists[n] = playlist
            continue
        bp, hdp = os.path.join(a.state, n + ".base"), os.path.join(a.state, n + ".hidden")
        B = fix_logos(units_from_target(read(bp), cats, main_g)[1], ov) if os.path.exists(bp) else list(C)
        H = fix_logos(units_from_target(read(hdp), cats, main_g)[1], ov) if os.path.exists(hdp) else []
        playlist["hidden_urls"] = {u["url"] for u in H}
        if seed_dir and os.path.exists(os.path.join(seed_dir, n)):
            S = fix_logos(units_from_target(read(os.path.join(seed_dir, n)), cats, main_g)[1], ov)
            H.extend(S)
            B.extend(S)  # seeded channels count as known (not his own, not deleted)
            for s in S:
                fails[s["url"]] = max(fails.get(s["url"], 0), 1)
            playlist["seeded"] = len(S)
        recs, st, ch = merge(cfg, C + H, B, U, a.drop_removed)
        st["current"], st["hidden_before"] = len(C), len(H)
        playlist.update(recs=recs, st=st, ch=ch)
        lists[n] = playlist

    # ---- link check over all lists, each URL once
    status: dict[str, str] = {}
    if a.check_links and not a.pure:
        jobs: dict[str, dict[str, str]] = {}
        for playlist in lists.values():
            for r in playlist["recs"]:
                channel = r["pub"]
                if channel is not None and channel["url"] not in jobs:
                    jobs[channel["url"]] = headers_for(channel)
        print(f"checking {len(jobs)} unique stream URLs", flush=True)
        status = check_all(jobs)
        update_health(status, fails, dates, today, set(names) == set(TARGETS))

    report = {}
    for n, playlist in lists.items():
        cfg = playlist["cfg"]
        cats, main_g, gf = cfg["cats"], cfg.get("main", "All"), cfg.get("group_first", False)
        pub: list[Channel] = []
        hidden: list[Channel] = []
        base: list[Channel] = []
        st, ch = playlist["st"], playlist["ch"]
        ch["left_out_dead"], ch["purged"] = [], []
        hidden_urls = playlist["hidden_urls"]
        for r in playlist["recs"]:
            p = r["pub"]
            if p is not None:
                url = p["url"]
                k = fails.get(url, 0)
                was_hidden = url in hidden_urls
                if not a.pure and (k >= HIDE_AFTER or (was_hidden and status.get(url) != "alive")):
                    if (not r["upstream"] and r["base"] is not None and k >= PURGE_AFTER
                            and status.get(url, "").startswith("dead")):
                        ch["purged"].append(label(p))
                        continue
                    hidden.append(p)
                    ch["left_out_dead"].append(f"{label(p)} ({k} nights, {status.get(p['url'], '')})")
                else:
                    pub.append(p)
            if r["base"] is not None:
                base.append(r["base"])
        if not a.pure:
            st["left_out_dead"] = len(hidden)
            st["final"] = len(pub)
            st["purged"] = len(ch["purged"])
            if a.check_links:
                urls = {p["url"] for p in pub + hidden}
                st["urls_dead_tonight"] = sum(1 for u in urls if status.get(u, "").startswith("dead"))
        header = playlist["up_header"] if a.pure else playlist["header"]
        write(os.path.join(a.out, n), render(header, pub, cats, playlist["nl"], main_g, gf, cfg.get("single", False)))
        if a.in_place:
            write(os.path.join(a.state, n + ".base"), render(playlist["header"], base, cats, playlist["nl"], main_g, gf))
            hdp = os.path.join(a.state, n + ".hidden")
            if hidden:
                write(hdp, render(playlist["header"], hidden, cats, playlist["nl"], main_g, gf))
            elif os.path.exists(hdp):
                os.remove(hdp)
            if seed_dir and os.path.exists(os.path.join(seed_dir, n)):
                os.remove(os.path.join(seed_dir, n))
        rep: dict[str, object] = {"stats": st, "changes": ch, "header_up": playlist["up_header"], "header_cur": playlist["header"]}
        if playlist.get("uinfo"):
            rep["union"] = playlist["uinfo"]
        if seeded := playlist.get("seeded"):
            rep["seeded"] = seeded
        report[n] = rep
        print(n, json.dumps(st, ensure_ascii=False))
    if a.in_place and not a.pure:
        os.makedirs(a.state, exist_ok=True)
        with open(hp, "w") as f:
            json.dump({"hide_after": HIDE_AFTER, "fails": dict(sorted(fails.items())),
                       "last_failed": dict(sorted(dates.items()))}, f, indent=0, sort_keys=False)
            _ = f.write("\n")
        if seed_dir and os.path.isdir(seed_dir) and not os.listdir(seed_dir):
            os.rmdir(seed_dir)
    report["_run"] = {"seconds": round(time.monotonic() - t_start), "urls_checked": len(status),
                      "status_counts": {k: v for k, v in sorted(
                          Counter(s.split(":")[0] for s in status.values()).items())}}
    report["_run"]["failure_reasons"] = dict(Counter(
        result.partition(":")[2] for result in status.values() if result.startswith("dead:")
    ))
    os.makedirs(os.path.dirname(report_path) or ".", exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, sort_keys=True)
    print("done in", report["_run"]["seconds"], "s", report["_run"]["status_counts"])


if __name__ == "__main__":
    main()
