# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Alpar Sandor
"""Exact extents of recurring material, by correlating a window against the recorded history.

The frame-by-frame similarity matrix between a window and the history shows material that aired
before as diagonal runs. A run starts and stops exactly where the two airings stop agreeing, so
an ident followed by different ads each time yields the ident at its true length.

segments() splits the window wherever the set of recurrences covering it changes, so an ident
and the ad after it (which may recur elsewhere on its own) come out as separate segments.
"""
import numpy as np

from adshut import fp
from adshut import match

FRAME_MATCH = 0.85     # frames this similar count as the same picture
MIN_RUN = 5            # grid frames (1 s): shorter agreement is coincidence (channels use 1 s stings)
MAX_STEP_GAP = 3       # grid frames a run may skip (unsampled or poorly matching frames)
EDGE_TRIM = 1          # run ends jitter by a frame; trimmed before segmenting
MIN_SEGMENT = 5        # grid frames (1 s): shortest segment worth a template
USABLE_WEIGHT = 0.5    # featureless frames (black, one colour) all look alike
HIST_BLOCK = 20000     # history frames correlated at once (memory)
STATIC_SIM = 0.97      # mean similarity of consecutive frames above which a stretch is a still card


def runs(win_feat, win_ok, tl, hist_ok):
    """Diagonal runs between a window and one timeline: list of (w_start, w_end, h_start).

    Only history frames with hist_ok are compared: they are gathered into blocks (a whole day
    at once would be several hundred MB) and the hits mapped back to their grid positions.
    Gaps, other channels and featureless pictures cost nothing; the +-SLACK max filter runs
    over the gathered columns, which only differs from the full grid right at a gap's edge.
    """
    cols = np.flatnonzero(np.asarray(hist_ok))
    if not len(cols) or not win_ok.any():
        return []
    r = match.SLACK
    win_feat = np.asarray(win_feat, np.float32)
    ii, jj = [], []
    for c0 in range(0, len(cols), HIST_BLOCK):
        a, b = max(0, c0 - r), min(len(cols), c0 + HIST_BLOCK + r)   # +-r context for the filter
        sim = match._max_filter(win_feat @ np.asarray(tl.feat[cols[a:b]], np.float32).T, r)
        sim[~win_ok] = 0
        lo, hi = c0 - a, c0 - a + min(HIST_BLOCK, len(cols) - c0)
        i, j = np.nonzero(sim[:, lo:hi] > FRAME_MATCH)
        ii.append(i)
        jj.append(cols[a + lo + j])
    i, j = np.concatenate(ii), np.concatenate(jj)
    if not len(i):
        return []
    # Runs along each diagonal (offset d = j - i), vectorised: a diagonal at offset d also takes
    # the hits at d - 1 and d + 1 (sampling jitter shifts it by a step).
    d = j - i
    keys = np.unique(d)
    D = np.concatenate([d - 1, d, d + 1])
    I = np.concatenate([i, i, i])
    present = np.isin(D, keys)
    D, I = D[present], I[present]
    order = np.lexsort((I, D))
    D, I = D[order], I[order]
    first = np.ones(len(D), bool)
    first[1:] = (D[1:] != D[:-1]) | (I[1:] != I[:-1])
    D, I = D[first], I[first]
    brk = np.ones(len(D), bool)
    brk[1:] = (D[1:] != D[:-1]) | (I[1:] - I[:-1] > MAX_STEP_GAP)
    starts = np.flatnonzero(brk)
    ends = np.r_[starts[1:] - 1, len(D) - 1]
    good = I[ends] - I[starts] + 1 >= MIN_RUN
    w0, w1, h0 = I[starts][good], I[ends][good], I[starts][good] + D[starts][good]
    # The +-1 offset merge reports a diagonal up to three times; keep the longest of each
    # (runs within 3 frames in both window and history are the same; buckets of 4 find them).
    order = np.argsort(-(w1 - w0), kind="stable")
    kept, buckets = [], {}
    for k in order:
        r = (int(w0[k]), int(w1[k]), int(h0[k]))
        bw, bh = r[0] // 4, r[2] // 4
        if any(abs(r[0] - q[0]) <= 3 and abs(r[2] - q[2]) <= 3
               for x in (bw - 1, bw, bw + 1) for y in (bh - 1, bh, bh + 1) for q in buckets.get((x, y), ())):
            continue
        kept.append(r)
        buckets.setdefault((bw, bh), []).append(r)
    return kept


def recurrences(win_feat, win_ok, timelines, exclude, masks=None):
    """Other airings of window material: list of (w_start, w_end, epoch the airing of w_start began).

    One airing often yields several nearly parallel runs (camera jitter, still frames); runs that
    overlap in both the window and the history are merged into one airing.
    exclude: (t0, t1) epoch span of the history left out (the break the window belongs to).
    masks: optional boolean array per timeline, the frames worth comparing (e.g. the channel's).
    """
    found = []
    for k, tl in enumerate(timelines):
        if not len(tl):
            continue
        times = tl.t0 + np.arange(len(tl)) / fp.RATE
        ok = tl.valid & (tl.weight >= USABLE_WEIGHT) & ~((times >= exclude[0]) & (times <= exclude[1]))
        if masks is not None and masks[k] is not None:
            ok &= masks[k]
        for w0, w1, h0 in runs(win_feat, win_ok, tl, ok):
            found.append([w0, w1, float(times[h0])])
    merged = True
    while merged:
        merged = False
        for i in range(len(found)):
            for j in range(i + 1, len(found)):
                a, b = found[i], found[j]
                # history spans of both runs, and the offset between window and history time
                a_h1, b_h1 = a[2] + (a[1] - a[0]) / fp.RATE, b[2] + (b[1] - b[0]) / fp.RATE
                same_air = a[2] <= b_h1 + 1.0 and b[2] <= a_h1 + 1.0
                same_win = a[0] <= b[1] + 3 and b[0] <= a[1] + 3
                if same_air and same_win:
                    w0, w1 = min(a[0], b[0]), max(a[1], b[1])
                    h0 = min(a[2] - a[0] / fp.RATE, b[2] - b[0] / fp.RATE) + w0 / fp.RATE
                    found[i] = [w0, w1, h0]
                    del found[j]
                    merged = True
                    break
            if merged:
                break
    return [tuple(f) for f in found]


def airing_times(found, a, b, min_cover=0.6):
    """Epochs at which the window stretch a..b aired elsewhere as a whole.

    Only airings covering at least min_cover of the stretch count: one that matches just its
    edge (a still card bleeding into an ident) is an airing of the neighbour, not of the stretch.
    """
    out = []
    for w0, w1, h0 in found:
        overlap = min(b, w1) - max(a, w0) + 1
        if overlap >= min_cover * (b - a + 1):
            out.append(h0 + (a - w0) / fp.RATE)
    return sorted(out)


def is_static(feat):
    """True when consecutive frames are nearly identical throughout (a still card)."""
    if len(feat) < 2:
        return True
    feat = np.asarray(feat, np.float32)
    return float(np.mean(np.sum(feat[1:] * feat[:-1], axis=1))) > STATIC_SIM


def segments(n, found):
    """Splits window frames 0..n-1 into segments with a constant set of covering recurrences.

    Returns [(start, end, count)] for segments covered by at least one recurrence and at least
    MIN_SEGMENT frames long; count is how many other airings the segment has.
    """
    cover = [frozenset() for _ in range(n)]
    for k, (w0, w1, _) in enumerate(found):
        a, b = w0 + EDGE_TRIM, w1 - EDGE_TRIM
        for i in range(max(a, 0), min(b, n - 1) + 1):
            cover[i] = cover[i] | {k}
    segs = []
    start = 0
    for i in range(1, n + 1):
        if i == n or cover[i] != cover[start]:
            segs.append([start, i - 1, cover[start]])
            start = i
    # Absorb slivers (run-edge jitter) into the neighbour they share most recurrences with.
    changed = True
    while changed:
        changed = False
        for k, (a, b, s) in enumerate(segs):
            if b - a + 1 >= 5 or len(segs) == 1:
                continue
            nb = [j for j in (k - 1, k + 1) if 0 <= j < len(segs)]
            j = max(nb, key=lambda j: len(segs[j][2] & s) + (segs[j][1] - segs[j][0]) / 1000)
            lo, hi = min(segs[j][0], a), max(segs[j][1], b)
            segs[j] = [lo, hi, segs[j][2]]
            del segs[k]
            changed = True
            break
    return [(a, b, len(s)) for a, b, s in segs if s and b - a + 1 >= MIN_SEGMENT]
