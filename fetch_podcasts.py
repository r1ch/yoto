#!/usr/bin/env python3
"""Fetch the latest few episodes of each podcast in podcasts.yml as small MP3s.

For each show it keeps the newest `keep` episodes (default 3) in
media/<slug>/<episode>.mp3, records them in _data/state.yml and writes two
feed pages (front matter that _layouts/feed.xml turns into RSS):
_feeds/<slug>.xml with only the newest episode (<slug>/feed.xml) and
_catchups/<slug>.xml with the older ones (<slug>/catchup.xml).
Episodes already downloaded are not fetched again; ones that drop out of the
newest `keep` are deleted.

Adverts: for shows with `ads` on (default for RSS) every episode is downloaded
twice and cut with adcut.py (inserted adverts, audio repeated from other
episodes, and blocklist/*.mp3 clips). Runs in two passes so the advert library
holds every show's fingerprints before anything is cut.

Some hosts (Megaphone, Acast) give the same stitch to every download from one
IP address - and to every GitHub runner (same region) - so both copies match
and only repeat detection works. A machine elsewhere (plex, in the UK) runs
`fetch_podcasts.py --alt DIR`: it downloads the episodes the next run will cut
and saves only their fingerprints, pushed to the `alt` branch. The main run
finds them in ALT_DIR and uses each as one more download to compare with.
Shows with `alt_wait: H` hold back a new episode for up to H hours after
publication until its alt fingerprint is there.
"""
import hashlib
import html
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import feedparser
import requests
import yaml
import numpy as np
from pydub import AudioSegment

import adcut

MEDIA_DIR = Path("media")
FEED_DIR = Path("_feeds")
CATCHUP_DIR = Path("_catchups")
STATE_FILE = Path("_data/state.yml")
BOARD_FILE = Path("board.html")   # read by Home Assistant (bedside e-ink board)
ALT_DIR = Path("_alt")            # fingerprints from the alt job (not committed)

DEFAULT_KEEP = 3
DEFAULT_COPIES = 2                # downloads per episode for advert detection
ADCUT_VERSION = 2                 # bump to re-cut every kept episode
# A cut episode's file name and guid carry the version: the Yoto keeps what it
# learnt about an episode (length, partly downloaded audio) by guid, and
# swapping the audio under the same URL and guid made it stop mid-episode
# (2026-12-10, after the v1 re-cut). New audio = new URL + new guid.
HTTP_TIMEOUT = (20, 300)          # connect, read (seconds)
GET_IPLAYER_TIMEOUT = 30 * 60     # one episode download
HEADERS = {"User-Agent": "Mozilla/5.0 (podcast fetcher for a Yoto player)"}

SOUNDS_API = ("https://rms.api.bbc.co.uk/v2/programmes/playable"
              "?container={pid}&sort=sequential&type=episode&limit=20")
BBC_PODCAST_RSS = "https://podcasts.files.bbci.co.uk/{pid}.rss"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------
# STATE
# ---------------------------------------------------------------------
def load_state():
    if STATE_FILE.exists():
        return yaml.safe_load(STATE_FILE.read_text()) or {}
    return {}


def save_state(state):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(yaml.safe_dump(state, sort_keys=True, allow_unicode=True))


def episode_digest(episode_id):
    return hashlib.sha1(episode_id.encode()).hexdigest()[:12]


def episode_file(slug, episode_id, cut=None):
    """Stable, URL-safe file name for an episode (per cut version)."""
    suffix = f"-cut{cut}" if cut else ""
    return MEDIA_DIR / slug / f"{episode_digest(episode_id)}{suffix}.mp3"


def episode_guid(episode_id, cut=None):
    return f"{episode_id}#cut{cut}" if cut else episode_id


def migrate_old_layout(slug, show_state):
    """Old layout: one media/<slug>.mp3 plus last_id/last_pid in the state."""
    if "episodes" in show_state:
        return
    episodes = []
    old_file = MEDIA_DIR / f"{slug}.mp3"
    last_id = show_state.get("last_id")
    if last_id and old_file.exists():
        new_file = episode_file(slug, last_id)
        new_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(old_file, new_file)
        old_meta = {}
        meta_path = FEED_DIR / f"{slug}.xml"
        if meta_path.exists():
            old_meta = next(yaml.safe_load_all(meta_path.read_text()), None) or {}
        episodes.append({
            "id": last_id,
            "title": None,
            "date": str(old_meta.get("date") or now_iso()),
            "file": str(new_file),
            "seconds": int(old_meta.get("length_seconds") or 0),
            "bytes": new_file.stat().st_size,
        })
        print(f"  → Migrated {old_file} to {new_file}")
    show_state.clear()
    show_state["episodes"] = episodes


# ---------------------------------------------------------------------
# AUDIO
# ---------------------------------------------------------------------
def save_as_mp3(source, mp3_path, cuts=()):
    """Convert any audio file to a 64k MP3 without the cut (start, end, why)
    stretches, with 30 ms crossfades at the joins; returns seconds.
    Written next to the target first so a failure leaves the old file."""
    audio = AudioSegment.from_file(source)
    out = None
    for start, end in adcut.keep_ranges(cuts, len(audio) / 1000):
        piece = audio[int(start * 1000):int(end * 1000)]
        if out is None:
            out = piece
        elif len(piece):
            out = out.append(piece, crossfade=min(30, len(out), len(piece)))
    out = out if out is not None else audio[:0]
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = mp3_path.with_suffix(".part")
    out.export(tmp, format="mp3", bitrate="64k")
    tmp.replace(mp3_path)
    return len(out) // 1000


def download_url(url, dest):
    with requests.get(url, headers=HEADERS, timeout=HTTP_TIMEOUT,
                      allow_redirects=True, stream=True) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)


# ---------------------------------------------------------------------
# LISTING: each returns newest-first dicts
#   {id, title, date, fetch: callable(workdir) -> downloaded file path}
# ---------------------------------------------------------------------
def list_bbc(pid):
    """BBC Sounds' list of playable episodes (has titles and dates, and gets
    new episodes before the BBC podcast RSS). Falls back to that RSS."""
    try:
        r = requests.get(SOUNDS_API.format(pid=pid), headers=HEADERS, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        items = []
        for e in r.json().get("data", []):
            ep_pid = e["urn"].split(":")[-1]
            items.append({
                "id": f"urn:bbc:podcast:{ep_pid}",
                "title": (e.get("titles") or {}).get("secondary") or (e.get("titles") or {}).get("primary"),
                "date": (e.get("release") or {}).get("date") or now_iso(),
                "fetch": lambda work, p=ep_pid: fetch_bbc_pid(p, pid, work),
            })
        if items:
            items.sort(key=lambda i: i["date"], reverse=True)
            return items
        print("  → BBC Sounds listed no episodes, trying the podcast RSS")
    except Exception as e:
        print(f"  → BBC Sounds listing failed ({e}), trying the podcast RSS")
    return list_rss(BBC_PODCAST_RSS.format(pid=pid))


def fetch_bbc_pid(ep_pid, series_pid, work):
    """Download one BBC episode with get_iplayer; if that fails, use the
    episode's enclosure from the BBC podcast RSS (if it is in there)."""
    out = work / "iplayer"
    out.mkdir()
    cmd = ["get_iplayer", f"--pid={ep_pid}", "--type=radio", "--force",
           "--nocopyright", f"--output={out}"]
    try:
        subprocess.run(cmd, check=True, timeout=GET_IPLAYER_TIMEOUT,
                       capture_output=True, text=True)
        files = [f for f in out.iterdir() if f.is_file()]
        if files:
            return files[0]
        print("  → get_iplayer produced no file")
    except subprocess.CalledProcessError as e:
        print(f"  → get_iplayer failed (exit {e.returncode}): {(e.stderr or e.stdout or '').strip()[-500:]}")
    except subprocess.TimeoutExpired:
        print("  → get_iplayer timed out")
    except OSError as e:
        print(f"  → get_iplayer could not run: {e}")
    print("  → Trying the BBC podcast RSS instead")
    for item in list_rss(BBC_PODCAST_RSS.format(pid=series_pid)):
        if item["id"] == f"urn:bbc:podcast:{ep_pid}":
            return item["fetch"](work)
    raise RuntimeError(f"{ep_pid}: get_iplayer failed and it is not in the podcast RSS")


def list_rss(feed_url):
    r = requests.get(feed_url, headers=HEADERS, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    items = []
    for entry in feed.entries:
        media_url = None
        for enc in entry.get("enclosures", []):
            if enc.get("href"):
                media_url = enc["href"]
                break
        if not media_url:
            media_url = (entry.get("media_content") or [{}])[0].get("url")
        if not media_url:
            continue
        episode_id = entry.get("id") or entry.get("published") or entry.get("title")
        if not episode_id:
            continue
        published = entry.get("published_parsed") or entry.get("updated_parsed")
        date = (datetime(*published[:6], tzinfo=timezone.utc).isoformat()
                if published else now_iso())
        items.append({
            "id": episode_id,
            "title": entry.get("title"),
            "date": date,
            "fetch": lambda work, u=media_url: fetch_url(u, work),
        })
    items.sort(key=lambda i: i["date"], reverse=True)
    return items


def fetch_url(url, work):
    print(f"  → Downloading {url[:120]}")
    n = 1
    while (work / f"download{n}").exists():
        n += 1
    dest = work / f"download{n}"
    download_url(url, dest)
    return dest


# ---------------------------------------------------------------------
# ONE SHOW
# ---------------------------------------------------------------------
def fingerprint_file(slug, episode_id):
    return adcut.FP_DIR / slug / (episode_digest(episode_id) + ".npy")


def show_options(show, kind):
    ads = bool(show.get("ads", kind == "rss"))
    return {
        "keep": int(show.get("keep", DEFAULT_KEEP)),
        "trim": float(show.get("trim", 0)),
        "ads": ads,
        "copies": int(show.get("copies", DEFAULT_COPIES)) if ads else 1,
        "alt_wait": float(show.get("alt_wait", 0)) if ads else 0,
    }


def download_show(show, kind, state, work, alt_dir=None):
    """Pass 1: list the show and download what needs (re)doing.
    Returns (jobs, errors); each job holds the downloads and their fingerprints.
    With alt_dir: download each once and only save its fingerprint there."""
    name, slug = show["name"], show["slug"]
    opts = show_options(show, kind)
    print(f"Fetching {name}")

    show_state = state.setdefault(slug, {})
    migrate_old_layout(slug, show_state)
    have = {e["id"]: e for e in show_state["episodes"]}

    available = list_bbc(show["pid"]) if kind == "bbc" else list_rss(show["feed"])
    if not available:
        raise RuntimeError("feed lists no episodes")
    newest = available[:opts["keep"]]
    print("  → Newest: " + "; ".join(f"{i['date'][:10]} {i['title']}" for i in newest))

    jobs, errors = [], []
    for item in newest:
        old = have.get(item["id"])
        if old:
            # Refresh title/date from the listing (fills in migrated episodes).
            old["title"] = item["title"] or old["title"]
            old["date"] = item["date"]
            if not opts["ads"] or old.get("adcut") == ADCUT_VERSION:
                continue
            print(f"  → Re-cutting: {item['title']}")
        else:
            print(f"  → New episode: {item['title']} ({item['id']})")
        alt_name = episode_digest(item["id"]) + ".npy"
        if alt_dir is not None:
            if opts["ads"] and not (alt_dir / slug / alt_name).exists():
                try:
                    fp = adcut.fingerprint(adcut.decode(item["fetch"](work)))
                    out = alt_dir / slug / alt_name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    np.save(out, fp)
                except Exception as e:
                    print(f"  → ERROR downloading {item['title']}: {e}")
            continue
        if not old and opts["alt_wait"] and not (ALT_DIR / slug / alt_name).exists():
            age_h = (datetime.now(timezone.utc)
                     - datetime.fromisoformat(item["date"])).total_seconds() / 3600
            if age_h < opts["alt_wait"]:
                print(f"  → Waiting for its alt fingerprint ({age_h:.1f} h old)")
                continue
        try:
            ep_work = Path(tempfile.mkdtemp(dir=work))
            copies = [item["fetch"](ep_work)]
            for _ in range(opts["copies"] - 1):
                try:
                    copies.append(item["fetch"](ep_work))
                except Exception as e:
                    print(f"  → Extra download failed ({e}), carrying on with fewer")
            fps = []
            if opts["ads"]:
                fps = [adcut.fingerprint(adcut.decode(c)) for c in copies]
                fp_path = fingerprint_file(slug, item["id"])
                fp_path.parent.mkdir(parents=True, exist_ok=True)
                np.save(fp_path, fps[0])
                alt = ALT_DIR / slug / fp_path.name
                if alt.exists():
                    print("  → Comparing with the alt runner's download too")
                    fps.append(np.load(alt))
            jobs.append({"show": show, "opts": opts, "item": item,
                         "copies": copies, "fps": fps})
        except Exception as e:
            print(f"  → ERROR downloading {item['title']}: {e}")
            if not old:
                errors.append(item["title"] or item["id"])
    return jobs, errors


def cut_episode(job, state, clips):
    """Pass 2: pick the download with the least left after cutting, write the MP3."""
    show, opts, item = job["show"], job["opts"], job["item"]
    slug = show["slug"]
    print(f"Cutting {show['name']}: {item['title']}")
    trim = [(0.0, opts["trim"], "trim")] if opts["trim"] > 0 else []
    best = None
    if opts["ads"]:
        episodes, ads = adcut.load_library(exclude=[fingerprint_file(slug, item["id"])])
        for i, (path, fp) in enumerate(zip(job["copies"], job["fps"])):
            x = adcut.decode(path)
            duration = len(x) / adcut.SR
            others = job["fps"][:i] + job["fps"][i + 1:]
            cuts, new_ads = adcut.find_cuts(x, fp, others, episodes, ads, clips)
            cuts = adcut.merge(cuts + trim, duration)
            left = sum(e - s for s, e in adcut.keep_ranges(cuts, duration))
            print(f"  → Download {i + 1}: {duration:.0f} s, cut {adcut.describe(cuts)} "
                  f"→ {left:.0f} s")
            if best is None or left < best[0]:
                best = (left, path, cuts, duration)
            for seg in new_ads:
                adcut.save_ad(seg)
    else:
        best = (None, job["copies"][0], trim, None)
    _, path, cuts, duration = best
    cut = ADCUT_VERSION if opts["ads"] else None
    mp3 = episode_file(slug, item["id"], cut)
    seconds = save_as_mp3(path, mp3, cuts)
    episodes = {e["id"]: e for e in state[slug]["episodes"]}
    episodes[item["id"]] = {
        "id": item["id"], "guid": episode_guid(item["id"], cut),
        "title": item["title"], "date": item["date"], "file": str(mp3), "seconds": seconds, "bytes": mp3.stat().st_size,
        **({"adcut": ADCUT_VERSION, "raw_seconds": int(duration),
            "cuts": [[round(s, 1), round(e, 1), why] for s, e, why in cuts]}
           if opts["ads"] else {}),
    }
    state[slug]["episodes"] = list(episodes.values())


def finish_show(show, kind, state):
    """Keep the newest `keep` episodes, delete the rest, write the feed pages."""
    name, slug = show["name"], show["slug"]
    opts = show_options(show, kind)
    show_state = state[slug]
    kept = sorted(show_state["episodes"], key=lambda e: e["date"], reverse=True)[:opts["keep"]]
    show_state["episodes"] = kept
    show_state["checked"] = now_iso()

    # Delete files that dropped out.
    keep_files = {Path(e["file"]) for e in kept}
    keep_fps = {fingerprint_file(slug, e["id"]) for e in kept}
    for folder, wanted in ((MEDIA_DIR / slug, keep_files), (adcut.FP_DIR / slug, keep_fps)):
        if folder.exists():
            for f in folder.iterdir():
                if f not in wanted:
                    print(f"  → Removing old {f}")
                    f.unlink()

    write_feed_page(name, slug, kept)


def write_feed_page(name, slug, episodes):
    """Main feed = newest episode only (the Yoto plays one and stops);
    catch-up feed = the rest."""
    write_page(FEED_DIR, name, slug, episodes[:1], catchup=False)
    write_page(CATCHUP_DIR, name, slug, episodes[1:], catchup=True)


def write_page(folder, name, slug, episodes, catchup):
    meta = {
        "name": name,
        "slug": slug,
        "catchup": catchup,
        "date": episodes[0]["date"] if episodes else now_iso(),
        "episodes": [{
            "id": e.get("guid") or e["id"],
            "title": e["title"] or name,
            "date": e["date"],
            "path": "/" + e["file"],
            "seconds": e["seconds"],
            "bytes": e["bytes"],
        } for e in episodes],
    }
    folder.mkdir(exist_ok=True)
    (folder / f"{slug}.xml").write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n")


def write_board(config, state, failed):
    """board.html: one line per show, newest episode first, for Home Assistant's
    Scrape integration (#run, then #e1, #e2, ...; fields split by '|').
    Lists the episode each main feed actually serves after this run."""
    rows = []
    for kind in ("bbc", "rss"):
        for show in config.get(kind) or []:
            eps = (state.get(show["slug"]) or {}).get("episodes") or []
            if eps:
                e = eps[0]
                rows.append((e["date"], show["name"], e["title"] or show["name"],
                             "failed" if show["name"] in failed else "ok"))
    rows.sort(reverse=True)
    clean = lambda v: html.escape(str(v).replace("|", "/").replace("\n", " "))[:200]
    run = [now_iso(), os.environ.get("GITHUB_RUN_ID", "local"),
           "failed: " + ", ".join(failed) if failed else "ok"]
    lines = [f'<p id="run">{clean(run[0])}|{clean(run[1])}|{clean(run[2])}</p>']
    lines += [f'<p id="e{i}">{"|".join(clean(v) for v in r)}</p>' for i, r in enumerate(rows, 1)]
    BOARD_FILE.write_text("<!doctype html>\n<meta charset=\"utf-8\">\n<title>Yoto board</title>\n"
                          + "\n".join(lines) + "\n")


# ---------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------
def alt_main(out_dir):
    """Fingerprints of a second download from this machine (see top)."""
    config = yaml.safe_load(Path("podcasts.yml").read_text())
    state = load_state()
    for show in config.get("rss") or []:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                download_show(show, "rss", state, Path(tmp), alt_dir=out_dir)
        except Exception as e:
            print(f"ERROR: {show['name']}: {e}")


def main():
    if sys.argv[1:2] == ["--alt"]:
        return alt_main(Path(sys.argv[2]))
    config = yaml.safe_load(Path("podcasts.yml").read_text())
    state = load_state()
    shows = [(kind, show) for kind in ("bbc", "rss") for show in config.get(kind) or []]
    failed = set()
    clips = adcut.load_clips()
    adcut.expire_ads()

    # One failing show (or episode) must not stop the others.
    with tempfile.TemporaryDirectory() as tmp:
        jobs = []
        for kind, show in shows:                    # pass 1: download + fingerprint
            try:
                show_jobs, errors = download_show(show, kind, state, Path(tmp))
                jobs += show_jobs
                if errors:
                    print(f"ERROR: {show['name']}: could not download: {', '.join(errors)}")
                    failed.add(show["name"])
            except Exception as e:
                print(f"ERROR: {show['name']}: {e}")
                failed.add(show["name"])

        for job in jobs:                            # pass 2: cut + write MP3s
            try:
                cut_episode(job, state, clips)
            except Exception as e:
                print(f"ERROR: {job['show']['name']}: cutting {job['item']['title']}: {e}")
                failed.add(job["show"]["name"])
            save_state(state)

    for kind, show in shows:
        if show["slug"] in state:
            finish_show(show, kind, state)
    save_state(state)
    failed = [show["name"] for _, show in shows if show["name"] in failed]
    write_board(config, state, failed)

    if failed:
        print(f"FAILED: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
