"""Find adverts (and unwanted sounds) in podcast downloads by audio fingerprint.

Three ways a stretch of an episode gets cut:

dynamic  Ad hosts (Audioboom, ...) stitch different adverts into every download.
         We download each episode twice; audio that is in one copy but not in
         the other is an inserted advert.
repeat   Audio that also turns up in a *different* episode (of any show) is an
         advert, a promo or a jingle - conversation never repeats exactly.
         The library is the raw fingerprints of the episodes we keep
         (_fingerprints/<slug>/) plus every advert found so far
         (_fingerprints/ads/, kept ADS_DAYS days). This also catches adverts
         that come back identical in both downloads (Acast, Megaphone).
clip     Short sounds in blocklist/*.mp3 are cut wherever they occur
         (e.g. the cockerel at the start of The Bugle).

Fingerprints are 32-bit per frame (Haitsma & Kalker): the sign pattern of
energy differences across 33 bands between 300 and 2000 Hz, ~43 frames/s.
Matching frames are found by hash lookup, then each candidate alignment is
checked by the bit error rate over a sliding window.
"""
import hashlib
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

SR, FRAME, HOP = 5512, 2048, 128
FPS = SR / HOP                      # fingerprint frames per second
FRAME_CENTRE = FRAME / 2 / SR       # frame i is centred at i/FPS + this

MIN_DYNAMIC = 3.0                   # seconds; shorter differences are noise
MIN_REPEAT = 3.0
MAX_REPEAT = 300.0                  # a longer match = the same episode again, not an ad
MERGE_GAP = 2.0                     # join cuts this close together
EDGE = 2.0                          # cuts this close to the start/end extend to it
CLIP_PAD = 0.25                     # extra cut around blocklisted clips
MAX_CUT_FRACTION = 0.4              # more than this = something is wrong, cut only clips
ADS_DAYS = 60

FP_DIR = Path("_fingerprints")
ADS_DIR = FP_DIR / "ads"
BLOCKLIST_DIR = Path("blocklist")


# ---------------------------------------------------------------------
# FINGERPRINTS
# ---------------------------------------------------------------------
def decode(path):
    """Mono 5512 Hz float samples."""
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1",
                          "-ar", str(SR), "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(pcm, np.int16).astype(np.float32)


def fingerprint(x):
    n = max(0, (len(x) - FRAME) // HOP)
    edges = np.round(np.geomspace(300, 2000, 34) * FRAME / SR).astype(int)
    win = np.hanning(FRAME).astype(np.float32)
    energy = np.empty((n, 33), np.float32)
    for c in range(0, n, 8192):
        idx = np.arange(FRAME)[None, :] + HOP * np.arange(c, min(n, c + 8192))[:, None]
        p = np.abs(np.fft.rfft(x[idx] * win, axis=1)) ** 2
        cs = np.concatenate([np.zeros((len(p), 1), np.float32), np.cumsum(p, 1)], 1)
        energy[c:c + len(p)] = cs[:, edges[1:]] - cs[:, edges[:-1]]
    d = energy[:, :-1] - energy[:, 1:]
    bits = (d[1:] - d[:-1]) > 0
    h = (bits.astype(np.uint64) << np.arange(32, dtype=np.uint64)).sum(1)
    return np.concatenate([[0], h]).astype(np.uint32)


def coverage(a, b, win_s=3.0, min_votes=25, max_ber=0.3):
    """Boolean mask over A's frames: is this bit of A's audio also somewhere in B?"""
    mask = np.zeros(len(a), bool)
    if len(a) == 0 or len(b) == 0:
        return mask
    order = np.argsort(b, kind="stable")
    bs = b[order]
    lo = np.searchsorted(bs, a, "left")
    cnt = np.searchsorted(bs, a, "right") - lo
    ok = (cnt > 0) & (cnt <= 8)             # very common hashes (silence) say nothing
    if not ok.any():
        return mask
    c = cnt[ok]
    ia = np.repeat(np.nonzero(ok)[0], c)
    rel = np.arange(len(ia)) - np.repeat(np.cumsum(c) - c, c)
    offsets = order[np.repeat(lo[ok], c) + rel] - ia
    values, votes = np.unique(offsets, return_counts=True)
    w = max(1, int(win_s * FPS))
    best = np.full(len(a), 1.0, np.float32)
    for o in values[votes >= min_votes]:
        i0, i1 = max(0, -o), min(len(a), len(b) - o)
        if i1 - i0 < w:
            continue
        ber = np.bitwise_count(a[i0:i1] ^ b[i0 + o:i1 + o]).astype(np.float32) / 32
        smooth = np.convolve(ber, np.ones(w, np.float32) / w, "same")
        np.minimum(best[i0:i1], smooth, out=best[i0:i1])
    return best < max_ber


def runs(mask):
    """(start, end) frame ranges where mask is True."""
    m = np.concatenate([[0], mask.astype(np.int8), [0]])
    d = np.diff(m)
    return list(zip(np.nonzero(d == 1)[0], np.nonzero(d == -1)[0]))


def concat(fps):
    """One array from many, with random frames between so no window spans two."""
    rng = np.random.default_rng(0)
    parts = []
    for f in fps:
        parts += [f, rng.integers(0, 2**32, 300, dtype=np.uint64).astype(np.uint32)]
    return np.concatenate(parts) if parts else np.zeros(0, np.uint32)


# ---------------------------------------------------------------------
# LIBRARY
# ---------------------------------------------------------------------
def load_library(exclude=()):
    """(episode fingerprints, one array of all known adverts)."""
    exclude = {Path(p) for p in exclude}
    episodes = [np.load(p) for p in sorted(FP_DIR.glob("*/*.npy"))
                if p.parent != ADS_DIR and p not in exclude]
    ads = concat([np.load(p) for p in sorted(ADS_DIR.glob("*.npy"))])
    return episodes, ads


def load_clips():
    clips = []
    for p in sorted(BLOCKLIST_DIR.glob("*.mp3")):
        clips.append((p.stem, fingerprint(decode(p))))
    return clips


def save_ad(fp_segment):
    """Remember an advert found by the two-download comparison."""
    ADS_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(fp_segment.tobytes()).hexdigest()[:12]
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    if not list(ADS_DIR.glob(f"*-{digest}.npy")):
        np.save(ADS_DIR / f"{day}-{digest}.npy", fp_segment)


def expire_ads():
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ADS_DAYS)).strftime("%Y%m%d")
    for p in ADS_DIR.glob("*.npy"):
        if p.name[:8] < cutoff:
            p.unlink()


# ---------------------------------------------------------------------
# FINDING CUTS
# ---------------------------------------------------------------------
def _seconds(frame):
    return frame / FPS + FRAME_CENTRE


def _snap(x, t, reach=0.4):
    """Move a cut point to the quietest 20 ms within +/- reach seconds."""
    w = int(0.02 * SR)
    a, b = max(0, int((t - reach) * SR)), min(len(x), int((t + reach) * SR))
    if b - a < 2 * w:
        return t
    seg = x[a:b] ** 2
    rms = np.convolve(seg, np.ones(w) / w, "valid")
    return (a + int(rms.argmin()) + w // 2) / SR


def find_cuts(x, fp, others=(), episodes=(), ads=None, clips=()):
    """Cuts for one download: list of (start s, end s, why), merged and sorted.

    x, fp    samples and fingerprint of this download
    others   fingerprints of other downloads of the same episode
    episodes fingerprints of other episodes; ads: known adverts (one array)
    clips    [(name, fingerprint)] to cut wherever they occur
    """
    duration = len(x) / SR
    found = []                                  # (start, end, why, fp frames or None)

    for other in others:
        if np.array_equal(other, fp):
            continue                            # identical download: nothing to learn
        here = coverage(fp, other)
        if here.mean() < 0.5:
            print("  → second download doesn't match this one, ignoring it")
            continue
        for a, b in runs(~here):
            if (b - a) / FPS >= MIN_DYNAMIC:
                found.append((a, b, "dynamic"))

    library = list(episodes) + ([ads] if ads is not None and len(ads) else [])
    for lib in library:
        for a, b in runs(coverage(fp, lib)):
            if MIN_REPEAT <= (b - a) / FPS <= MAX_REPEAT:
                found.append((a, b, "repeat"))

    clip_cuts = []
    for name, clip in clips:
        for a, b in runs(coverage(fp, clip, win_s=1.0, min_votes=8)):
            clip_cuts.append((max(0.0, _seconds(a) - CLIP_PAD),
                              min(duration, _seconds(b) + CLIP_PAD), name))

    cuts = [(_snap(x, _seconds(a)), _snap(x, _seconds(b)), why) for a, b, why in found]
    new_ads = [fp[a:b] for a, b, why in found if why == "dynamic"]
    cuts = merge(cuts, duration)
    total = sum(e - s for s, e, _ in cuts)
    if total > MAX_CUT_FRACTION * duration:
        print(f"  → WARNING: would cut {total:.0f} of {duration:.0f} s - "
              "not cutting adverts, only clips")
        cuts, new_ads = [], []
    return merge(cuts + clip_cuts, duration), new_ads


def merge(cuts, duration):
    out = []
    for s, e, why in sorted(cuts):
        if s < EDGE:
            s = 0.0
        if e > duration - EDGE:
            e = duration
        if out and s - out[-1][1] < MERGE_GAP:
            ps, pe, pwhy = out[-1]
            whys = pwhy.split("+") + [w for w in why.split("+") if w not in pwhy.split("+")]
            out[-1] = (ps, max(pe, e), "+".join(whys))
        elif e > s:
            out.append((s, e, why))
    return out


def keep_ranges(cuts, duration):
    """The (start, end) seconds left after the cuts."""
    keep, t = [], 0.0
    for s, e, _ in cuts:
        if s > t:
            keep.append((t, s))
        t = max(t, e)
    if t < duration:
        keep.append((t, duration))
    return keep


def describe(cuts):
    f = lambda t: f"{int(t) // 60}:{t % 60:04.1f}"
    return ", ".join(f"{f(s)}-{f(e)} {why}" for s, e, why in cuts) or "nothing"
