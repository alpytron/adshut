# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Alpar Sandor
"""Loading recorder data and turning zone fingerprints into features that survive camera changes.

A fingerprint record is (epoch, uint8[9][16][3] zone means of Y, Cb, Cr). Raw values depend on
camera exposure and white balance, so features compare each zone with the rest of its frame:

  luma:   zone Y minus the frame's mean Y, divided by the frame's Y spread (pattern of light and
          dark, invariant to brightness and contrast changes)
  chroma: zone Cb, Cr minus the frame's mean Cb, Cr (pattern of colour, invariant to a white
          balance shift), on a fixed scale

Two frames match when their feature vectors correlate. Frames with almost no spatial structure
(black, single colour) carry little information; `weight` says how much each frame counts.
"""
import json
import os
from datetime import datetime

import numpy as np

# Data directory: $ADSHUT_DATA, default ~/.local/share/adshut
DATA = os.path.expanduser(os.environ.get("ADSHUT_DATA") or "~/.local/share/adshut")
RATE = 5.0                      # timeline grid, frames per second
REC = np.dtype([("t", "<f8"), ("z", "u1", (9, 16, 3))])
CHROMA_SCALE = 1 / 12.0         # chroma deviations of ~12 levels count like one luma std
MIN_SPREAD = 6.0                # luma std (levels) below which a frame is treated as featureless


def load_records(day=None, data=DATA):
    days = [day] if day else sorted(f[:-4] for f in os.listdir(os.path.join(data, "fp")) if f.endswith(".bin"))
    parts = [np.fromfile(os.path.join(data, "fp", d + ".bin"), dtype=REC) for d in days]
    return np.concatenate(parts) if parts else np.zeros(0, REC)


def load_events(data=DATA):
    with open(os.path.join(data, "events.jsonl")) as f:
        return [json.loads(line) for line in f if line.strip()]


FEATURE_BLOCK = 20000   # frames per block: a whole day at once needs several GB of temporaries


def features(z):
    """(n, 9, 16, 3) uint8 -> (n, 432) float32 features and (n,) weights in 0..1."""
    n, dim = len(z), int(np.prod(z.shape[1:]))
    if not n:   # a day without recordings; reshape(0, -1, ...) cannot infer the size
        return np.zeros((0, dim), np.float32), np.zeros(0, np.float32)
    if n > FEATURE_BLOCK:
        feat, weight = np.empty((n, dim), np.float32), np.empty(n, np.float32)
        for a in range(0, n, FEATURE_BLOCK):
            feat[a:a + FEATURE_BLOCK], weight[a:a + FEATURE_BLOCK] = features(z[a:a + FEATURE_BLOCK])
        return feat, weight
    z = z.astype(np.float32).reshape(len(z), -1, 3)
    y = z[:, :, 0]
    ym = y.mean(axis=1, keepdims=True)
    ys = y.std(axis=1, keepdims=True)
    luma = (y - ym) / np.maximum(ys, MIN_SPREAD)
    chroma = (z[:, :, 1:] - z[:, :, 1:].mean(axis=1, keepdims=True)) * CHROMA_SCALE
    f = np.concatenate([luma, chroma.reshape(len(z), -1)], axis=1)
    f /= np.maximum(np.linalg.norm(f, axis=1, keepdims=True), 1e-6)
    weight = np.clip(ys[:, 0] / (2 * MIN_SPREAD), 0, 1)
    return f.astype(np.float32), weight.astype(np.float32)


class Timeline:
    """Fingerprints resampled onto a fixed RATE grid; grid points without a frame are invalid.

    Attributes: t0 (epoch of index 0), feat (n, d), weight (n,), valid (n,) bool, zones (n, 9, 16, 3).
    """

    def __init__(self, records, max_gap=0.6):
        t = records["t"]
        self.t0 = float(t[0]) if len(t) else 0.0
        self.valid, self.zones, self.feat, self.weight = grid_arrays(t, records["z"], self.t0, 0, max_gap)

    def __len__(self):
        return len(self.valid)

    def index(self, epoch):
        return int(round((epoch - self.t0) * RATE))

    def time(self, i):
        return self.t0 + i / RATE

    def hms(self, i):
        return datetime.fromtimestamp(self.time(i)).strftime("%H:%M:%S.%f")[:10]



def grid_arrays(t, z, t0, start, max_gap=0.6):
    """valid, zones, feat, weight for grid indices start.. of records (t sorted, z zones) on the
    RATE grid that begins at t0; grid points without a frame within max_gap/2 are invalid."""
    n = int(np.ceil((t[-1] - t0) * RATE)) + 1 if len(t) else 0
    grid = t0 + np.arange(start, n) / RATE
    idx = np.clip(np.searchsorted(t, grid), 1, max(len(t) - 1, 1))
    left = idx - 1
    nearest = np.where(np.abs(t[left] - grid) <= np.abs(t[idx] - grid), left, idx) if len(t) else idx
    valid = np.abs(t[nearest] - grid) <= max_gap / 2 + 0.5 / RATE if len(t) else np.zeros(0, bool)
    zones = z[nearest] if len(t) else np.zeros((0, 9, 16, 3), np.uint8)
    feat, weight = features(zones)
    weight[~valid] = 0
    feat[~valid] = 0
    return valid, zones, feat, weight


def day_files(day, sources):
    return [p for p in (os.path.join(d, "fp", day + ".bin") for d in sources) if os.path.exists(p)]


def day_stamp(day, sources):
    """Changes whenever a recording of the day grows (fingerprint files are append-only).
    Sizes per source in order, not paths, so a cache stays valid when the data is moved."""
    return "+".join("%d" % (os.path.getsize(os.path.join(d, "fp", day + ".bin"))
                            if os.path.exists(os.path.join(d, "fp", day + ".bin")) else -1) for d in sources)


# Day cache (format 2): raw arrays, memory-mapped when read. Features are stored as float16
# (half the disk and page cache; correlations of unit vectors lose ~1e-3) and converted to
# float32 block by block where they are multiplied. A day that only grew is extended in place:
# features are computed for the new grid points only (plus a small overlap) and appended.
CACHE_FORMAT = 2
CACHE_PARTS = (("feat", np.float16, (432,)), ("weight", np.float32, ()), ("valid", np.bool_, ()),
               ("zones", np.uint8, (9, 16, 3)))
APPEND_OVERLAP = 5      # grid points recomputed at the old end (nearest-frame choice may change)


def _cache_load(prefix, meta):
    tl = Timeline.__new__(Timeline)
    tl.t0 = meta["t0"]
    for name, dtype, shape in CACHE_PARTS:
        setattr(tl, name, np.memmap(prefix + "." + name, dtype=dtype, mode="r", shape=(meta["n"],) + shape))
    return tl


def _cache_write(prefix, arrays, start, n, meta):
    """Writes grid points start..n-1 (truncating whatever follows start), then the metadata."""
    for (name, dtype, shape), arr in zip(CACHE_PARTS, arrays):
        path = prefix + "." + name
        row = int(np.dtype(dtype).itemsize * int(np.prod(shape or (1,))))
        mode = "r+b" if start and os.path.exists(path) else "wb"
        with open(path, mode) as f:
            f.truncate(start * row)
            f.seek(start * row)
            f.write(np.ascontiguousarray(arr, dtype=dtype).tobytes())
    meta = dict(meta, n=n, format=CACHE_FORMAT)
    with open(prefix + ".json.tmp", "w") as f:
        json.dump(meta, f)
    os.replace(prefix + ".json.tmp", prefix + ".json")
    return meta


def day_timeline(day, sources, cache_dir=None):
    """The day's recordings from all sources on one timeline; cached in cache_dir if given."""
    stamp = day_stamp(day, sources)
    parts = None
    meta = None
    if cache_dir:
        prefix = os.path.join(cache_dir, day)
        try:
            with open(prefix + ".json") as f:
                meta = json.load(f)
            if meta.get("format") != CACHE_FORMAT:
                meta = None
            elif meta["stamp"] == stamp:
                return _cache_load(prefix, meta)
        except (OSError, ValueError, KeyError):
            meta = None
    parts = [np.fromfile(p, dtype=REC) for p in day_files(day, sources)]
    recs = np.concatenate(parts) if parts else np.zeros(0, REC)
    del parts
    recs = recs[np.argsort(recs["t"], kind="stable")]
    if not cache_dir or not len(recs):
        return Timeline(recs)
    os.makedirs(cache_dir, exist_ok=True)
    t = recs["t"]
    k = meta.get("records", 0) if meta else 0
    grown = (meta and 0 < k <= len(t) and abs(float(t[0]) - meta["t0"]) < 1e-6
             and abs(float(t[k - 1]) - meta["last_t"]) < 1e-6)
    t0 = meta["t0"] if grown else float(t[0])
    start = max(0, meta["n"] - APPEND_OVERLAP) if grown else 0
    if not grown:                                   # full build: drop any older-format files
        for f in os.listdir(cache_dir):
            if f.startswith(day + ".") and f != day + ".json":
                os.remove(os.path.join(cache_dir, f))
    valid, zones, feat, weight = grid_arrays(t, recs["z"], t0, start)
    n = start + len(valid)
    meta = _cache_write(prefix, (feat, weight, valid, zones), start, n,
                       {"stamp": stamp, "t0": t0, "records": len(t), "last_t": float(t[-1])})
    return _cache_load(prefix, meta)
