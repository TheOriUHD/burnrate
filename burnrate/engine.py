"""Polling, history and analysis (pace verdicts, pattern forecasts, spend runway) for every account."""
import math, json, random, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from . import core
from .providers import REGISTRY
from .providers.base import Account

status = {}            # account id -> {last_ok, last_try, error, error_at, fails, next}
wake = threading.Event()
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="poll")
_busy = set()
_busy_lock = threading.Lock()
NET_RETRY_AFTER = 60   # seconds until the next try after a network error
LIMITED_BACKOFF = (600, 1200, 3600)   # after a 429: 10, 20, then 60 min (or the provider's Retry-After if longer)
NET_RETRIES = 5        # quick tries before the normal backoff takes over


# ---------------------------------------------------------------- accounts
def accounts(enabled_only=False):
    with core.db() as c:
        q = "SELECT * FROM accounts" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY sort, id"
        return [dict(r) for r in c.execute(q)]


def account(aid):
    with core.db() as c:
        r = c.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    return dict(r) if r else None


def st(aid):
    return status.setdefault(aid, {"last_ok": None, "last_try": None, "error": None, "error_at": None, "fails": 0,
                                   "next": 0, "limited": False})


def load_status():
    with core.db() as c:
        for r in c.execute("SELECT account, MAX(ts) t FROM snapshots GROUP BY account"):
            st(r["account"])["last_ok"] = r["t"]
        for r in c.execute("SELECT account, ts, msg FROM errors e WHERE ts=(SELECT MAX(ts) FROM errors WHERE account=e.account)"):
            s = st(r["account"])
            if not s["last_ok"] or r["ts"] > s["last_ok"]:
                s.update(error=r["msg"], error_at=r["ts"])
                if r["msg"].startswith("Rate limited") or "HTTP 429" in r["msg"]:    # still pausing after a restart
                    s.update(limited=True, next=r["ts"] + LIMITED_BACKOFF[0])
    # a restart doesn't poll what is fresh anyway: hammering after deploys is what gets you rate limited
    iv = int(core.setting("interval"))
    for aid, s in status.items():
        if s["last_ok"] and not s["error"]:
            s["next"] = max(s["next"], s["last_ok"] + iv)


def log_error(aid, msg):
    msg = core.redact(msg)[:600]
    s = st(aid)
    s.update(error=msg, error_at=core.now(), fails=s["fails"] + 1)
    with core.db() as c:
        c.execute("INSERT INTO errors VALUES(?,?,?)", (aid, core.now(), msg))
        c.execute("DELETE FROM errors WHERE ts < ?", (core.now() - 30 * 86400,))
    core.log(f"account {aid}: {msg}")


# ---------------------------------------------------------------- polling
def store(aid, snap, ts=None):
    ts = ts or core.now()
    pts = []
    for w in snap.get("windows") or []:
        if w.get("pct") is not None:
            pts.append((aid, ts, "w:" + w["id"], w["pct"], w.get("resets")))
    for b in snap.get("balances") or []:
        if b.get("amount") is not None:
            pts.append((aid, ts, "b:" + b["id"], b["amount"], None))
    br = snap.get("breakdown") or {}
    reset = next((w.get("resets") for w in snap.get("windows") or [] if w["id"] == br.get("window")), None)
    for r in br.get("rows") or []:
        pts.append((aid, ts, "s:" + r["key"], r["pct"], reset))
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?,?)", (aid, ts, json.dumps(snap)))
        c.executemany("INSERT INTO points VALUES(?,?,?,?,?)", pts)


def poll(aid):
    with _busy_lock:
        if aid in _busy:
            return
        _busy.add(aid)
    s = st(aid)
    s["last_try"] = core.now()
    net_error = False
    try:
        row = account(aid)
        if not row:
            return
        prov = REGISTRY.get(row["provider"])
        if not prov:
            raise RuntimeError(f"unknown provider {row['provider']!r} (removed in this version?)")
        cr = core.creds(aid)
        if not cr:
            raise RuntimeError("not signed in: open Settings and connect this account")
        snap = prov.fetch(Account(row, cr))
        if not isinstance(snap, dict) or not (snap.get("windows") or snap.get("balances")):
            raise RuntimeError("the provider answered, but without any limit or balance (format changed?)")
        store(aid, snap)
        s.update(last_ok=core.now(), error=None, fails=0, limited=False, limit_hits=0)
    except core.HttpError as e:
        if e.code != 429:
            log_error(aid, f"{type(e).__name__}: {e}")
        else:
            n = min(s.get("limit_hits", 0), len(LIMITED_BACKOFF) - 1)
            wait = max(LIMITED_BACKOFF[n], min(e.retry_after or 0, 6 * 3600))
            s["limit_hits"] = s.get("limit_hits", 0) + 1
            when = datetime.fromtimestamp(core.now() + wait, core.tz()).strftime("%H:%M")
            log_error(aid, f"Rate limited by {e.host}: retrying at {when}. Showing the last good sample until then.")
            s.update(limited=True, limited_until=core.now() + wait)
    except Exception as e:
        # DNS failures, refused or reset connections and timeouts: the network is not up yet (after a power
        # cut everything starts at once) or blipped. HTTP errors are answers from the provider and back off.
        net_error = isinstance(e, OSError)
        log_error(aid, f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e))
        if not isinstance(e, (RuntimeError, core.HttpError, OSError, ValueError, KeyError)):
            traceback.print_exc()
    finally:
        base = int(row.get("interval") if row and row.get("interval") else core.setting("interval"))
        if s.get("limited") and s.get("limited_until"):
            s["next"] = s.pop("limited_until")
        elif net_error and s["fails"] <= NET_RETRIES:
            s["next"] = core.now() + min(NET_RETRY_AFTER, base)
        else:
            s["next"] = core.now() + base * (min(2 ** s["fails"], 12) if s["fails"] else 1)
        with _busy_lock:
            _busy.discard(aid)


def poll_now(aid):
    """Poll right away (blocking, used after connecting an account). Not while a provider's rate limit pauses
    the account: asking again only makes the pause longer."""
    s = st(aid)
    if s.get("limited") and s.get("next", 0) > core.now():
        return
    s["next"] = 0
    poll(aid)


def poller():
    last_prune = 0
    while True:
        try:
            for a in ([] if core.setting("demo") else accounts(enabled_only=True)):
                if st(a["id"])["next"] <= core.now() and a["id"] not in _busy:
                    _pool.submit(poll, a["id"])
            if time.time() - last_prune > 6 * 3600:
                prune()
                last_prune = time.time()
        except Exception:
            traceback.print_exc()
        try:
            auto_use_resets()
        except Exception:
            traceback.print_exc()
        wake.wait(15)
        wake.clear()


AUTO_LEAD_DEFAULT = 10      # minutes before the expiry a reset is used automatically
AUTO_FINAL = {"reset", "already_used", "not_limited", "cooldown", "ineligible", "unavailable"}


def auto_opts(options):
    o = (options or {}).get("auto_use") or {}
    lead = o.get("lead_min")
    lead = int(lead) if isinstance(lead, (int, float)) and 1 <= lead <= 24 * 60 else AUTO_LEAD_DEFAULT
    return {"enabled": bool(o.get("enabled")), "lead_min": lead}


def claims(aid):
    """Automatic uses of limit resets for this account: [{grant_id, expires, request_id, at, result, ...}]."""
    v = core.setting(f"auto_claims:{aid}")
    return v if isinstance(v, list) else []


def _save_claims(aid, rows):
    core.set_setting(f"auto_claims:{aid}", rows[-50:])


def auto_use_resets(now=None):
    """Spend a limit reset shortly before it expires (it would be lost anyway): only for accounts where auto-use
    is switched on, only resets the provider can use (grant id known), one per grant and expiry, never earlier
    than lead_min before the expiry and only when the limit it clears has something to give back."""
    if core.setting("demo"):
        return
    now = now or core.now()
    for a in accounts(enabled_only=True):
        prov = REGISTRY.get(a["provider"])
        ao = auto_opts(json.loads(a["options"] or "{}"))
        if not ao["enabled"] or not prov or not hasattr(prov, "use_reset"):
            continue
        ts, snap = latest(a["id"])
        if not snap:
            continue
        pct = {w["id"]: w.get("pct") for w in snap.get("windows") or []}
        done = claims(a["id"])
        seen = set()
        for r in snap.get("resets") or []:
            gid, exp = r.get("grant_id"), r.get("expires")
            if not gid or not exp or (gid, exp) in seen:
                continue
            seen.add((gid, exp))
            if not exp - ao["lead_min"] * 60 <= now < exp - 15:
                continue
            c = next((c for c in done if c["grant_id"] == gid and c["expires"] == exp), None)
            if c and (c.get("result") in AUTO_FINAL or now - c.get("tried", 0) < 60 or c.get("tries", 0) >= 6):
                continue
            used = pct.get(r.get("window"))
            if used is not None and used <= 0:
                continue                                       # nothing to give back
            if not c:
                c = {"grant_id": gid, "expires": exp, "title": r.get("title"), "window": r.get("window"),
                     "request_id": "br_" + core.secrets.token_urlsafe(16), "tries": 0}
                done.append(c)
            c.update(tried=now, tries=c["tries"] + 1, used_before=used)
            _save_claims(a["id"], done)
            try:
                res = prov.use_reset(Account(a, core.creds(a["id"])), gid, c["request_id"])
                c.update(result=str(res.get("result") or "unavailable"), reason=res.get("reason"), at=now,
                         resets_left=res.get("resets_left"))
            except core.HttpError as e:
                c.update(result="error", reason=f"HTTP {e.code}: {core.redact(e.body)[:160]}", at=now)
            except Exception as e:
                c.update(result="error", reason=core.redact(str(e))[:200], at=now)
            _save_claims(a["id"], done)
            core.log(f"account {a['id']}: auto-used limit reset {gid} ({r.get('title')}): {c['result']}"
                     + (f" ({c['reason']})" if c.get("reason") else ""))
            st(a["id"])["next"] = 0                            # read the cleared limit right away
            wake.set()


def prune():
    keep = int(core.setting("retention_days") or 400) * 86400
    with core.db() as c:
        c.execute("DELETE FROM points WHERE ts < ?", (core.now() - keep,))
        # full snapshots only for 14 days (the latest per account always stays)
        c.execute("DELETE FROM snapshots WHERE ts < ? AND ts NOT IN (SELECT MAX(ts) FROM snapshots GROUP BY account)",
                  (core.now() - 14 * 86400,))


# ---------------------------------------------------------------- analysis
def verdict(used, diff):
    """Graded pace text (diff = used % minus elapsed % of the window) and a level good|warn|crit."""
    if used >= 100:
        return "Limit reached", "crit"
    if diff > 25 or used >= 90:
        return "Running hot", "crit"
    for lo, text, lvl in ((15, "Well ahead of pace", "warn"), (5, "Ahead of pace", "warn"),
                          (1.5, "Slightly ahead of pace", "good"), (-1.5, "Right on pace", "good"),
                          (-5, "Slightly under pace", "good"), (-15, "Under pace", "good")):
        if diff > lo:
            return text, lvl
    return "Well under pace", "good"


def reset_verdict(used, diff):
    """Pace text for the reset view, where the goal is reaching 100 % before the reset credit expires."""
    if used >= 100:
        return "Limit reached, use your reset", "good"
    for lo, text, lvl in ((15, "Well ahead of pace", "good"), (5, "Ahead of pace", "good"),
                          (1.5, "Slightly ahead of pace", "good"), (-1.5, "Right on pace", "good"),
                          (-5, "Slightly under pace", "good"), (-15, "Under pace", "warn")):
        if diff > lo:
            return text, lvl
    return "Well under pace", "warn"


def reset_view(raw, r, now, aid, z):
    """The primary window cut off at a reset credit's expiry: ring, pace, forecast and burn-up run to that point."""
    p = r.get("plan") or {}
    start = raw["resets"] - raw["period"]
    dl = p.get("deadline")
    if not dl or dl <= now or dl <= start + 3600:
        return None
    vw = dict(raw, resets=dl, period=dl - start)
    out = analyse_window(vw, now, aid, z, True)
    if out.get("diff") is not None:
        out["state"], out["level"] = reset_verdict(out["pct"], out["diff"])
    out.update(mode="reset", expires=r.get("expires"), reset_title=r.get("title"), window_resets=raw["resets"])
    return out


def series(aid, key, since):
    with core.db() as c:
        return [(r["ts"], r["value"], r["reset"]) for r in c.execute(
            "SELECT ts, value, reset FROM points WHERE account=? AND key=? AND ts>? ORDER BY ts", (aid, key, since))]


def hour_key(ts, z):
    return int(datetime.fromtimestamp(ts, z).replace(minute=0, second=0, microsecond=0).timestamp())


def window_deltas(rows):
    """[(ts, value, reset)] -> [(ts, used since previous sample)], counting a reset as the new value."""
    out, prev = [], None
    for ts, v, reset in rows:
        if prev is not None:
            pr = prev[2]
            is_reset = (reset and pr and abs(reset - pr) > 3600) or (v < prev[1] - 0.5 and not (reset and pr))
            out.append((ts, v if is_reset else max(0.0, v - prev[1])))
        prev = (ts, v, reset)
    return out


def spend_deltas(rows, kind):
    """Money used between samples. remaining: drops count (top-ups ignored); spent: rises count, a drop = new cycle."""
    out, prev = [], None
    for ts, v, _ in rows:
        if prev is not None:
            if kind == "remaining":
                d = max(0.0, prev - v)
            else:
                d = v - prev if v >= prev else v
            out.append((ts, d))
        prev = v
    return out


def coverage(aid, since, z):
    with core.db() as c:
        return {hour_key(r["ts"], z) for r in c.execute("SELECT ts FROM snapshots WHERE account=? AND ts>?", (aid, since))} | \
            {hour_key(r["ts"], z) for r in c.execute("SELECT DISTINCT ts FROM points WHERE account=? AND ts>?", (aid, since))}


def bucket_hours(deltas, z):
    h = {}
    for ts, v in deltas:
        if v > 0:
            k = hour_key(ts, z)
            h[k] = h.get(k, 0) + v
    return h


FC_RUNS, FC_HALF_LIFE = 400, 10
# Soft limit on the spread: a run's distance from the median path d becomes W*tanh(d/W). Small deviations stay,
# big ones (one 60 % day drawn twice) are squeezed towards +-W but never cut off. W grows with the expected
# remaining usage (FC_SOFT of it, at least FC_SOFT_MIN points), so the band still widens further out.
FC_SOFT, FC_SOFT_MIN = 0.25, 3.0


def forecast(hourly, covered, now, used, reset, z):
    """Replay recorded days hour by hour (recency- and weekday-weighted) FC_RUNS times until the reset.
    Returns median/10-90 % band at the reset, the chance of reaching 100 % and when; None without a full past day."""
    today = datetime.fromtimestamp(now, z).date()
    count = {}
    for k in covered:
        d = datetime.fromtimestamp(k, z).date()
        if d < today and (today - d).days <= 42:
            count[d] = count.get(d, 0) + 1
    days = sorted(d for d, n in count.items() if n >= 20)
    if not days or not reset or reset <= now:
        return None
    prof = {d: [hourly.get(int(datetime(d.year, d.month, d.day, h, tzinfo=z).timestamp()), 0) for h in range(24)]
            for d in days}
    slots = []
    t = datetime.fromtimestamp(now, z).replace(minute=0, second=0, microsecond=0)
    while t.timestamp() < reset and len(slots) < 24 * 62:
        a, b = max(t.timestamp(), now), min((t + timedelta(hours=1)).timestamp(), reset)
        slots.append((t.date(), t.hour, max(0.0, (b - a) / 3600), int(b)))
        t += timedelta(hours=1)
    targets = sorted({s[0] for s in slots})
    weights = {}
    for td in targets:
        weights[td] = [0.5 ** ((today - d).days / FC_HALF_LIFE) *
                       (3 if d.weekday() == td.weekday() else 1.5 if (d.weekday() >= 5) == (td.weekday() >= 5) else 1)
                       for d in days]
    rng = random.Random(now // 3600)
    curves = []
    for _ in range(FC_RUNS):
        pick = {td: prof[rng.choices(days, weights[td])[0]] for td in targets}
        v, cur = used, []
        for d, h, frac, end in slots:
            v += pick[d][h] * frac
            cur.append(v)
        curves.append(cur)
    mid = FC_RUNS // 2
    for i in range(len(slots)):
        col = sorted(c[i] for c in curves)
        med = col[mid]
        w = max(FC_SOFT_MIN, FC_SOFT * (med - used))
        for c in curves:
            c[i] = max(used, med + w * math.tanh((c[i] - med) / w))
    hits = [next((slots[i][3] for i, v in enumerate(c) if v >= 100), None) for c in curves]
    n = FC_RUNS
    q = lambda vals, p: vals[min(n - 1, int(p * n))]
    step = max(1, len(slots) // 200)
    curve = []
    for i in list(range(0, len(slots), step)) + ([len(slots) - 1] if (len(slots) - 1) % step else []):
        col = sorted(c[i] for c in curves)
        curve.append([slots[i][3], round(q(col, .1), 2), round(q(col, .5), 2), round(q(col, .9), 2)])
    ends = sorted(c[-1] for c in curves)
    hit_ts = sorted(h for h in hits if h is not None)
    prob = len(hit_ts) / n
    typical = [round(sum(prof[d][h] for d in days) / len(days), 3) for h in range(24)]
    return {"p10": round(q(ends, .1), 2), "p50": round(q(ends, .5), 2), "p90": round(q(ends, .9), 2),
            "hit_prob": prob, "hit_at": hit_ts[len(hit_ts) // 2] if prob >= .5 else None,
            "hit_early": hit_ts[int(len(hit_ts) * .2)] if hit_ts else None, "days": len(days),
            "curve": curve, "typical_day": typical, "typical_total": round(sum(typical), 2)}


def plan_resets(credits, w, now):
    """Limit-reset credits (a free reset of the limit, mostly with an expiry date) against a limit window.

    A reset only pays off if the limit is reached before the window resets by itself and before the credit
    expires. For each credit (soonest expiry first) this finds the window in which maxing out is easiest: the
    current one (the rest up to 100 %) or a later one (a full 100 % between its start and the expiry), each window
    used for one credit only. The result says how much to use until when, per day, next to a normal day."""
    if not credits or not w or not w.get("resets") or not w.get("period") or w.get("pct") is None:
        return [dict(c, plan=None) for c in credits or []]
    fc = w.get("forecast") or {}
    typical = fc.get("typical_total")
    period, resets, used = w["period"], w["resets"], w["pct"]
    taken, out = set(), []
    for c in sorted(credits, key=lambda c: (c.get("expires") is None, c.get("expires") or 0)):
        exp = c.get("expires")
        if exp is not None and exp <= now:
            continue
        horizon = exp if exp is not None else resets + 2 * period
        opts = []
        if resets > now:
            opts.append((0, now, min(resets, horizon), max(0.0, 100 - used)))
        k, start = 1, resets
        while start < horizon and k <= 8:
            opts.append((k, start, min(start + period, horizon), 100.0))
            k, start = k + 1, start + period
        best = None
        for idx, a, b, need in opts:
            if idx in taken:
                continue
            days = max((b - a) / 86400, 1 / 24)
            rate = need / days
            if best is None or rate < best[4] - 1e-9:
                best = (idx, a, b, need, rate, days)
        plan = None
        if best:
            idx, a, b, need, rate, days = best
            taken.add(idx)
            fit = None
            if typical:
                fit = "easy" if rate <= typical * 1.1 else "busy" if rate <= typical * 2 else "hard"
            plan = {"window": idx, "current": idx == 0, "start": int(a), "deadline": int(b), "need": round(need, 1),
                    "days": round(days, 2), "per_day": round(rate, 1), "typical": typical, "fit": fit,
                    "on_course": bool(idx == 0 and fc.get("hit_prob", 0) >= .5 and (fc.get("hit_at") or b + 1) <= b),
                    "deadline_is_expiry": exp is not None and b >= exp}
        out.append(dict(c, plan=plan))
    return out


def manual_resets(options):
    """Resets entered by hand (providers whose reset count can't be read): [{"expires": ts|None}, ...]."""
    rows = (options or {}).get("manual_resets") or []
    return [{"title": "Limit reset", "expires": r.get("expires"), "what": "entered by you", "manual": True}
            for r in rows if isinstance(r, dict)]


def first_sample(aid):
    with core.db() as c:
        return c.execute("SELECT MIN(ts) FROM snapshots WHERE account=?", (aid,)).fetchone()[0]


def latest(aid):
    with core.db() as c:
        r = c.execute("SELECT ts, data FROM snapshots WHERE account=? ORDER BY ts DESC LIMIT 1", (aid,)).fetchone()
    return (r["ts"], json.loads(r["data"])) if r else (None, None)


def analyse_window(w, now, aid=None, z=None, full=False):
    out = dict(w)
    if w.get("pct") is None:
        return out
    used = w["pct"]
    if w.get("resets") and w.get("period"):
        start = w["resets"] - w["period"]
        el = min(max((now - start) / w["period"], 0), 1) * 100
        out.update(start=start, elapsed=round(el, 2), diff=round(used - el, 2))
        out["state"], out["level"] = verdict(used, used - el)
        out["projected"] = round(used / (el / 100), 1) if el > 2 else None
        out["per_day_left"] = max(100 - used, 0) / max((w["resets"] - now) / 86400, 0.01) if w["period"] >= 86400 else None
    else:
        out["level"] = "crit" if used >= 100 else "crit" if used >= 90 else "warn" if used >= 75 else "good"
        out["state"] = "Limit reached" if used >= 100 else f"{round(used)} % used"
    if aid is not None:
        rows = series(aid, "w:" + w["id"], now - 43 * 86400)
        d = window_deltas(rows)
        hourly = bucket_hours(d, z)
        t0 = datetime.fromtimestamp(now, z).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        out["today"] = round(sum(v for ts, v in d if ts >= t0), 3)
        out["spark"] = [round(hourly.get(hour_key(now - i * 3600, z), 0), 3) for i in range(23, -1, -1)]
        if w.get("resets") and w.get("period") and w["period"] >= 86400 and used < 100 and w.get("note") != "inactive":
            fc = forecast(hourly, coverage(aid, now - 43 * 86400, z), now, used, w["resets"], z)
            out["forecast"] = fc if full else ({k: v for k, v in fc.items() if k not in ("curve", "typical_day")} if fc else None)
            if fc:
                out["projected_linear"] = out.get("projected")
                out["projected"] = fc["p50"]
        if full:
            out["burn"] = [[ts, v] for ts, v, r in rows if out.get("start") and ts >= out["start"]]
    return out


def analyse_balance(b, now, aid, z):
    out = dict(b)
    rows = series(aid, "b:" + b["id"], now - 31 * 86400)
    d = spend_deltas(rows, b.get("kind") or "remaining")
    t0 = datetime.fromtimestamp(now, z).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    out["today"] = round(sum(v for ts, v in d if ts >= t0), 4)
    week = [v for ts, v in d if ts >= now - 7 * 86400]
    span = min(7, max((now - rows[0][0]) / 86400, 0)) if rows else 0
    out["per_day"] = round(sum(week) / span, 4) if span >= 0.5 else None
    hourly = bucket_hours(d, z)
    out["spark"] = [round(hourly.get(hour_key(now - i * 3600, z), 0), 4) for i in range(23, -1, -1)]
    if b.get("kind", "remaining") == "remaining" and out["per_day"] and b.get("amount") is not None:
        out["runway_days"] = round(b["amount"] / out["per_day"], 1)
    if b.get("limit") and b.get("amount") is not None:
        out["pct"] = round(100 * (b["amount"] if b.get("kind") == "spent" else b["limit"] - b["amount"]) / b["limit"], 2)
    return out


_view_cache, _view_locks, _cache_lock = {}, {}, threading.Lock()
VIEW_TTL = 15     # seconds; views only change when a poll stores a sample (plus the clock moving on)


def account_view(a, full=False, now=None):
    """Cached per account: identical requests within VIEW_TTL (or while one is being computed) share one result."""
    if now is not None:
        return _account_view(a, full, now)
    key = (a["id"], full)
    sig = (latest_ts(a["id"]), st(a["id"])["error"], a["label"], a["enabled"], a.get("interval"), a["options"],
           bool(core.creds(a["id"])))
    with _cache_lock:
        lk = _view_locks.setdefault(key, threading.Lock())
    with lk:
        hit = _view_cache.get(key)
        if hit and hit[1] == sig and time.time() - hit[0] < VIEW_TTL:
            return hit[2]
        v = _account_view(a, full, None)
        _view_cache[key] = (time.time(), sig, v)
        return v


def latest_ts(aid):
    with core.db() as c:
        return c.execute("SELECT MAX(ts) FROM snapshots WHERE account=?", (aid,)).fetchone()[0]


def _account_view(a, full=False, now=None):
    now = now or core.now()
    z = core.tz()
    aid = a["id"]
    prov = REGISTRY.get(a["provider"])
    ts, snap = latest(aid)
    s = st(aid)
    v = {"id": aid, "provider": a["provider"], "label": a["label"], "enabled": bool(a["enabled"]),
         "provider_name": prov.name if prov else a["provider"], "color": prov.color if prov else "#888",
         "mono": (prov.mono or prov.name[:1]) if prov else "?", "official": prov.official if prov else False,
         "category": prov.category if prov else "?", "connected": bool(core.creds(aid)),
         "last_ok": s["last_ok"], "last_try": s["last_try"], "error": s["error"], "error_at": s["error_at"],
         "limited": bool(s.get("limited")), "next_poll": s.get("next"),
         "interval": a.get("interval") or core.setting("interval"), "sample_ts": ts, "first_ts": first_sample(aid)}
    if not snap:
        v.update(windows=[], balances=[], plan=None)
        return v
    v["plan"] = snap.get("plan")
    v["options"] = json.loads(a["options"] or "{}")
    v["breakdown"] = (snap.get("breakdown") or {}).get("rows") or []
    v["info"] = snap.get("info") or []
    wins = snap.get("windows") or []
    # a window whose reset passed since the last sample is back at 0 until the next poll confirms it
    fixed = []
    for w in wins:
        if w.get("resets") and w["resets"] < now - 60 and w.get("period") and w.get("pct") is not None:
            r = w["resets"]
            while r < now:
                r += w["period"]
            w = dict(w, pct=0.0, used=0.0 if w.get("used") is not None else None, resets=r)
        fixed.append(w)
    wins = fixed
    v["windows"] = [analyse_window(w, now, aid, z, full and (w.get("primary") or w is wins[0])) for w in wins]
    v["balances"] = [analyse_balance(b, now, aid, z) for b in snap.get("balances") or []]
    pw = next((w for w in v["windows"] if w.get("primary")), v["windows"][0] if v["windows"] else None)
    v["primary"] = pw["id"] if pw else None
    v["auto_use"] = dict(auto_opts(v["options"]), supported=bool(prov and hasattr(prov, "use_reset")))
    v["auto_claims"] = claims(aid)[-10:]
    credits = (snap.get("resets") or []) + manual_resets(v["options"])
    if credits:
        byid = {w["id"]: w for w in v["windows"]}
        groups = {}
        for c in credits:
            wid = c.get("window") if c.get("window") in byid else None if c.get("window") else (pw["id"] if pw else None)
            groups.setdefault(wid, []).append(c)
        v["resets"] = sorted((dict(r, window=wid, window_label=byid[wid]["label"] if wid in byid else None)
                              for wid, cs in groups.items() for r in plan_resets(cs, byid.get(wid), now)),
                             key=lambda r: (r.get("expires") is None, r.get("expires") or 0))
        if full and pw:
            r = next((r for r in v["resets"] if r["window"] == pw["id"] and r.get("plan") and r["plan"]["current"]
                      and r["plan"]["need"] > 0), None)
            raw = next((w for w in wins if w["id"] == pw["id"]), None)
            if r and raw and raw.get("resets") and raw.get("period"):
                v["reset_view"] = reset_view(raw, r, now, aid, z)
            elif any(r["window"] == pw["id"] and r.get("plan") for r in v["resets"]):
                nxt = min((r["plan"]["start"] for r in v["resets"] if r["window"] == pw["id"] and r.get("plan")))
                v["reset_later"] = nxt
    if full:
        v.update(history(aid, pw, snap, now, z))
    return v


def history(aid, pw, snap, now, z):
    """Charts for the account page: per hour (48 h), per day (30 d), 14-day heatmap, peaks per window, spend."""
    out = {"names": {}}
    if pw:
        rows = series(aid, "w:" + pw["id"], now - 100 * 86400)
        br = snap.get("breakdown") or {}
        parts_rows = {}
        if br.get("window") == pw["id"]:
            for r in br.get("rows") or []:
                out["names"][r["key"]] = r["name"]
                parts_rows[r["key"]] = {ts: v for ts, v, _ in series(aid, "s:" + r["key"], now - 100 * 86400)}
        hourly, daily = {}, {}
        prev = None
        for ts, v, reset in rows:
            if prev is not None:
                is_reset = (reset and prev[2] and abs(reset - prev[2]) > 3600) or (v < prev[1] - 0.5 and not (reset and prev[2]))
                total = v if is_reset else max(0.0, v - prev[1])
                parts = {}
                for k, m in parts_rows.items():
                    if ts in m:
                        pv = 0 if is_reset else m.get(prev[0], m[ts])
                        parts[k] = max(0.0, m[ts] - pv)
                known = sum(parts.values())
                if known > total and known > 0:
                    parts = {k: x * total / known for k, x in parts.items()}
                elif total - known > 0.001:
                    share = {k: m.get(ts, 0) for k, m in parts_rows.items() if m.get(ts, 0) > 0}
                    stt = sum(share.values())
                    if stt > 0:
                        for k, x in share.items():
                            parts[k] = parts.get(k, 0) + (total - known) * x / stt
                    else:
                        parts["_total"] = parts.get("_total", 0) + total - known
                t = datetime.fromtimestamp(ts, z)
                for bucket, key in ((hourly, hour_key(ts, z)), (daily, t.strftime("%Y-%m-%d"))):
                    b = bucket.setdefault(key, {})
                    for k, x in parts.items():
                        if x > 0:
                            b[k] = b.get(k, 0) + x
            prev = (ts, v, reset)
        rnd = lambda d: {k: round(x, 3) for k, x in d.items()}
        t0 = datetime.fromtimestamp(now, z).replace(minute=0, second=0, microsecond=0)
        out["hourly"] = [[int((t0 - timedelta(hours=i)).timestamp()), rnd(hourly.get(int((t0 - timedelta(hours=i)).timestamp()), {}))]
                         for i in range(47, -1, -1)]
        d0 = datetime.fromtimestamp(now, z).date()
        out["daily"] = [[(d0 - timedelta(days=i)).isoformat(), rnd(daily.get((d0 - timedelta(days=i)).isoformat(), {}))]
                        for i in range(29, -1, -1)]
        heat = []
        for i in range(13, -1, -1):
            day = d0 - timedelta(days=i)
            heat.append([day.isoformat(), [round(sum(hourly.get(int(datetime(day.year, day.month, day.day, h, tzinfo=z).timestamp()), {}).values()), 3)
                                           for h in range(24)]])
        out["heat"] = heat
        peaks = []
        for ts, v, reset in rows:
            if reset and peaks and abs(reset - peaks[-1][0]) <= 3600:
                peaks[-1][1] = max(peaks[-1][1], v)
            elif reset:
                peaks.append([reset, v])
        out["peaks"] = peaks[-12:]
    spend = {}
    for b in snap.get("balances") or []:
        d = spend_deltas(series(aid, "b:" + b["id"], now - 31 * 86400), b.get("kind") or "remaining")
        days = {}
        for ts, x in d:
            k = datetime.fromtimestamp(ts, z).strftime("%Y-%m-%d")
            days[k] = days.get(k, 0) + x
        d0 = datetime.fromtimestamp(now, z).date()
        spend[b["id"]] = [[(d0 - timedelta(days=i)).isoformat(), round(days.get((d0 - timedelta(days=i)).isoformat(), 0), 4)]
                          for i in range(29, -1, -1)]
    out["spend"] = spend
    with core.db() as c:
        out["errors"] = [dict(r) for r in c.execute("SELECT ts, msg FROM errors WHERE account=? ORDER BY ts DESC LIMIT 5", (aid,))]
        out["samples"] = c.execute("SELECT COUNT(*) FROM snapshots WHERE account=?", (aid,)).fetchone()[0]
    return out


def overview():
    now = core.now()
    return {"now": now, "accounts": [account_view(a, now=now) for a in accounts()],
            "settings": {k: core.setting(k) for k in ("title", "timezone", "primary_account", "demo")}}
