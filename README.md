Grabs some podcasts every night and makes two feeds per show for the Yoto,
served by GitHub Pages:
- `https://bradi.sh/yoto/<slug>/feed.xml` – only the newest episode (the Yoto plays it and stops)
- `https://bradi.sh/yoto/<slug>/catchup.xml` – the older ones (newest first), for catching up

## `podcasts.yml`
Contains definitions of feeds like so:

```yaml
bbc: # from BBC Sounds / iPlayer (downloaded with get_iplayer)
  - name: "Name"
    slug: "hyphen-ated-name"
    pid: "BBC series PID"
    trim: 0  # seconds to cut from the start (optional)
    keep: 3  # episodes kept: 1 in feed.xml, the rest in catchup.xml (optional, default 3)

rss: # from the internets
  - name: "Name"
    slug: "with-hyphens"
    feed: "https://feeds.url.com"  # feed rss
    ads: true   # advert removal (optional; default on for rss, off for bbc)
    copies: 2   # downloads per episode to compare (optional, default 2)
```

## Advert removal (`adcut.py`)
Fixed `trim`s were wrong both ways: the ads move about, and on Private Eye the
120 s trim was cutting two minutes of the show whenever Audioboom served it
without a pre-roll. Instead every episode is fingerprinted (32-bit
Haitsma–Kalker hashes, ~43 per second) and these get cut:

- **dynamic** – each episode is downloaded twice; hosts like Audioboom stitch
  in different adverts each time, so audio in one copy but not the other is an ad.
  Megaphone and Acast give every download from one IP (and every GitHub runner)
  the same adverts, so a machine elsewhere runs `fetch_podcasts.py --alt _alt`
  and pushes the fingerprints to the `alt` branch; the run compares against
  them as one more copy. `alt_wait: 6` holds a new episode back up to 6 h for that.
- **repeat** – 3 s to 5 min of audio that also turns up in a different episode
  (any show) is an advert, promo or jingle. The library is the raw fingerprints
  of the kept episodes (`_fingerprints/<slug>/`) plus every advert found the
  dynamic way (`_fingerprints/ads/`, kept 60 days). This catches the ads that
  come back identical in both downloads (Acast, Megaphone).
- **clip** – each `blocklist/*.mp3` is cut wherever it occurs
  (`cockerel.mp3`: the crow at the start of The Bugle).

Cuts are snapped to the quietest point nearby and joined with a 30 ms crossfade.
Of the downloads, the one with the least left after cutting is used. If the
cuts would remove more than 40 % of an episode, only the clips are cut.
What was cut is in `_data/state.yml` (`cuts`, `raw_seconds`) and the run log.
Bumping `ADCUT_VERSION` in `fetch_podcasts.py` re-cuts every kept episode.
To block another sound: save a 1–3 s MP3 of just that sound in `blocklist/`.

## How it works
- `.github/workflows/download-workflow.yml` runs `fetch_podcasts.py` nightly.
- Each show keeps its newest `keep` episodes in `media/<slug>/`; new ones are
  downloaded, ones that drop off the end are deleted. `_data/state.yml` records them.
- `_feeds/<slug>.xml` holds the newest episode and `_catchups/<slug>.xml` the
  rest; `_layouts/feed.xml` renders both as RSS (catch-up titled "… (catch-up)").
  Each item's guid is the episode's own ID, so the player only sees a new episode
  when there is one.
- Every update replaces `main` with a single fresh commit (force-push), so the
  repo never accumulates old MP3s.
- If one show fails the others still update, and the run is marked failed.

## Icons
`icons/<slug>.png` is each feed's image (channel and every episode), and is the 16x16 Yoto display icon per show (transparent, no black –
black pixels don't light up). Upload one on the Make Your Own card ("Apply to all
tracks"). `python3 icons/draw.py icons` redraws them from the pixel grids in
the script; `preview.png` shows them as the player's LEDs.
