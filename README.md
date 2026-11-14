# tv-guide

A free-to-air **sports playlist with a matching TV guide**, rebuilt every night and published at
<https://maximus48p.github.io/tv-guide/>.

| File | What it is |
|---|---|
| [`sports.m3u`](https://maximus48p.github.io/tv-guide/sports.m3u) | The playlist. Its header points at the guide (`x-tvg-url`), so most players pick the guide up by themselves |
| [`guide.xml.gz`](https://maximus48p.github.io/tv-guide/guide.xml.gz) / [`guide.xml`](https://maximus48p.github.io/tv-guide/guide.xml) | XMLTV guide, three days ahead, only the playlist's channels |
| [`stats.json`](https://maximus48p.github.io/tv-guide/stats.json) | When it was built and how many channels have a guide |

## Where it comes from

- **Channels:** [iptv-org](https://github.com/iptv-org/iptv) `categories/sports.m3u`: publicly available
  free-to-air streams. This repository hosts no video, only the playlist and the schedule.
- **Programmes:** [iptv-epg.org](https://iptv-epg.org), which keys its guides by iptv-org channel ids
  without the `@feed` suffix. The build strips that suffix from the playlist so the ids match exactly.
- **Coverage:** about 37 % of the playlist's channels have a guide (Nov 2026). The rest have no source
  on iptv-epg.org; iptv-org's own grabber could raise that to roughly 61 %.

## How it works

`tvguide.py` (standard library only) downloads the playlist, fetches the guide file of each country the
channels belong to, streams through it keeping only those channels and a window from two hours back to
three days ahead, writes `guide.xml(.gz)`, and rewrites the playlist. The GitHub Action in
`.github/workflows/build.yml` runs the tests and the build every night at 04:17 UTC and publishes `site/`
to GitHub Pages. A build that matches no programmes at all fails instead of publishing an empty guide.

```sh
python3 tvguide.py --out site --base-url https://maximus48p.github.io/tv-guide   # build locally
python3 -m pytest -q                                                             # tests
```

Used by the household TVs: a Samsung (Chouette TV) and a Mi Box (TiviMate).
