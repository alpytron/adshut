#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Alpar Sandor
"""Learns break markers from the user's own mutes and unmutes, for any channel.

Labels: every mute or unmute the user made by hand (not the detector's, not snapshots, not
accidental quick double presses), together with the channel it happened on.

  mute label:   the seconds before it are break material (opening ident, ads, trailers), which
                only airs inside breaks; it becomes "start" templates (mute markers).
  unmute label: the seconds before it show what comes back after a break (closing ident, station
                cards, the programme); it becomes "end" templates (unmute markers). Whether the
                station's trailers stay muted simply follows when the user unmutes.

Exact templates (corr.py): the window before the press is correlated against the recorded
history. Material that aired before shows up as diagonal runs whose ends are exactly where the
airings stop agreeing, so idents, cards and ads come out at their true length:

  mute:   every recurring segment in the 40 s before the press (all of it is break material)
  unmute: the last moving recurring segment in the 20 s before the press, on its own if its
          airings agree (below); if they contradict it, context is added step by step: the still
          cards right after it, then the segments before it ("closing ident -> logo card -> age
          card"), as far as needed to separate a return to the programme from the same material
          mid-break

Provisional templates: the first time something airs there is nothing to compare it with. The
press is then kept pending and the window is cut into overlapping 4 s pieces for the meantime.
Pending presses are retried on every run; once their material recurs (even in a break nobody
pressed anything in), exact templates are made and the provisional pieces are disabled.

Checks for every new template: still cards (station logo, age rating) are never markers on their
own, since they air on both sides of breaks; an unmute marker may end in them as context after a
moving ident. The other airings of a candidate are checked against the user's history: a mute
candidate that once aired shortly (60 s) before an unmute, or while the sound was on with no mute
following (programme), is dropped; so is an unmute candidate that aired shortly before a mute or
deep inside a muted break (an ad).

Validation: every run re-checks all enabled templates against the whole recording with the same
rules, so material that turns out to air somewhere it should not (a show's intro that also ends
it, a programme shot that recurs) is disabled before it misfires. Stretches that also appear
in the programme watched before the press (a static studio shot, say) are dropped, so are ones
already known. One that matches a
template of the opposite kind is ambiguous: the longer of the two carries context and is kept,
the shorter one (the shared core) is dropped; equal lengths drop both.

Mined templates (optional, --mine): what airs INSIDE a muted break is break material too, even
where nobody pressed anything. After each muted break ends, its interior (minus the edges, where
presses lag the picture) is correlated against the history; moving material that also aired in
another break, and passes the same checks as a mute candidate, becomes a "mined" start template
(at most MINE_PIECE_S long, threshold MINE_THRESHOLD). Mined material only ever becomes a MUTE
marker: airing again inside a break it does nothing, and if a break started unnoticed or the
sound came back too early, it mutes. It never becomes an unmute marker, which mid-break material
would make dangerous. At most MAX_MINED per channel stay enabled (most airings in breaks first),
since every template costs the TV time on every frame.

Feedback: when the user reverses a detector action within REVERSE_S, the template that caused it
gets a strike, one that stood a success; a template with more strikes than successes is disabled.

    learn.py            process new labels and feedback since the last run
    learn.py --all      start over: reprocess every label in the recording
    learn.py --dry-run  show what would be learned, change nothing
    learn.py --mine     also mine mute templates from inside muted breaks
    learn.py --history DIR   older recordings of the same TV (e.g. from a host it replaced)
"""
import argparse
import json
import os
import re
import time
from datetime import datetime, timedelta

import numpy as np

from adshut import corr
from adshut import fp
from adshut import match
from adshut.library import Library

TOGGLE_S = 5            # a press undone within this long was accidental
WINDOW_S = 10.0         # seconds before the press that are cut into templates
SKIP_S = 0.4            # the last moment before the press (the press itself may be late or early)
PIECE_S = 4.0           # template length
STRIDE_S = 2.0          # step between overlapping templates
THRESHOLD = 0.85        # learned templates fire only on close matches
SHORT_S = 2.0           # templates shorter than this (a 1 s sting) match by chance more easily ...
SHORT_THRESHOLD = 0.92  # ... so they need a closer match
DUPLICATE = 0.85        # a window piece that an existing template already matches is not added
PROGRAMME_S = (110, 600)  # look this far back (after, before) for programme the piece must not match
                          # (beyond the search window, or a piece would meet itself there)
MIN_WEIGHT = 0.4        # mostly featureless pieces (black, one colour) are useless
REDUNDANT_S = 60        # a label the detector already acted on this recently teaches nothing
REVERSE_S = 30          # a user press this soon after a detector action reverses it
STRIKES = 1             # a marker is dropped as soon as it has been reversed more often than it stood
EXACT_WINDOW_S = {"start": 100.0, "end": 100.0}   # presses lag the clip by up to 40-80 s
EXCLUDE_S = (200, 30)   # history left out around the press (before, after): its own break
HISTORY_DAYS = 5
PENDING_DAYS = 5        # a first sighting waits this long for its material to air again
MAX_TEMPLATE_S = 10.0
TOUCH = 10              # grid frames (2 s): segments this close count as one stretch
CONTRA_S = 90           # an airing followed this soon by the opposite press contradicts a candidate
                        # (presses lag the clip by up to 40-80 s)

MINE_MIN_SPAN_S = 90    # muted spans shorter than this are not mined (a doubtful or very short break)
MINE_EDGE_S = (10, 90)  # interior of a span: skip its start and its end (presses lag the picture)
MINE_CHUNK_S = 60.0     # the interior is correlated in chunks of this length (memory)
MINE_STEP_S = 50.0
MINE_PIECE_S = 5.0      # mined templates: the first seconds of a recurring segment
MINE_THRESHOLD = 0.9
SETTLE_DEFAULT_S = 90   # settle period (see learn_settles) of a channel with too few breaks
SETTLE_MIN_S = 30
SETTLE_MARGIN_S = 20
SETTLE_MIN_BREAKS = 3
BREAK_MIN_S = 60        # muted spans shorter than this are not breaks (toggles, a quick mute)
CO_AIRING = 0.7         # templates airing together this often (within CO_AIRING_S) are one clip
CO_AIRING_S = 15
MAX_MINED = 25          # enabled mined templates per channel

STATE = "learn_state.json"
VALIDATE_CACHE = "validate.json"


def hms(t):
    return datetime.fromtimestamp(t).strftime("%H:%M:%S")


def labels(events):
    """User presses as dicts t, muted, channel, without accidental quick toggles."""
    acts = [e for e in events if e["type"] == "mute" and not e.get("first") and not e.get("by_detector")]
    keep = []
    for a in acts:
        if keep and a["t"] - keep[-1]["t"] < TOGGLE_S and a["muted"] != keep[-1]["muted"]:
            keep.pop()
        else:
            keep.append(a)
    return keep


def muted_spans(events):
    """(start, end) epochs of the times the sound was off, from every mute event."""
    spans, since = [], None
    for e in sorted((e for e in events if e["type"] == "mute"), key=lambda e: e["t"]):
        if e["muted"] and since is None:
            since = e["t"]
        elif not e["muted"] and since is not None:
            spans.append((since, e["t"]))
            since = None
    if since is not None:                      # still muted now
        spans.append((since, float("inf")))
    merged = []                                # a short burst of sound inside a break (a false
    for s0, s1 in spans:                       # unmute, re-muted soon) does not split the break
        if merged and s0 - merged[-1][1] < CONTRA_S:
            merged[-1] = (merged[-1][0], s1)
        else:
            merged.append((s0, s1))
    return merged


def channel_at(events, t):
    """Name of the channel on at epoch t, from channel and mute events."""
    name = None
    for e in events:
        if e["t"] > t:
            break
        if e["type"] == "channel" and e.get("name"):
            name = e["name"]
        elif e["type"] == "mute" and e.get("channel"):
            name = e["channel"]
    return name


def co_airing(a, b, window=CO_AIRING_S):
    """Share of the shorter list of airings (sorted epochs) with one of the other within window s."""
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    if not small:
        return 0.0
    hit = 0
    for t in small:
        k = int(np.searchsorted(big, t - window))
        if k < len(big) and big[k] <= t + window:
            hit += 1
    return hit / len(small)


def detector_actions(events):
    return [e for e in events if e["type"] == "detector" and e.get("action") in ("mute", "unmute")
            and e.get("mode", "active") == "active"]


class Learner:
    def __init__(self, data=fp.DATA, dry_run=False, templates_dir=None, mine=False, history=()):
        self.data = data
        self.extra = [os.path.expanduser(h) for h in history]   # older recordings of the same TV
        self.mine_enabled = mine
        self.mined = []
        self.dry = dry_run
        self.lib = Library(data, templates_dir)
        parent = os.path.basename(os.path.dirname(os.path.normpath(os.path.abspath(data))))
        self.lib.client = os.path.basename(os.path.normpath(data)) if parent == "tvs" else "_host"
        self.state_file = os.path.join(data, STATE)
        try:
            with open(self.state_file) as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {"labels_done": 0.0, "feedback_done": 0.0}
        self.timelines = {}
        self.chan_spans, self.chan_masks = None, {}
        self.settles, self.learned_settles, self.events_list = {}, None, None
        self.only_after = {}
        self.cache_dir = os.path.join(data, "cache")
        self.vcache_file = os.path.join(self.cache_dir, VALIDATE_CACHE)

    def timeline(self, day):
        """The day's timeline, memory-mapped from DATA/cache (built there when the day changed)."""
        if day not in self.timelines:
            self.timelines[day] = fp.day_timeline(day, [self.data] + self.extra, self.cache_dir)
        return self.timelines[day]

    def prune_cache(self, keep_days):
        """Drops cached timelines of days no longer looked at."""
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return
        for f in names:
            if re.match(r"^\d{4}-\d{2}-\d{2}\.", f) and f[:10] not in keep_days:
                try:
                    os.remove(os.path.join(self.cache_dir, f))
                except OSError:
                    pass

    def events(self):
        """This TV's events, preceded by those of the --history recordings from before they start."""
        own = fp.load_events(self.data)
        start = min((e["t"] for e in own), default=float("inf"))
        older = [e for d in self.extra if os.path.exists(os.path.join(d, "events.jsonl"))
                 for e in fp.load_events(d) if e["t"] < start]
        return sorted(older, key=lambda e: e["t"]) + own

    def run(self):
        # The index is written once at the end: templates added in this run are only published
        # after validation and the mined-template cap have had their say.
        self.lib.deferred = True
        try:
            return self._run()
        finally:
            self.lib.deferred = False
            if not self.dry:
                self.lib.save(force=True)
                if self.learned_settles:
                    self.publish_settles(self.learned_settles)

    def _run(self):
        events = self.events()
        now = time.time()
        # A label is only processed once its window is safely recorded and its toggle check is final.
        ready = now - TOGGLE_S - 5
        out = []
        dets = detector_actions(events)
        self.user = labels(events)
        self.spans = muted_spans(events)
        self.events_list = events
        self.learned_settles = self.learn_settles(events)       # for new labels; validation refines it
        self.recorded_until = ready
        pending = [p for p in self.state.get("pending", []) if now - p["t"] < PENDING_DAYS * 86400]
        still = []
        # A pending press waits for its material to air again, which can only happen in footage
        # recorded since it was last checked: retry against the days that changed since then.
        sources = [self.data] + self.extra
        seen = self.state.get("pending_seen", {})          # day -> [stamp, grid frames checked]
        stamps = {d: fp.day_stamp(d, sources) for d in self.history_days()}
        changed = [d for d, s in stamps.items() if (seen.get(d) or [None])[0] != s]
        overlap = int((max(EXACT_WINDOW_S.values()) + 10) * fp.RATE)
        self.only_after = {d: max(0, seen[d][1] - overlap) for d in changed
                           if isinstance(seen.get(d), list) and len(seen[d]) == 2}
        for p in (pending if changed else []):
            r = self.learn_from(p, first=False, days=changed)
            if r and r["resolved"]:
                out.append(r)
            elif not (r and "window not recorded" in r["skipped"]):   # nothing to learn from, ever
                still.append(p)
        if not changed:
            still = pending
        self.only_after = {}
        self.state["pending_seen"] = {d: [s, len(self.timeline(d))] for d, s in stamps.items()}
        for lab in labels(events):
            if not self.state["labels_done"] < lab["t"] <= ready or not lab.get("channel"):
                continue
            if any(d["action"] == ("mute" if lab["muted"] else "unmute") and 0 <= lab["t"] - d["t"] < REDUNDANT_S
                   for d in dets):
                continue
            r = self.learn_from(lab, first=True)
            if r:
                out.append(r)
                if not r["resolved"] and "window not recorded" not in r["skipped"]:
                    still.append({"t": lab["t"], "muted": lab["muted"], "channel": lab["channel"]})
        self.feedback(events, ready)
        if self.mine_enabled:
            self.mined = self.mine(events, ready)
        self.disabled = self.validate()
        if not self.dry:
            self.state["labels_done"] = max(self.state["labels_done"], ready)
            self.state["pending"] = still
            with open(self.state_file, "w") as f:
                json.dump(self.state, f)
        return out

    def mine(self, events, ready):
        """Mined start templates from the interiors of muted breaks that ended since the last run."""
        done = self.state.get("mined_until", 0.0)
        events = sorted(events, key=lambda e: e["t"])
        out = []
        for s0, s1 in self.spans:
            if not done < s1 <= ready or s1 - s0 < MINE_MIN_SPAN_S:
                continue
            a, b = s0 + MINE_EDGE_S[0], s1 - MINE_EDGE_S[1]
            channel = channel_at(events, a)
            tl = self.timeline(datetime.fromtimestamp(a).strftime("%Y-%m-%d"))
            if not channel or not len(tl) or b - a < corr.MIN_SEGMENT / fp.RATE:
                continue
            lab = {"t": s0, "muted": True, "channel": channel, "mined": True, "span": (s0, s1)}
            result = {"label": "%s-%s muted break %s (mining)" % (hms(s0), hms(s1), channel),
                      "kind": "start", "added": [], "skipped": [], "resolved": True}
            chunk, step = int(MINE_CHUNK_S * fp.RATE), int(MINE_STEP_S * fp.RATE)
            i0, i1 = max(0, tl.index(a)), min(len(tl), tl.index(b))
            for c0 in range(i0, max(i0 + 1, i1 - corr.MIN_SEGMENT), step):
                c1 = min(i1, c0 + chunk)
                if c1 - c0 < corr.MIN_SEGMENT:
                    break
                win = slice(c0, c1)
                ok = tl.valid[win] & (tl.weight[win] >= corr.USABLE_WEIGHT)
                if ok.mean() < 0.5:
                    continue
                found = corr.recurrences(tl.feat[win], ok, self.history(), (s0 - 10, s1 + 10),
                                         self.channel_masks(channel))
                for sa, sb, cnt in corr.segments(c1 - c0, found):
                    if corr.is_static(tl.feat[c0 + sa:c0 + sb + 1]):
                        continue
                    airings = corr.airing_times(found, sa, sb)
                    in_breaks = [x for x in airings if any(p0 - CONTRA_S <= x <= p1 for p0, p1 in self.spans)]
                    if not in_breaks:
                        result["skipped"].append("%s-%s no airing in another break" % (
                            hms(tl.time(c0 + sa)), hms(tl.time(c0 + sb))))
                        continue
                    n = min(sb - sa + 1, int(MINE_PIECE_S * fp.RATE))
                    self.consider(lab, tl, "start", c0 + sa, c0 + sa + n, result, exact=True,
                                  recurrences=len(in_breaks), airings=airings)
            if result["added"] or result["skipped"]:
                out.append(result)
        self.cap_mined()
        if not self.dry:
            self.state["mined_until"] = max(done, ready)
        return out

    def cap_mined(self):
        """Keeps at most MAX_MINED enabled mined templates per channel, the most aired ones."""
        by_channel = {}
        for e in self.lib.entries:
            if e.get("origin") == "mined" and e.get("enabled", True):
                by_channel.setdefault(e["channel"], []).append(e)
        for channel, entries in by_channel.items():
            entries.sort(key=lambda e: (-e.get("recurrences", 0), -e["source"]))
            for e in entries[MAX_MINED:]:
                if not self.dry:
                    self.disable(e["name"], "over the cap of %d mined templates" % MAX_MINED)

    def history_days(self):
        days = sorted({f[:-4] for d in [self.data] + self.extra if os.path.isdir(os.path.join(d, "fp"))
                       for f in os.listdir(os.path.join(d, "fp")) if f.endswith(".bin")})
        return days[-HISTORY_DAYS:]

    def history(self):
        return [self.timeline(d) for d in self.history_days()]

    def recheck_ends(self):
        """Re-enables unmute markers whose last disable reason came from the old end rules."""
        out = []
        for e in self.lib.entries:
            note = e.get("note", "")
            last = note.rsplit("| disabled:", 1)
            if e["kind"] != "end" or e.get("enabled", True) or len(last) < 2 or e.get("review"):
                continue
            if "inside a muted break" in last[1] or "before a user mute" in last[1]:
                e["enabled"] = True
                e["note"] = last[0].rstrip(" |") + " | rechecked"
                out.append(e["name"])
        return out

    def settle_for(self, channel):
        s = self.settles.get(channel)
        if s is None:
            s = self.lib.settle(channel, SETTLE_DEFAULT_S)
        return s

    def learn_settles(self, events, airings=None):
        """Per channel: how long a break must run before unmute markers count (Detector.settle_s).

        At least as long as the channel's closing clips are seen airing in the first half of a
        break (plus a margin), since there they would unmute far too early; at most half the
        channel's short breaks (10th percentile), so a marker can still end those. A channel with
        fewer than SETTLE_MIN_BREAKS breaks gets SETTLE_DEFAULT_S.
        """
        if airings is None:
            try:
                with open(self.vcache_file) as f:
                    airings = json.load(f).get("airings", {})
            except (OSError, ValueError):
                airings = {}
        breaks = {}
        for s0, s1 in self.spans:
            if s1 != float("inf") and s1 - s0 >= BREAK_MIN_S:
                ch = channel_at(events, s0 + 1)
                if ch:
                    breaks.setdefault(ch, []).append((s0, s1))
        channels = {e["channel"] for e in self.lib.entries} | set(breaks)
        out = {}
        for ch in channels:
            bs = breaks.get(ch, [])
            if len(bs) < SETTLE_MIN_BREAKS:
                out[ch] = {"settle_s": SETTLE_DEFAULT_S, "breaks": len(bs)}
                continue
            cap = 0.5 * float(np.percentile([s1 - s0 for s0, s1 in bs], 10))
            early = []
            for e in self.lib.entries:
                if e["channel"] != ch or e["kind"] != "end" or not e.get("enabled", True):
                    continue
                for ts in airings.get(e["name"], {}).values():
                    for a in ts:
                        for s0, s1 in bs:
                            if s0 <= a < s1 and a - s0 < 0.5 * (s1 - s0):
                                early.append(a - s0)
            settle = max([SETTLE_MIN_S] + [x + SETTLE_MARGIN_S for x in early])
            out[ch] = {"settle_s": round(min(settle, max(cap, SETTLE_MIN_S)), 1), "breaks": len(bs)}
        self.settles = {ch: v["settle_s"] for ch, v in out.items()}
        return out

    def publish_settles(self, learned):
        """Merges this TV's values into the library's channels.json (shared by all TVs): a
        channel's value comes from the TV that has seen the most breaks on it."""
        chans = self.lib.channels()
        for ch, v in learned.items():
            old = chans.get(ch, {})
            if old.get("client") in (None, self.lib.client) or v["breaks"] >= old.get("breaks", 0):
                chans[ch] = dict(v, client=self.lib.client)
        self.lib.save_channels(chans)

    def channel_name_at(self, t):
        self.channel_masks(None)                       # builds chan_spans
        starts, names = self.chan_spans
        k = int(np.searchsorted(starts, t, side="right")) - 1
        return names[k] if k >= 0 else None

    def channel_masks(self, channel, days=None):
        """Per history timeline, the grid frames recorded while `channel` was on. Templates are per
        channel, so only its own airings matter, and skipping the rest makes correlation cheap."""
        if self.chan_spans is None:
            starts, names = [], []
            for e in self.events():
                name = e.get("name") if e["type"] == "channel" else \
                    e.get("channel") if e["type"] in ("mute", "detector") else None
                if name and (not names or names[-1] != name):
                    starts.append(e["t"])
                    names.append(name)
            self.chan_spans = (np.array(starts, dtype=np.float64), np.array(names, dtype=object))
        if not channel:
            return None
        starts, names = self.chan_spans
        out = []
        for day in (days or self.history_days()):
            key = (day, channel)
            if key not in self.chan_masks:
                tl = self.timeline(day)
                if not len(tl) or not len(starts):
                    self.chan_masks[key] = np.zeros(len(tl), bool)
                else:
                    times = tl.t0 + np.arange(len(tl)) / fp.RATE
                    k = np.searchsorted(starts, times, side="right") - 1
                    self.chan_masks[key] = (k >= 0) & (names[np.maximum(k, 0)] == channel)
            out.append(self.chan_masks[key])
        return out

    def learn_from(self, lab, first, days=None):
        """Exact templates if the material recurs; else, on first sight, provisional pieces."""
        t, channel = lab["t"], lab["channel"]
        kind = "start" if lab["muted"] else "end"
        tl = self.timeline(datetime.fromtimestamp(t).strftime("%Y-%m-%d"))
        if not len(tl):
            return None
        result = {"label": "%s %s %s" % (hms(t), "mute" if lab["muted"] else "unmute", channel),
                  "kind": kind, "added": [], "skipped": [], "resolved": False}
        found = self.exact(lab, tl, kind, result, days)
        # Resolved once the material yielded a template (new or already known); a window whose
        # recurring parts were all rejected stays pending and keeps its provisional pieces.
        if found and (result["added"] or any(" already known " in x for x in result["skipped"])):
            result["resolved"] = True
            provisional = [e["name"] for e in self.lib.entries
                           if e.get("label_t") == t and e.get("provisional") and e.get("enabled", True)]
            for name in provisional:
                result["skipped"].append(name + " superseded")
                if not self.dry:
                    self.disable(name, "superseded by exact templates")
        elif first and not any(e.get("label_t") == t for e in self.lib.entries):
            self.pieces(lab, tl, kind, result)
        return result

    def exact(self, lab, tl, kind, result, days=None):
        """Adds exact templates from recurring material; True if the window had any."""
        t = lab["t"]
        s0 = max(0, tl.index(t - EXACT_WINDOW_S[kind]))
        s1 = min(len(tl) - 1, tl.index(t - SKIP_S))
        if s1 - s0 < corr.MIN_SEGMENT:
            return False
        win = slice(s0, s1 + 1)
        ok = tl.valid[win] & (tl.weight[win] >= corr.USABLE_WEIGHT)
        if ok.mean() < 0.5:
            result["skipped"].append("window not recorded")
            return False
        days = days or self.history_days()
        masks = self.channel_masks(lab["channel"], days)
        if masks is not None and self.only_after:             # pending retries: new footage only
            masks = [m if d not in self.only_after else m & (np.arange(len(m)) >= self.only_after[d])
                     for d, m in zip(days, masks)]
        found = corr.recurrences(tl.feat[win], ok, [self.timeline(d) for d in days],
                                 (t - EXCLUDE_S[0], t + EXCLUDE_S[1]), masks)
        segs = corr.segments(s1 - s0 + 1, found)
        if not segs:
            return False
        moving = [not corr.is_static(tl.feat[s0 + a:s0 + b + 1]) for a, b, c in segs]
        if kind == "start":
            picks = [seg for seg, mv in zip(segs, moving) if mv]
            for (a, b, c), mv in zip(segs, moving):
                if not mv:
                    result["skipped"].append("%s-%s still card" % (hms(tl.time(s0 + a)), hms(tl.time(s0 + b))))
        else:
            # The last moving stretch, with the cards that directly follow it as context.
            last = max((k for k, mv in enumerate(moving) if mv), default=None)
            if last is None:
                result["skipped"].append("only still cards recur")
                return False
            a, b, c = segs[last]
            options = [(a, b)]                       # least context first
            for nxt in segs[last + 1:]:              # then the still cards that follow it
                if nxt[0] - options[-1][1] > TOUCH:
                    break
                options.append((a, nxt[1]))
            k, (a, b) = last, options[-1]
            while k > 0 and a - segs[k - 1][1] <= TOUCH and b - segs[k - 1][0] + 1 <= MAX_TEMPLATE_S * fp.RATE:
                k -= 1                               # then the segments before it
                a = segs[k][0]
                options.append((a, b))
            a, b = next((o for o in options
                         if not self.contradiction(kind, corr.airing_times(found, *o), lab["channel"])),
                        options[-1])
            picks = [(a, b, c)]
        if not picks:
            return False
        cap = int(MAX_TEMPLATE_S * fp.RATE)
        for a, b, c in picks:
            if b - a + 1 > cap:                 # mute: detect early; unmute: keep the context next to the return
                a, b = (a, a + cap - 1) if kind == "start" else (b - cap + 1, b)
            self.consider(lab, tl, kind, s0 + a, s0 + b + 1, result, exact=True, recurrences=c,
                          airings=corr.airing_times(found, a, b))
        return True

    def pieces(self, lab, tl, kind, result):
        """Provisional overlapping pieces from the seconds right before the press."""
        t = lab["t"]
        m = int(PIECE_S * fp.RATE)
        end = t - SKIP_S
        while end - PIECE_S >= t - WINDOW_S - 1e-6:
            s = tl.index(end - PIECE_S)
            end -= STRIDE_S
            if s < 0 or s + m > len(tl):
                break
            self.consider(lab, tl, kind, s, s + m, result, exact=False)

    def contradiction(self, kind, airings, channel=None):
        """Why the candidate's other airings speak against it, or None.

        An unmute marker only acts inside a break that has run the channel's settle period, so
        its airings with the sound on or early in a break do nothing; the ones that count are
        late in a break. It is rejected when more of those are mid-break than near the end
        (within CONTRA_S of the break's end): channels reuse their closing bumper at the start
        of breaks and air late-break trailers, and the viewer's own unmute often lags a little.
        """
        if kind == "end":
            settle = self.settle_for(channel)
            near, deep = 0, []
            for a in airings:
                for s0, s1 in self.spans:
                    if s0 + settle <= a < s1:
                        if s1 - a <= CONTRA_S:
                            near += 1
                        else:
                            deep.append(a)
                        break
            if len(deep) > near:
                return "aired at %s inside a muted break (%d of %d late airings mid-break)" \
                    % (hms(deep[0]), len(deep), len(deep) + near)
            return None
        for a in airings:
            for u in self.user:
                if u["muted"] == (kind == "end") and a < u["t"] <= a + CONTRA_S:
                    return "aired at %s, %d s before a user %s" % (hms(a), u["t"] - a,
                                                                    "mute" if u["muted"] else "unmute")
            muted = any(s0 <= a <= s1 for s0, s1 in self.spans)
            if kind == "start" and not muted and a < self.recorded_until - CONTRA_S \
                    and not any(a < s0 <= a + CONTRA_S for s0, s1 in self.spans):
                return "aired at %s during the programme (sound on, no mute followed)" % hms(a)
        return None

    def validate(self):
        """Re-checks every enabled template's airings in the whole recording; returns what it disabled.

        Airings are cached per template and day (DATA/cache/validate.json): only days whose
        recording grew and templates not yet checked against a day are scanned, one day at a
        time, so a run reads each changed day once instead of once per template.
        """
        out = []
        days = self.history_days()
        sources = [self.data] + self.extra
        try:
            with open(self.vcache_file) as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = {}
        stamps, airings = cache.get("stamps", {}), cache.get("airings", {})
        scanned = cache.get("scanned", {})       # name -> day -> [t0 of the day's grid, frames scanned]
        todo = [e for e in self.lib.entries if e.get("enabled", True) and e["kind"] in ("start", "end")]
        for day in days:
            stamp = fp.day_stamp(day, sources)
            fresh = stamps.get(day) == stamp
            need = [e for e in todo if not (fresh and day in airings.get(e["name"], {}))]
            if not need:
                continue
            tl = self.timeline(day)
            for e in need:
                d = np.load(os.path.join(self.lib.dir, e["name"] + ".npz"))
                m = len(d["feat"])
                # A day that only grew (today) is scanned from where the last run stopped, with an
                # overlap of one template length plus the peak spacing; older airings are kept.
                prev = scanned.get(e["name"], {}).get(day)
                start = 0
                if prev and day in airings.get(e["name"], {}) and abs(prev[0] - tl.t0) < 0.01 and prev[1] <= len(tl):
                    start = max(0, prev[1] - m - int(12 * fp.RATE))
                found = [t for t in airings.get(e["name"], {}).get(day, []) if start and t < tl.time(start)]
                if len(tl) - start >= m:
                    sc = match.robust_scores(d["feat"], d["weight"], tl.feat[start:], tl.valid[start:])
                    found += [round(tl.time(start + p), 2) for p in
                              match.peaks(sc, e.get("threshold", THRESHOLD), int(10 * fp.RATE))]
                airings.setdefault(e["name"], {})[day] = sorted(found)
                scanned.setdefault(e["name"], {})[day] = [tl.t0, len(tl)]
            stamps[day] = stamp
        names = {e["name"] for e in todo}
        cache = {"stamps": {d: v for d, v in stamps.items() if d in days},
                 "airings": {n: {d: v for d, v in a.items() if d in days} for n, a in airings.items() if n in names},
                 "scanned": {n: {d: v for d, v in a.items() if d in days} for n, a in scanned.items() if n in names}}
        if not self.dry:
            os.makedirs(self.cache_dir, exist_ok=True)
            with open(self.vcache_file + ".tmp", "w") as f:
                json.dump(cache, f)
            os.replace(self.vcache_file + ".tmp", self.vcache_file)
            # Days of presses that may still be pending stay cached too (else they are rebuilt and
            # deleted again every run).
            keep = {(datetime.now() - timedelta(days=k)).strftime("%Y-%m-%d") for k in range(PENDING_DAYS + 1)}
            self.prune_cache(set(days) | keep)
        # Settle periods from this run's airings (also of templates just enabled or rechecked), so the
        # unmute markers below are judged by where they could actually act.
        self.learned_settles = self.learn_settles(self.events_list, cache["airings"])
        own = {}
        for e in todo:
            if not e.get("enabled", True):
                continue
            # Only airings on the template's own channel count: it never fires anywhere else, and
            # ads and promos also run on channels where the viewer does not bother to mute.
            ts = [t for d in days for t in cache["airings"].get(e["name"], {}).get(d, [])
                  if abs(t - e["source"]) > 5 and self.channel_name_at(t) == e["channel"]]
            own[e["name"]] = sorted(ts)
            why = self.contradiction(e["kind"], ts, e["channel"])
            if why:
                out.append("%s disabled: %s" % (e["name"], why))
                if not self.dry:
                    self.disable(e["name"], why)
        out += self.prune([e for e in todo if e.get("enabled", True)], own)
        return out

    def prune(self, entries, own):
        """Keeps the library lean (every enabled template costs the TV time on every frame):
        - templates older than the history that never aired again on their channel and never
          caused a mute or unmute the user let stand (mostly first-sighting pieces);
        - templates that always air together with another of the same channel and kind (pieces of
          one clip): the one with the most airings stays."""
        out = []
        old = time.time() - HISTORY_DAYS * 86400
        stale = [e for e in entries if e.get("origin") != "manual" and e["source"] < old
                 and not own.get(e["name"]) and not e.get("successes")]
        for e in stale:
            why = "no airing on its channel in %d days" % HISTORY_DAYS
            out.append("%s disabled: %s" % (e["name"], why))
            if not self.dry:
                self.disable(e["name"], why)
        gone = {e["name"] for e in stale}
        groups = {}
        for e in entries:
            if e["name"] not in gone and own.get(e["name"]):
                groups.setdefault((e["channel"], e["kind"]), []).append(e)
        for members in groups.values():
            parent = {e["name"]: e["name"] for e in members}

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    if co_airing(own[a["name"]], own[b["name"]]) >= CO_AIRING:
                        parent[find(a["name"])] = find(b["name"])
            clusters = {}
            for e in members:
                clusters.setdefault(find(e["name"]), []).append(e)
            for cl in clusters.values():
                cl.sort(key=lambda e: (-len(own[e["name"]]), -e.get("successes", 0), -e["frames"]))
                for e in cl[1:]:
                    why = "airs together with %s (same clip)" % cl[0]["name"]
                    out.append("%s disabled: %s" % (e["name"], why))
                    if not self.dry:
                        self.disable(e["name"], why)
        return out

    def consider(self, lab, tl, kind, s, e, result, exact, recurrences=0, airings=()):
        """Checks a stretch of the timeline and adds it as a template if it passes."""
        t, channel = lab["t"], lab["channel"]
        piece = slice(s, e)
        label = "%s-%s" % (hms(tl.time(s)), hms(tl.time(e - 1)))
        if tl.valid[piece].mean() < 0.9:
            result["skipped"].append(label + " not recorded")
            return
        why = self.contradiction(kind, airings, channel)
        if why:
            result["skipped"].append(label + " contradicted: " + why)
            return
        f, w = np.asarray(tl.feat[piece], np.float32), np.asarray(tl.weight[piece])
        if w.mean() < MIN_WEIGHT:
            result["skipped"].append(label + " featureless")
            return
        existing = self.lib.for_channel(channel)
        sims = [(self.similarity(f, w, ef, ew), en, len(ef)) for en, ef, ew in existing]
        for sc, en, n in sims:
            if sc < DUPLICATE or en["kind"] == kind:
                continue
            if n >= len(f) + fp.RATE:           # the existing one is longer: it carries context, ours is the core
                result["skipped"].append(label + " ambiguous: inside %s template %s" % (en["kind"], en["name"]))
                return
            why = "also seen before a user %s" % ("mute" if lab["muted"] else "unmute")
            if not self.dry:
                self.disable(en["name"], why)
            if len(f) < n + fp.RATE:            # about equal: both are just the shared core
                result["skipped"].append(label + " ambiguous: same as %s template %s, both dropped"
                                         % (en["kind"], en["name"]))
                return
            result["skipped"].append(en["name"] + " disabled: it is the core of this longer stretch")
        # Known only if an existing template of the same kind is no longer than this one: a longer
        # one needs context this one does not, so it does not cover it.
        dup = [en for sc, en, n in sims if sc >= DUPLICATE and en["kind"] == kind and n <= len(f) + fp.RATE
               and not (exact and en.get("provisional"))]
        if dup:
            result["skipped"].append(label + " already known (%s)" % dup[0]["name"])
            return
        p_end, p_start = tl.index(t - PROGRAMME_S[0]), max(0, tl.index(t - PROGRAMME_S[1]))
        if p_end - p_start > e - s:
            prog = float(match.scores(f, w, tl.feat[p_start:p_end], tl.valid[p_start:p_end]).max())
            if prog >= THRESHOLD - 0.1:
                result["skipped"].append(label + " also in the programme before (%.2f)" % prog)
                return
        how = "exact, %d other airing(s)" % recurrences if exact else "provisional"
        if lab.get("mined"):
            how = "mined, %d airing(s) in other breaks" % recurrences
        if self.dry:
            result["added"].append("%s %.1f s %s (dry run)" % (label, (e - s) / fp.RATE, how))
            return
        if lab.get("mined"):
            s0, s1 = lab["span"]
            name = self.lib.add(channel, kind, tl.zones[piece], tl.time(s), origin="mined", threshold=MINE_THRESHOLD,
                                note="mined from the muted break %s-%s (%s)" % (hms(s0), hms(s1), how),
                                extra={"label_t": s1, "provisional": False, "recurrences": recurrences})
            result["added"].append("%s %.1f s %s" % (name, (e - s) / fp.RATE, how))
            return
        name = self.lib.add(channel, kind, tl.zones[piece], tl.time(s), origin="learned",
                            threshold=SHORT_THRESHOLD if (e - s) < SHORT_S * fp.RATE else THRESHOLD,
                            note="learned from user %s at %s (%s)" % ("mute" if lab["muted"] else "unmute",
                                                                      hms(t), how),
                            extra={"label_t": t, "provisional": not exact, "recurrences": recurrences})
        result["added"].append("%s %.1f s %s" % (name, (e - s) / fp.RATE, how))

    @staticmethod
    def similarity(f, w, ef, ew):
        """Best score of the shorter sequence anywhere along the longer one."""
        if len(ef) <= len(f):
            return float(match.scores(ef, ew, f, np.ones(len(f), bool)).max())
        return float(match.scores(f, w, ef, np.ones(len(ef), bool)).max())

    def disable(self, name, why):
        for e in self.lib.entries:
            if e["name"] == name and e.get("enabled", True):
                e["enabled"] = False
                e["note"] = (e.get("note", "") + " | disabled: " + why).strip(" |")
        self.lib.save()

    def feedback(self, events, ready):
        """Strikes for detector actions the user reversed, successes for the ones that stood."""
        user = labels(events)
        changed = False
        for d in detector_actions(events):
            if not self.state["feedback_done"] < d["t"] <= ready - REVERSE_S or not d.get("template"):
                continue
            entry = next((e for e in self.lib.entries if e["name"] == d["template"]), None)
            if entry is None:
                continue
            reversed_ = any(u["muted"] != (d["action"] == "mute") and 0 < u["t"] - d["t"] < REVERSE_S for u in user)
            if d["action"] == "unmute":       # sound back on, but muted again soon (by anyone): the break went on
                reversed_ = reversed_ or any(e["type"] == "mute" and e["muted"] and 0 < e["t"] - d["t"] < REVERSE_S
                                             and not e.get("first") for e in events)
            key = "strikes" if reversed_ else "successes"
            entry[key] = entry.get(key, 0) + 1
            changed = True
        for entry in self.lib.entries:      # also applies a changed rule to earlier counts
            if (entry.get("enabled", True) and entry.get("strikes", 0) >= STRIKES
                    and entry["strikes"] > entry.get("successes", 0)):
                entry["enabled"] = False
                entry["note"] = (entry.get("note", "") + " | disabled: reversed by the user %d times" %
                                 entry["strikes"]).strip(" |")
                changed = True
        if changed and not self.dry:
            self.lib.save()
        if not self.dry:
            self.state["feedback_done"] = max(self.state["feedback_done"], ready - REVERSE_S)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="reprocess every label in the recording")
    ap.add_argument("--data", default=fp.DATA, help="one TV's data (fp/, events.jsonl); default: $ADSHUT_DATA or ~/.local/share/adshut")
    ap.add_argument("--templates", help="shared template library (default: DATA/templates)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mine", action="store_true", help="also mine mute templates from inside muted breaks")
    ap.add_argument("--history", action="append", default=[],
                    help="older recordings of the same TV (a data directory), used as history only")
    ap.add_argument("--recheck-ends", action="store_true",
                    help="re-enable unmute markers that the old validation rules disabled (aired inside a "
                         "muted break / before a user mute), so this run judges them again")
    args = ap.parse_args()
    learner = Learner(os.path.expanduser(args.data), dry_run=args.dry_run, templates_dir=args.templates,
                      mine=args.mine, history=args.history)
    if args.all:
        learner.state = {"labels_done": 0.0, "feedback_done": 0.0}
    if args.recheck_ends:
        for name in learner.recheck_ends():
            print("recheck: " + name)
    results = learner.run()
    for r in results:
        print("%s -> %d %s template(s)%s" % (r["label"], len(r["added"]), r["kind"],
                                             "" if r["resolved"] else ", pending"))
        for a in r["added"]:
            print("    + " + a)
        for n in r["skipped"]:
            print("    - " + n)
    for r in learner.mined:
        print("%s -> %d mined template(s)" % (r["label"], len(r["added"])))
        for a in r["added"]:
            print("    + " + a)
        for n in r["skipped"]:
            print("    - " + n)
    for n in learner.disabled:
        print("validation: " + n)


if __name__ == "__main__":
    main()
