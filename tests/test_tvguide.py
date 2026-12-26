"""Unit tests for tvguide: id matching, playlist rewriting and guide filtering."""
import gzip
import io
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tvguide  # noqa: E402

NOW = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)

PLAYLIST = """#EXTM3U
#EXTINF:-1 tvg-id="ESPN.us@SD" tvg-logo="x.png" group-title="Sports",ESPN (1080p)
https://example.com/espn.m3u8
#EXTINF:-1 tvg-id="ESPN.us@HD" group-title="Sports",ESPN HD
https://example.com/espnhd.m3u8
#EXTINF:-1 tvg-id="Unknown.fr@SD" group-title="Sports",Unknown
https://example.com/unknown.m3u8
#EXTINF:-1 group-title="Sports",No Id
https://example.com/noid.m3u8
"""


def _guide(xml):
    return io.BytesIO(gzip.compress(xml.encode("utf-8")))


def test_base_id_strips_feed_suffix():
    assert tvguide.base_id("ESPN.us@SD") == "ESPN.us"
    assert tvguide.base_id("Sky.uk") == "Sky.uk"
    assert tvguide.base_id("") == ""


def test_guide_country_maps_uk_to_gb():
    assert tvguide.guide_country("ESPN.us@SD") == "us"
    assert tvguide.guide_country("SkySports.uk@HD") == "gb"
    assert tvguide.guide_country("NoDot") is None


def test_playlist_countries_are_unique_and_sorted():
    assert tvguide.playlist_countries(PLAYLIST) == ["fr", "us"]


def test_xmltv_time_parses_offset():
    assert tvguide.xmltv_time("20261114133000 +0100") == datetime(2026, 11, 14, 12, 30, tzinfo=timezone.utc)
    assert tvguide.xmltv_time("garbage") is None


def test_in_window_keeps_current_and_upcoming_only():
    h = timedelta(hours=1)
    assert tvguide.in_window(NOW - h, NOW + h, NOW)              # on air now
    assert tvguide.in_window(NOW + 48 * h, NOW + 49 * h, NOW)    # in two days
    assert not tvguide.in_window(NOW - 10 * h, NOW - 9 * h, NOW)  # long finished
    assert not tvguide.in_window(NOW + 100 * h, NOW + 101 * h, NOW)  # beyond 3 days


def test_filter_guide_keeps_matching_channels_case_insensitively():
    xml = """<tv>
<channel id="espn.US"><display-name>ESPN</display-name></channel>
<channel id="Other.us"><display-name>Other</display-name></channel>
<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="espn.US"><title>Live</title></programme>
<programme start="20261101000000 +0000" stop="20261101010000 +0000" channel="espn.US"><title>Old</title></programme>
<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="Other.us"><title>Skip</title></programme>
</tv>"""
    wanted = {"espn.us"}
    channels, programmes = tvguide.filter_guide(_guide(xml), wanted, NOW)
    assert list(channels) == ["espn.us"]
    assert channels["espn.us"].get("id") == "espn.US"
    assert [p.findtext("title") for p in programmes] == ["Live"]


def test_rewrite_playlist_sets_guide_url_and_exact_ids():
    out = tvguide.rewrite_playlist(PLAYLIST, {"espn.us": "espn.US"}, "https://h/guide.xml.gz")
    lines = out.splitlines()
    assert lines[0] == '#EXTM3U x-tvg-url="https://h/guide.xml.gz" url-tvg="https://h/guide.xml.gz"'
    assert out.count('tvg-id="espn.US"') == 2          # SD and HD both point at the guide channel
    assert 'tvg-id="Unknown.fr"' in out                # unmatched: suffix still stripped
    assert "https://example.com/noid.m3u8" in out      # entries without an id are kept as they are
    assert out.count("#EXTINF") == 4


def test_write_guide_is_valid_gzipped_xmltv():
    ch = ET.fromstring('<channel id="espn.US"><display-name>ESPN</display-name></channel>')
    pr = ET.fromstring('<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="espn.US"><title>Live</title></programme>')
    raw = tvguide.write_guide({"espn.us": ch}, [pr])
    root = ET.fromstring(gzip.decompress(raw))
    assert root.tag == "tv"
    assert [c.get("id") for c in root.findall("channel")] == ["espn.US"]
    assert root.find("programme").findtext("title") == "Live"


# --- review fixes -----------------------------------------------------------------------------

def _el(xml):
    return ET.fromstring(xml)


def test_xmltv_time_accepts_missing_offset_and_short_forms():
    assert tvguide.xmltv_time("20261114120000") == datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    assert tvguide.xmltv_time("202611141230") == datetime(2026, 11, 14, 12, 30, tzinfo=timezone.utc)
    assert tvguide.xmltv_time("202611141230 +0100") == datetime(2026, 11, 14, 11, 30, tzinfo=timezone.utc)


def test_programme_without_stop_is_kept():
    xml = """<tv><channel id="A.us"/>
<programme start="20261114120000 +0000" channel="A.us"><title>No stop</title></programme></tv>"""
    _, programmes = tvguide.filter_guide(_guide(xml), {"a.us"}, NOW)
    assert [p.findtext("title") for p in programmes] == ["No stop"]


def test_merge_first_channel_wins_dedups_and_drops_orphans():
    a1 = _el('<channel id="A.us"><display-name>first</display-name></channel>')
    a2 = _el('<channel id="A.us"><display-name>second</display-name></channel>')
    b = _el('<channel id="B.gb"/>')
    pa = '<programme start="20261114120000 +0000" stop="20261114130000 +0000" channel="%s"><title>%s</title></programme>'
    results = [
        ({"a.us": a1}, [_el(pa % ("A.us", "one"))]),
        ({"a.us": a2, "b.gb": b}, [_el(pa % ("a.US", "one")),          # duplicate, other case
                                    _el(pa % ("B.gb", "bee")),
                                    _el(pa % ("C.fr", "orphan"))]),   # no <channel> anywhere
    ]
    channels, programmes = tvguide.merge(results)
    assert channels["a.us"].findtext("display-name") == "first"
    assert sorted(p.findtext("title") for p in programmes) == ["bee", "one"]
    assert {p.get("channel") for p in programmes} == {"A.us", "B.gb"}  # spelled like its <channel>


def test_write_guide_sorts_by_real_time_not_string():
    ch = _el('<channel id="A.us"/>')
    late = _el('<programme start="20261114120000 +0000" stop="20261114130000 +0000" channel="A.us"><title>late</title></programme>')
    early = _el('<programme start="20261114123000 +0100" stop="20261114130000 +0100" channel="A.us"><title>early</title></programme>')
    root = ET.fromstring(gzip.decompress(tvguide.write_guide({"a.us": ch}, [late, early])))
    assert [p.findtext("title") for p in root.findall("programme")] == ["early", "late"]


def test_rewrite_playlist_handles_bom_and_odd_line_separators():
    text = "\ufeff" + PLAYLIST.replace("ESPN (1080p)", "ESPN\u2028(1080p)")
    out = tvguide.rewrite_playlist(text, {}, "https://h/g.xml")
    assert out.count("#EXTM3U") == 1                    # BOM stripped, no second header
    assert out.count("#EXTINF") == 4 and "https://example.com/espn.m3u8" in out
    assert "ESPN\u2028(1080p)" in out                  # name not split off its stream line


def test_rewrite_playlist_skips_ids_with_quotes():
    out = tvguide.rewrite_playlist(PLAYLIST, {"espn.us": 'bad"id'}, "https://h/g.xml")
    assert 'bad"id' not in out and 'tvg-id="ESPN.us"' in out


def test_check_publishable_refuses_empty_or_thin_results():
    import pytest
    with pytest.raises(SystemExit):
        tvguide.check_publishable(total=0, with_programmes=0)
    with pytest.raises(SystemExit):
        tvguide.check_publishable(total=500, with_programmes=tvguide.MIN_CHANNELS_WITH_GUIDE - 1)
    tvguide.check_publishable(total=500, with_programmes=tvguide.MIN_CHANNELS_WITH_GUIDE)


def test_fetch_returns_none_on_404_and_retries_then_raises_on_5xx(monkeypatch):
    import urllib.error
    calls = []

    def fake(req, timeout):
        calls.append(req.full_url)
        code = 404 if "missing" in req.full_url else 503
        raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)

    monkeypatch.setattr(tvguide.urllib.request, "urlopen", fake)
    monkeypatch.setattr(tvguide.time, "sleep", lambda s: None)
    assert tvguide.fetch("https://h/missing") is None
    import pytest
    with pytest.raises(RuntimeError):
        tvguide.fetch("https://h/flaky")
    assert len([c for c in calls if "flaky" in c]) == tvguide.FETCH_ATTEMPTS


def test_filter_guide_repairs_bare_ampersands_but_keeps_real_entities():
    # iptv-epg.org shipped epg-ae.xml.gz on 2026-12-25 with "Harry & Meghan" unescaped.
    xml = """<tv>
<channel id="a.us"><display-name>A &amp; B</display-name></channel>
<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="a.us"><title>Harry & Meghan</title><desc>R&B &#38; soul &#x26; more &lt;3 & co</desc></programme>
</tv>"""
    channels, programmes = tvguide.filter_guide(_guide(xml), {"a.us"}, NOW)
    assert channels["a.us"].findtext("display-name") == "A & B"
    assert programmes[0].findtext("title") == "Harry & Meghan"
    assert programmes[0].findtext("desc") == "R&B & soul & more <3 & co"


def test_filter_guide_still_refuses_other_broken_xml():
    xml = "<tv><programme channel=\"a.us\"><title>unclosed</programme></tv>"
    try:
        tvguide.filter_guide(_guide(xml), {"a.us"}, NOW)
    except ET.ParseError:
        return
    raise AssertionError("broken XML was accepted")


def test_ampersand_fixer_keeps_an_entity_split_across_pieces_intact():
    raw = io.BufferedReader(io.BytesIO(b"<t>a &amp; b & c</t>"))
    fixer = tvguide.AmpersandFixer(raw)
    fixer.CHUNK = 5   # forces a cut in the middle of "&amp;"
    out = io.BufferedReader(fixer).read()
    assert out == b"<t>a &amp; b &amp; c</t>"


def test_build_skips_and_reports_a_country_whose_guide_is_unreadable(monkeypatch, tmp_path):
    # iptv-epg.org shipped epg-by.xml.gz on 2026-12-25 with raw <br> tags inside <desc>.
    playlist = """#EXTM3U
#EXTINF:-1 tvg-id="Good.us@SD" group-title="Sports",Good
https://example.com/good.m3u8
#EXTINF:-1 tvg-id="Bad.by@SD" group-title="Sports",Bad
https://example.com/bad.m3u8
"""
    good = """<tv><channel id="Good.us"><display-name>Good</display-name></channel>
<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="Good.us"><title>Live</title></programme></tv>"""
    bad = """<tv><channel id="Bad.by"><display-name>Bad</display-name></channel>
<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="Bad.by"><desc>one<br> two</desc></programme></tv>"""

    def fake_fetch(url, timeout=120):
        if url == tvguide.PLAYLIST_URL:
            return playlist.encode()
        if url == tvguide.GUIDE_URL.format(country="us"):
            return gzip.compress(good.encode())
        if url == tvguide.GUIDE_URL.format(country="by"):
            return gzip.compress(bad.encode())
        return None

    monkeypatch.setattr(tvguide, "fetch", fake_fetch)
    monkeypatch.setattr(tvguide, "MIN_CHANNELS_WITH_GUIDE", 1)
    stats = tvguide.build(str(tmp_path), "https://h/tv-guide", now=NOW)
    assert stats["guide_channels"] == 1
    assert list(stats["countries_with_unreadable_guide"]) == ["by"]
    assert "mismatched tag" in stats["countries_with_unreadable_guide"]["by"]
    assert (tmp_path / "guide.xml").read_bytes().count(b"<programme") == 1


def test_build_still_refuses_when_unreadable_guides_leave_too_few_channels(monkeypatch, tmp_path):
    playlist = '#EXTM3U\n#EXTINF:-1 tvg-id="Bad.by@SD",Bad\nhttps://example.com/b.m3u8\n'
    monkeypatch.setattr(tvguide, "fetch", lambda url, timeout=120:
                        playlist.encode() if url == tvguide.PLAYLIST_URL
                        else gzip.compress(b"<tv><x></tv>"))
    import pytest
    with pytest.raises(SystemExit):
        tvguide.build(str(tmp_path), "https://h/tv-guide", now=NOW)
    assert not (tmp_path / "guide.xml").exists()


def test_build_skips_a_country_whose_guide_is_over_the_size_limit(monkeypatch, tmp_path):
    # iptv-epg.org's epg-us.xml.gz grew from 72 MB to 365 MB on 2026-12-26.
    playlist = """#EXTM3U
#EXTINF:-1 tvg-id="Good.de@SD",Good
https://example.com/good.m3u8
#EXTINF:-1 tvg-id="Huge.us@SD",Huge
https://example.com/huge.m3u8
"""
    good = """<tv><channel id="Good.de"><display-name>Good</display-name></channel>
<programme start="20261114113000 +0000" stop="20261114130000 +0000" channel="Good.de"><title>Live</title></programme></tv>"""

    def fake_fetch(url, timeout=120):
        if url == tvguide.PLAYLIST_URL:
            return playlist.encode()
        if url == tvguide.GUIDE_URL.format(country="us"):
            raise tvguide.TooLarge("%s is larger than %d bytes" % (url, tvguide.MAX_DOWNLOAD))
        return gzip.compress(good.encode())

    monkeypatch.setattr(tvguide, "fetch", fake_fetch)
    monkeypatch.setattr(tvguide, "MIN_CHANNELS_WITH_GUIDE", 1)
    stats = tvguide.build(str(tmp_path), "https://h/tv-guide", now=NOW)
    assert list(stats["countries_with_unreadable_guide"]) == ["us"]
    assert "larger than" in stats["countries_with_unreadable_guide"]["us"]
    assert stats["guide_channels"] == 1


def test_fetch_raises_too_large_for_an_oversized_download(monkeypatch):
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tvguide, "MAX_DOWNLOAD", 4)
    monkeypatch.setattr(tvguide.urllib.request, "urlopen", lambda req, timeout: Resp(b"123456"))
    import pytest
    with pytest.raises(tvguide.TooLarge):
        tvguide.fetch("https://h/big")
