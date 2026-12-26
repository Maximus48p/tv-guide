#!/usr/bin/env python3
"""Build a free-to-air sports playlist with a matching XMLTV guide, for GitHub Pages.

The playlist comes from iptv-org (public free-to-air streams), the programme data from
iptv-epg.org, which uses iptv-org's channel ids without the "@feed" suffix. The script keeps only
the channels in the playlist and a three-day window, rewrites the playlist's tvg-id values so they
match the guide exactly, and points the playlist header at the guide. Standard library only.

    python3 tvguide.py --out site --base-url https://maximus48p.github.io/tv-guide
"""
import argparse
import gzip
import http.client
import io
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

PLAYLIST_URL = "https://iptv-org.github.io/iptv/categories/sports.m3u"
GUIDE_URL = "https://iptv-epg.org/files/epg-{country}.xml.gz"
KEEP_BEFORE = timedelta(hours=2)   # programmes that ended up to 2 hours ago stay, for "what was on"
KEEP_AFTER = timedelta(days=3)     # and up to three days ahead: enough for a TV, small for a 2017 set
COUNTRY_ALIASES = {"uk": "gb"}     # iptv-org writes .uk, iptv-epg.org names the file epg-gb
USER_AGENT = "tv-guide-builder/1.0 (+https://github.com/Maximus48p/tv-guide)"
FETCH_ATTEMPTS = 3
MAX_DOWNLOAD = 250 * 1024 * 1024        # one compressed file; a bigger one is skipped (epg-us: 365 MB, 2026-12-26)
MAX_DECOMPRESSED = 4 * 1024 * 1024 * 1024
MIN_CHANNELS_WITH_GUIDE = 100           # fewer than this means a source broke: keep yesterday's site
CLEAR_EVERY = 5000                      # iterparse: drop parsed-and-discarded elements this often
TVG_ID = re.compile(r'tvg-id="([^"]*)"')
DIGITS = re.compile(r"^(\d{8,14})\s*([+-]\d{4})?")


def base_id(tvg_id):
    """iptv-org's channel id without the feed suffix: "ESPN.us@SD" -> "ESPN.us"."""
    return tvg_id.split("@", 1)[0]


def guide_country(tvg_id):
    """The iptv-epg.org country code for a channel id, or None when the id has no country."""
    ident = base_id(tvg_id)
    if "." not in ident:
        return None
    code = ident.rsplit(".", 1)[1].lower()
    return COUNTRY_ALIASES.get(code, code)


def playlist_ids(text):
    """Every tvg-id in an M3U playlist, in order (empty ids left out)."""
    return [m for m in TVG_ID.findall(text) if m]


def playlist_countries(text):
    """The sorted, unique guide countries the playlist's channels belong to."""
    return sorted({c for c in (guide_country(i) for i in playlist_ids(text)) if c})


def xmltv_time(value):
    """An XMLTV timestamp as an aware UTC datetime, or None.

    Accepts "YYYYMMDDhhmmss +hhmm" and the shorter forms XMLTV allows; no offset means UTC.
    """
    m = DIGITS.match((value or "").strip())
    if not m:
        return None
    digits = m.group(1).ljust(14, "0")
    try:
        when = datetime.strptime(digits, "%Y%m%d%H%M%S")
        offset = datetime.strptime(m.group(2), "%z").tzinfo if m.group(2) else timezone.utc
    except ValueError:
        return None
    return when.replace(tzinfo=offset).astimezone(timezone.utc)


def in_window(start, stop, now):
    """True when a programme is on air, or starts within KEEP_AFTER, or ended within KEEP_BEFORE."""
    return stop >= now - KEEP_BEFORE and start <= now + KEEP_AFTER


class CappedReader(io.RawIOBase):
    """A file wrapper that refuses to yield more than `limit` bytes (guards against a gzip bomb)."""

    def __init__(self, raw, limit):
        self.raw, self.left = raw, limit

    def readable(self):
        return True

    def readinto(self, buf):
        data = self.raw.read(min(len(buf), self.left + 1))
        if len(data) > self.left:
            raise ValueError("decompressed guide is larger than %d bytes" % MAX_DECOMPRESSED)
        self.left -= len(data)
        buf[:len(data)] = data
        return len(data)


# A "&" that does not start an entity, e.g. "Harry & Meghan". XML forbids it, but iptv-epg.org
# has shipped files with it (epg-ae, 2026-12-25). This works around their mistake, fixed while
# streaming; every other XML error still stops the build.
BARE_AMPERSAND = re.compile(rb"&(?!(?:[A-Za-z][A-Za-z0-9._-]*|#[0-9]+|#[xX][0-9A-Fa-f]+);)")


class AmpersandFixer(io.RawIOBase):
    """A file wrapper that escapes bare ampersands (see BARE_AMPERSAND) as it reads."""

    CHUNK = 1 << 20     # a guide written as one long line is still read in bounded pieces
    LONGEST_ENTITY = 32

    def __init__(self, raw):
        self.raw, self.pending, self.carry = raw, b"", b""

    def readable(self):
        return True

    def _next_piece(self):
        piece = self.carry + self.raw.readline(self.CHUNK)
        self.carry = b""
        if piece and not piece.endswith(b"\n"):
            amp = piece.rfind(b"&", -self.LONGEST_ENTITY)
            if amp >= 0 and b";" not in piece[amp:]:
                more = self.raw.peek(1)[:1] if hasattr(self.raw, "peek") else b""
                if more:   # the entity may continue in the next piece: keep it together
                    piece, self.carry = piece[:amp], piece[amp:]
        return piece

    def readinto(self, buf):
        while not self.pending:
            piece = self._next_piece()
            if not piece:
                if not self.carry:
                    return 0
                continue
            self.pending = BARE_AMPERSAND.sub(b"&amp;", piece)
        n = min(len(buf), len(self.pending))
        buf[:n] = self.pending[:n]
        self.pending = self.pending[n:]
        return n


def filter_guide(stream, wanted, now):
    """Read one gzipped XMLTV file and keep only the wanted channels and their programmes.

    `wanted` holds lower-case base ids. Returns ({lower id: channel element}, [programme elements]),
    each channel keeping the id exactly as the guide spells it.
    """
    channels, programmes = {}, []
    root, seen = None, 0
    with gzip.open(stream) as unzipped:
        capped = io.BufferedReader(CappedReader(unzipped, MAX_DECOMPRESSED))
        source = io.BufferedReader(AmpersandFixer(capped))
        for event, elem in ET.iterparse(source, events=("start", "end")):
            if event == "start":
                if root is None:
                    root = elem
                continue
            if elem.tag == "channel":
                key = (elem.get("id") or "").lower()
                if key in wanted and key not in channels:
                    channels[key] = elem
            elif elem.tag == "programme":
                key = (elem.get("channel") or "").lower()
                start = xmltv_time(elem.get("start"))
                stop = xmltv_time(elem.get("stop")) or start
                if key in wanted and start and in_window(start, stop, now):
                    programmes.append(elem)
            else:
                continue
            seen += 1
            if root is not None and seen % CLEAR_EVERY == 0:
                root.clear()   # kept elements live on in our lists; the rest can go
    return channels, programmes


def merge(results):
    """Combine per-file results: first <channel> wins, programmes de-duplicated by channel and start,
    programmes without a <channel> anywhere dropped, and each programme's channel attribute spelled
    exactly like its <channel id> (players match case-sensitively)."""
    channels, programmes, seen = {}, [], set()
    for found, _ in results:
        for key, elem in found.items():
            channels.setdefault(key, elem)
    for _, progs in results:
        for prog in progs:
            key = (prog.get("channel") or "").lower()
            start = xmltv_time(prog.get("start"))
            if key not in channels or (key, start) in seen:
                continue
            seen.add((key, start))
            prog.set("channel", channels[key].get("id"))
            programmes.append(prog)
    return channels, programmes


def _split_lines(text):
    """Lines split on newline only: str.splitlines also breaks on U+2028 and other separators,
    which would cut a channel name off its stream address."""
    return [line.rstrip("\r") for line in text.split("\n")]


def rewrite_playlist(text, idmap, guide_url):
    """Point the header at the guide and set each tvg-id to the guide's exact spelling.

    Channels with no guide entry keep their id without the feed suffix.
    """
    def fix(match):
        ident = base_id(match.group(1))
        exact = idmap.get(ident.lower(), ident)
        return 'tvg-id="%s"' % (ident if '"' in exact else exact)

    text = text.lstrip("﻿")
    header = '#EXTM3U x-tvg-url="%s" url-tvg="%s"' % (guide_url, guide_url)
    body = [TVG_ID.sub(fix, line) if line.startswith("#EXTINF") else line
            for line in _split_lines(text) if not line.startswith("#EXTM3U")]
    while body and body[-1] == "":
        body.pop()
    return "\n".join([header] + body) + "\n"


def write_guide(channels, programmes):
    """One gzipped XMLTV document with the kept channels and programmes, in time order."""
    root = ET.Element("tv", {"generator-info-name": "tv-guide (iptv-org playlist, iptv-epg.org data)"})
    for key in sorted(channels):
        root.append(channels[key])
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for prog in sorted(programmes, key=lambda p: ((p.get("channel") or "").lower(),
                                                  xmltv_time(p.get("start")) or epoch)):
        root.append(prog)
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return gzip.compress(data, mtime=0)


def check_publishable(total, with_programmes):
    """Refuse to publish an empty playlist or a guide so thin that a source has clearly broken.

    Pages keeps serving the previous build when this one fails."""
    if not total:
        raise SystemExit("the playlist has no channels: refusing to publish")
    if with_programmes < MIN_CHANNELS_WITH_GUIDE:
        raise SystemExit("only %d channels have programmes (minimum %d): refusing to publish"
                         % (with_programmes, MIN_CHANNELS_WITH_GUIDE))


class TooLarge(RuntimeError):
    """A download went over MAX_DOWNLOAD."""


def fetch(url, timeout=120):
    """GET a URL. Returns None on 404 (normal: not every country has a guide file); retries
    server errors, timeouts and cut-off downloads, then raises RuntimeError."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last = None
    for attempt in range(FETCH_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(MAX_DOWNLOAD + 1)
                if len(data) > MAX_DOWNLOAD:
                    raise TooLarge("%s is larger than %d bytes" % (url, MAX_DOWNLOAD))
                return data
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            last = err
        except (urllib.error.URLError, socket.timeout, http.client.IncompleteRead, ConnectionError) as err:
            last = err
        time.sleep(5 * (attempt + 1))
    raise RuntimeError("%s failed after %d attempts: %s" % (url, FETCH_ATTEMPTS, last))


def build(out_dir, base_url, now=None):
    """Download everything, write the site, and return the coverage figures.

    A missing, oversized or unreadable country file is skipped and listed in stats.json; any other failure,
    or too few channels with programmes, stops the build so a broken guide never goes online."""
    now = now or datetime.now(timezone.utc)
    data = fetch(PLAYLIST_URL)
    if data is None:
        raise SystemExit("the iptv-org playlist is gone (404)")
    playlist = data.decode("utf-8-sig")
    wanted = {base_id(i).lower() for i in playlist_ids(playlist)}

    results, missing, unreadable = [], [], {}
    for country in playlist_countries(playlist):
        try:
            raw = fetch(GUIDE_URL.format(country=country))
        except TooLarge as err:
            print("skipping %s: %s" % (country, err), file=sys.stderr)
            unreadable[country] = str(err)
            continue
        if raw is None:
            missing.append(country)
            continue
        try:
            results.append(filter_guide(io.BytesIO(raw), wanted, now))
        except (OSError, EOFError, ET.ParseError, ValueError) as err:
            # One country's broken file must not stop the whole guide; check_publishable
            # still refuses a guide that is too thin, and stats.json names what was skipped.
            print("skipping %s: guide is unreadable: %s" % (country, err), file=sys.stderr)
            unreadable[country] = str(err)

    channels, programmes = merge(results)
    with_programmes = {(p.get("channel") or "").lower() for p in programmes}
    channels = {k: v for k, v in channels.items() if k in with_programmes}
    idmap = {key: elem.get("id") for key, elem in channels.items()}
    ids = playlist_ids(playlist)
    matched = sum(1 for i in ids if base_id(i).lower() in idmap)
    check_publishable(len(ids), len(channels))

    guide_url = base_url.rstrip("/") + "/guide.xml"   # uncompressed: some TV players can't gunzip
    guide = write_guide(channels, programmes)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "guide.xml.gz"), "wb") as f:
        f.write(guide)
    with open(os.path.join(out_dir, "guide.xml"), "wb") as f:
        f.write(gzip.decompress(guide))
    with open(os.path.join(out_dir, "sports.m3u"), "w", encoding="utf-8") as f:
        f.write(rewrite_playlist(playlist, idmap, guide_url))
    stats = {
        "built": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "playlist_entries": len(ids),
        "entries_with_guide": matched,
        "coverage_percent": round(100 * matched / len(ids), 1),
        "guide_channels": len(channels),
        "programmes": len(programmes),
        "countries_without_guide_file": missing,
        "countries_with_unreadable_guide": unreadable,
    }
    with open(os.path.join(out_dir, "stats.json"), "w") as f:
        json.dump(stats, f, indent=2)
    with open(os.path.join(out_dir, "index.html"), "w") as f:
        f.write(
            "<!doctype html><meta charset=utf-8><title>tv-guide</title>"
            "<h1>tv-guide</h1><p>Free-to-air sports playlist with a matching TV guide.</p><ul>"
            "<li><a href=sports.m3u>sports.m3u</a> (playlist, guide address in its header)</li>"
            "<li><a href=guide.xml>guide.xml</a> / <a href=guide.xml.gz>guide.xml.gz</a> (XMLTV)</li>"
            "<li><a href=stats.json>stats.json</a> (built %s, %s%% of channels have a guide)</li></ul>"
            % (stats["built"], stats["coverage_percent"]))
    return stats


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", default="site", help="output folder (default: site)")
    p.add_argument("--base-url", required=True, help="where the site is published, for the guide link")
    args = p.parse_args(argv)
    print(json.dumps(build(args.out, args.base_url), indent=2))


if __name__ == "__main__":
    sys.exit(main())
