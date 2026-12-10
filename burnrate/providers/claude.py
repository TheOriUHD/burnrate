"""Claude.ai subscriptions (Pro, Max, Team, Enterprise, ...) via the endpoint Claude Code's /usage uses (unofficial)."""
import re, time
from .. import core
from .base import Provider, OAuthPaste, Fields, Field, window, balance, HOUR, WEEK

USAGE = "https://api.anthropic.com/api/oauth/usage"


class ClaudeOAuth(OAuthPaste):
    id = "oauth"
    label = "Sign in with Claude.ai"
    help = ("Uses Claude Code's own sign-in. You log in on claude.com; afterwards platform.claude.com shows a code "
            "(code#state). Paste all of it here.")
    authorize_url = "https://claude.com/cai/oauth/authorize"
    token_url = "https://platform.claude.com/v1/oauth/token"
    redirect_uri = "https://platform.claude.com/oauth/code/callback"
    client_id = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"     # Claude Code's public OAuth client
    scope = "user:profile"
    refresh_scope = "user:profile"
    extra = {"code": "true"}
    paste_hint = "Paste the code shown on platform.claude.com, including the part after #."

    def token_extra(self, flow):
        return {"state": flow["state"]}


class Claude(Provider):
    id = "claude"
    name = "Claude"
    vendor = "Anthropic"
    color = "#d97757"
    blurb = "5-hour and weekly limits, per-model limits, extra usage, where the week went (Code / Chat / Cowork)"
    auths = [ClaudeOAuth(),
             Fields([Field("access_token", "OAuth access token", "secret", "sk-ant-oat01-…"),
                     Field("refresh_token", "Refresh token", "secret", "sk-ant-ort01-…", required=False)],
                    id="token", label="Paste a token",
                    help="An OAuth token from Claude Code (e.g. ~/.claude/.credentials.json). `claude setup-token` "
                         "tokens may lack the user:profile scope.")]

    def fetch(self, acct):
        d = self.get(acct, USAGE, headers={"anthropic-beta": "oauth-2025-04-20"})
        if not isinstance(d, dict) or "seven_day" not in d:
            raise RuntimeError("unexpected answer from the usage endpoint (format changed?)")
        out = parse(d)
        prof = self.profile(acct)
        if prof:
            out["plan"], out["info"] = plan_of(prof)
        rs = self.resets(acct)
        if rs is not None:
            out["resets"] = rs
        return out

    def resets(self, acct):
        """Limit resets held by the account (Claude Code's "/reset" grants), at most every 30 min; never fails
        the poll. The endpoint only answers for Claude Code's own client, so this request identifies as it."""
        hit = _grants.get(acct.id)
        if hit and time.time() - hit[0] < 1800:
            return hit[1]
        try:
            d = self.get(acct, USAGE + "?cedar_ember=1&skip_spend=1", headers=CLI_HEADERS)
        except Exception:
            return hit[1] if hit else None
        ce = d.get("cedar_ember") if isinstance(d, dict) else None
        rows = parse_grants(ce) if isinstance(ce, dict) and ce.get("eligible") is not False else []
        _grants[acct.id] = (time.time(), rows)
        return rows

    def use_reset(self, acct, grant_id, request_id):
        """Spend one limit reset: the same request Claude Code's /reset sends. Only called by the auto-use
        scheduler, never while reading. request_id makes a retry of the same claim idempotent."""
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", grant_id or "") or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id):
            raise ValueError("malformed grant or request id")
        org = ((self.profile(acct) or {}).get("organization") or {}).get("uuid")
        if not org:
            raise RuntimeError("no organization in the profile; cannot use a reset")
        d = self.get(acct, f"https://api.anthropic.com/api/organizations/{org}/reset_rate_limits", method="POST",
                     headers=CLI_HEADERS, body={"program": "cedar_ember", "grant_id": grant_id, "request_id": request_id})
        _grants.pop(acct.id, None)
        return d if isinstance(d, dict) else {"result": "unavailable"}

    def profile(self, acct):
        """Plan from /api/oauth/profile (what Claude Code reads), at most every 6 h; never fails the usage poll."""
        hit = _profiles.get(acct.id)
        if hit and time.time() - hit[0] < 6 * 3600:
            return hit[1]
        try:
            p = self.get(acct, PROFILE, headers={"anthropic-beta": "oauth-2025-04-20"})
        except Exception:
            return hit[1] if hit else None
        _profiles[acct.id] = (time.time(), p)
        return p


PROFILE = "https://api.anthropic.com/api/oauth/profile"
CLI_VERSION = "2.1.332"
CLI_HEADERS = {"anthropic-beta": "oauth-2025-04-20", "User-Agent": f"claude-cli/{CLI_VERSION} (external, cli)",
               "x-app": "cli", "anthropic-client-platform": "cli", "anthropic-client-version": CLI_VERSION}
_grants = {}       # account id -> (fetched at, reset rows)
CLEARS = {"seven_day": "week", "five_hour": "session"}


def parse_grants(ce):
    """One row per reset left: label, expiry (ends_at), the window it clears, usable now. Read only; never claimed."""
    out = []
    for g in ce.get("grants") or []:
        if not isinstance(g, dict) or g.get("paused"):
            continue
        clears = [c for c in g.get("clears") or [] if isinstance(c, str)]
        win = next((CLEARS[c] for c in clears if c in CLEARS), None)
        if win is None:                                    # e.g. a model's weekly limit ("Fable reset")
            name = next((c for c in clears), "") or (g.get("type") or "")
            win = "lim_" + "".join(ch for ch in name.replace("seven_day_", "").lower() if ch.isalnum()) + "weekly"
        for _ in range(max(0, int(core.num(g.get("resets_left")) or 0))):
            out.append({"title": g.get("label") or "Limit reset", "expires": core.iso_ts(g.get("ends_at")),
                        "grant_id": g.get("id") if isinstance(g.get("id"), str) else None,
                        "requires_limit": bool(g.get("use_requires_limit")),
                        "granted": core.iso_ts(g.get("starts_at")), "window": win, "clears": clears,
                        "usable_now": bool(g.get("usable_now")), "kind": g.get("type"),
                        "what": "resets the weekly limit" if "seven_day" in clears else
                                "resets the 5-hour limit" if "five_hour" in clears else
                                "resets the Fable limit" if "fable" in (g.get("label") or "").lower() else
                                "resets a model limit"})
    return out
_profiles = {}     # account id -> (fetched at, profile)


def plan_of(p):
    """(plan name, info rows) from the profile, e.g. plan_display_name "Ultra" or claude_max + ..._20x -> Max 20x."""
    org = p.get("organization") or {}
    acc = p.get("account") or {}
    name = org.get("plan_display_name") or (org.get("plan_display_label") or "").removesuffix(" plan").strip()
    tier = org.get("rate_limit_tier") or ""
    typ = org.get("organization_type") or ""
    if not name:
        mult = next((m for m in ("20x", "5x") if tier.endswith(m)), None)
        if "max" in typ or acc.get("has_claude_max"):
            name = "Max" + (f" {mult}" if mult else "")
        elif "pro" in typ or acc.get("has_claude_pro"):
            name = "Pro"
        elif typ:
            name = typ.replace("claude_", "").replace("_", " ").title()
    info = []
    if tier:
        info.append({"label": "Rate limit tier", "value": tier.replace("default_", "").replace("_", " ")})
    if org.get("subscription_status"):
        info.append({"label": "Subscription", "value": org["subscription_status"]})
    if org.get("has_extra_usage_enabled") is not None:
        info.append({"label": "Extra usage allowed", "value": "yes" if org["has_extra_usage_enabled"] else "no"})
    return name or None, info


def parse(d):
    w = []
    fh = d.get("five_hour")
    if isinstance(fh, dict) and fh.get("utilization") is not None:
        w.append(window("session", "5-hour session", fh["utilization"], resets=fh.get("resets_at"), period=5 * HOUR))
    sd = d.get("seven_day") or {}
    start = core.iso_ts(((d.get("seven_day_breakdown") or {}).get("window_started_at")))
    reset = core.iso_ts(sd.get("resets_at"))
    w.append(window("week", "Weekly", sd.get("utilization"), resets=reset,
                    period=(reset - start) if (reset and start) else WEEK, primary=True))
    seen = set()
    for l in d.get("limits") or []:
        if not isinstance(l, dict) or l.get("kind") == "weekly_all":
            continue
        sc = l.get("scope") or {}
        name = ((sc.get("model") or {}).get("display_name")) or (
            (sc.get("surface") or {}).get("display_name") if isinstance(sc.get("surface"), dict) else sc.get("surface"))
        label = (name + " weekly") if name else (l.get("kind") or "limit").replace("_", " ")
        seen.add(label.lower())
        w.append(window("lim_" + "".join(ch for ch in label.lower() if ch.isalnum()), label, l.get("percent"),
                        resets=l.get("resets_at"), period=WEEK, note=None if l.get("is_active") else "inactive"))
    for key, label in (("seven_day_sonnet", "Sonnet weekly"), ("seven_day_opus", "Opus weekly")):
        v = d.get(key)
        if isinstance(v, dict) and v.get("utilization") is not None and label.lower() not in seen:
            w.append(window(key, label, v["utilization"], resets=v.get("resets_at"), period=WEEK))
    bals = []
    ex = d.get("extra_usage")
    if isinstance(ex, dict) and ex.get("monthly_limit") is not None:
        dp = ex.get("decimal_places") or 0
        f = 10 ** dp
        bals.append(balance("extra", "Extra usage", (ex.get("used_credits") or 0) / f, ex.get("currency") or "USD",
                            limit=(ex.get("monthly_limit") or 0) / f, kind="spent",
                            note=None if ex.get("is_enabled") else ((ex.get("disabled_reason") or "off").replace("_", " "))))
    rows = ((d.get("seven_day_breakdown") or {}).get("rows")) or []
    br = [{"key": r["key"], "name": r.get("display_name") or r["key"], "pct": core.num(r.get("percent_of_limit")) or 0}
          for r in rows if isinstance(r, dict) and r.get("key")]
    return {"windows": w, "balances": bals, "breakdown": {"window": "week", "rows": br} if br else None}
