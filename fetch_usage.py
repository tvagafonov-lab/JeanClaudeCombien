"""
Получает данные с claude.ai через cloudscraper + sessionKey.
Сохраняет в monitor_usage_cache.json.

Формат кэша (2026-07, под текущую структуру API claude.ai/.../usage):
    {
      "plan": "Max 20x",                 # тариф из /api/organizations (организация с capability 'chat')
      "limits": [                        # динамический список активных лимитов — только те, что есть у тарифа
        {"kind": "session",       "label_key": "row_5h",   "pct": 15, "reset": ISO, "severity": "normal"},
        {"kind": "weekly_all",    "label_key": "row_week", "pct": 6,  "reset": ISO, "severity": "normal"},
        {"kind": "weekly_scoped", "label": "Fable",        "pct": 9,  "reset": ISO, "severity": "normal"}
      ],
      "credits": {"used": 0.0, "limit": None, "balance": 2.84, "curr": "EUR", "pct": 0, "enabled": False},
      "fh_pct": 15, "fh_reset": ISO,      # legacy: 5h; None, если у тарифа нет 5-часового окна (five_hour: null)
      "wd_pct": 6,  "wd_reset": ISO,      # legacy: неделя
      "fetched_at": ISO
    }
Источник в API: usage["limits"][] (унифицированный), usage["spend"] (кредиты/деньги),
usage["five_hour"]/["seven_day"] (legacy). Поля seven_day_sonnet/opus/omelette и extra_usage
устарели (приходят null) — больше не читаем напрямую, модельные лимиты берём из limits[].scope.
"""
import json, os, re, sys, threading
from pathlib import Path
from datetime import datetime, timezone

APPDATA    = Path(os.environ.get("APPDATA", Path.home()))
CLAUDE_DIR = APPDATA / "Claude"
CACHE_FILE = CLAUDE_DIR / "monitor_usage_cache.json"
SESSION    = CLAUDE_DIR / "monitor_session.json"
ORG_CACHE  = CLAUDE_DIR / "monitor_org.json"


_LOG          = CLAUDE_DIR / "monitor_fetch.log"
_LOG_FALLBACK = CLAUDE_DIR / f"monitor_fetch_{os.getpid()}.log"
_LOG_TIMEOUT  = 1.0


def _try_write(target: Path, line: str) -> bool:
    """Synchronous write to a log file with rotation. Returns True on
    success; on any exception returns False (caller falls through to
    the next tier)."""
    try:
        if target.exists() and target.stat().st_size > 64_000:
            tail = target.read_text(encoding="utf-8", errors="ignore")[-32_000:]
            tmp  = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(tail, encoding="utf-8")
            os.replace(tmp, target)
        with target.open("a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
        return True
    except Exception:
        return False


def _log(msg: str) -> None:
    """Append a single line to the rolling fetch log. The file is the
    smoking-gun for diagnosing 'why did setup pop up at 01:42'.

    Three-tier write to survive the incident-4 deadlock pattern:
      1. Shared `monitor_fetch.log` via a worker thread with a 1 s
         timeout. A zombie sibling process can hold a file handle in a
         way that makes the open or write block — by isolating the
         write on a daemon thread we never freeze the caller. The
         daemon thread is left to finish on its own (or never, if the
         lock outlives the process), which is harmless.
      2. Per-PID `monitor_fetch_<pid>.log`. Each interpreter writes its
         own file, so there is no shared handle to contend on. This
         file is the post-mortem source of truth when the shared log
         goes silent. Cleanup of old per-PID files happens at
         startup in claude_monitor.py.
      3. `sys.stderr`, which claude_monitor.py redirects into
         monitor_stderr.log at startup. Last resort, always
         non-blocking.
    """
    ts   = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts}  {msg}\n"

    shared_ok = {"v": False}
    def shared_writer():
        shared_ok["v"] = _try_write(_LOG, line)
    t = threading.Thread(target=shared_writer, daemon=True)
    t.start()
    t.join(_LOG_TIMEOUT)
    if shared_ok["v"]:
        return

    if _try_write(_LOG_FALLBACK, line):
        return

    try:
        sys.stderr.write(f"[_log-final-fallback] {line}")
        sys.stderr.flush()
    except Exception:
        pass


def _get_scraper(key: str):
    """Build a fresh cloudscraper, then warm it up with a no-auth GET to
    claude.ai/. Cloudflare hands out a fresh challenge token on that
    first hit; reusing it on the API call immediately after sidesteps
    the 'cold scraper gets challenged on auth endpoint' failure mode
    that can return a 403 even with a valid sessionKey."""
    import cloudscraper
    s = cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "mobile": False}
    )
    s.cookies.set("sessionKey", key, domain="claude.ai")
    try:
        s.get("https://claude.ai/", timeout=10)
    except Exception:
        pass   # warm-up is best-effort; the real call will surface any error
    return s


def _is_expired(r) -> bool:
    """True if the HTTP response indicates sessionKey is no longer valid.

    HTTP 401 is unambiguously an auth failure. 403 alone is NOT — Cloudflare
    serves 403 for bot-challenge pages too, and a fresh cloudscraper session
    occasionally hits one right after process restart. We only call 403
    'expired' when the body confirms it via Anthropic's structured error
    code; otherwise we treat it as transient and let backoff retry pick a
    new TLS fingerprint."""
    try:
        body = r.json()
    except ValueError:
        body = None
    code = ""
    if isinstance(body, dict):
        code = (body.get("error", {}).get("details") or {}).get("error_code", "")
    if code == "account_session_invalid":
        return True
    return r.status_code == 401


# The plan is re-read a few times a day, so an upgrade/downgrade shows up
# without restarting the overlay; in between the cached org record is used.
ORG_TTL_S = 6 * 3600


def _pick_chat_org(orgs) -> dict | None:
    """The claude.ai subscription org — the one with the 'chat' capability.
    An account can also own an API (Console) org in the same list, and the
    order is not guaranteed, so taking [0] blindly could read the wrong
    org's usage."""
    if not isinstance(orgs, list):
        return None
    for o in orgs:
        if isinstance(o, dict) and "chat" in (o.get("capabilities") or []):
            return o
    return orgs[0] if orgs and isinstance(orgs[0], dict) else None


def _plan_label(org: dict) -> str:
    """Human plan name from the org record: 'claude_max 20x' → 'Max 20x'.
    Source is analytics_subscription_plan, falling back to rate_limit_tier
    ('default_claude_max_20x' → 'Max 20x'); '' when neither is present."""
    raw = org.get("analytics_subscription_plan") or org.get("rate_limit_tier") or ""
    raw = re.sub(r"^(default_)?claude_", "", str(raw))
    words = raw.replace("_", " ").split()
    return " ".join(w if re.fullmatch(r"\d+x", w) else w.capitalize() for w in words)


def _get_org(s) -> dict | None:
    """{org_id, plan, tier, checked_at} for the claude.ai org, cached in
    monitor_org.json and refreshed every ORG_TTL_S. Returns None when the
    sessionKey was rejected (caller surfaces `error: expired`). A corrupt
    cache (partial write, missing key, manual edit) is dropped and
    re-fetched. If a refresh fails for any other reason the old record is
    kept and the refresh is retried on the next tick — the org_id is what
    the usage call needs, the plan is only shown."""
    cached = None
    if ORG_CACHE.exists():
        try:
            cached = json.loads(ORG_CACHE.read_text("utf-8"))
            if not cached.get("org_id"):
                raise KeyError("org_id")
        except (ValueError, KeyError, AttributeError):
            ORG_CACHE.unlink(missing_ok=True)
            cached = None
    if cached:
        try:
            age = (datetime.now(tz=timezone.utc)
                   - datetime.fromisoformat(cached["checked_at"])).total_seconds()
        except (KeyError, ValueError, TypeError):
            age = None          # pre-plan cache format → refresh now
        if age is not None and 0 <= age < ORG_TTL_S:
            return cached
    try:
        r = s.get("https://claude.ai/api/organizations", timeout=10)
        if _is_expired(r):
            return None
        org = _pick_chat_org(r.json())
        if org is None or not org.get("uuid"):
            raise ValueError("no usable organization in /api/organizations")
    except Exception:
        if cached:
            return cached
        raise
    info = {
        "org_id":     org["uuid"],
        "plan":       _plan_label(org),
        "tier":       org.get("rate_limit_tier"),
        "checked_at": datetime.now(tz=timezone.utc).isoformat(),
    }
    ORG_CACHE.write_text(json.dumps(info), encoding="utf-8")
    return info


_KIND_LABELS = {"session": "row_5h", "weekly_all": "row_week"}


def _money(m) -> float:
    """amount_minor + exponent → float (284 minor, exp 2 → 2.84)."""
    if not isinstance(m, dict):
        return 0.0
    a, e = m.get("amount_minor"), m.get("exponent")
    if a is None or e is None:
        return 0.0
    try:
        return a / (10 ** e)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _parse_limits(usage: dict) -> list:
    """Dynamic row list from usage['limits'][] — session, weekly_all, and any
    weekly_scoped model limits. Named kinds (session/weekly_all) carry an
    i18n label_key; scoped limits carry the model's display_name as `label`.
    Falls back to five_hour/seven_day if limits[] is absent."""
    rows = []
    for lim in (usage.get("limits") or []):
        kind = lim.get("kind")
        row = {
            "pct":      lim.get("percent") or 0,
            "reset":    lim.get("resets_at"),
            "severity": lim.get("severity") or "normal",
            "kind":     kind,
        }
        if kind in _KIND_LABELS:
            row["label_key"] = _KIND_LABELS[kind]
        else:
            model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
            if not model:
                continue   # unknown scoped limit without a model name — skip
            row["label"] = model
        rows.append(row)
    if rows:
        return rows
    # Fallback for an API shape without limits[]: synthesize from legacy blocks.
    for key, lk in (("five_hour", "row_5h"), ("seven_day", "row_week")):
        blk = usage.get(key)
        if isinstance(blk, dict):
            rows.append({"pct": blk.get("utilization") or 0,
                         "reset": blk.get("resets_at"),
                         "severity": "normal", "kind": key, "label_key": lk})
    return rows


def _parse_credits(usage: dict) -> dict:
    """Credits / money from usage['spend'] (replaces the retired extra_usage)."""
    spend   = usage.get("spend") or {}
    used    = spend.get("used") or {}
    balance = (spend.get("balance") or {}).get("money") or {}
    limit   = spend.get("limit") or {}
    # When spend is disabled we show `balance` (in its own currency, usually
    # EUR here); when enabled we show used/limit. Prefer the balance currency
    # for display since balance is the common case, falling back to used's.
    return {
        "used":    _money(used),
        "limit":   _money(limit) if limit else None,
        "balance": _money(balance),
        "curr":    balance.get("currency") or used.get("currency") or "",
        "pct":     spend.get("percent") or 0,
        "enabled": bool(spend.get("enabled")),
    }


def fetch_and_save() -> dict:
    if not SESSION.exists():
        _log("no_session: session file missing")
        return {"error": "no_session"}

    key = json.loads(SESSION.read_text("utf-8")).get("sessionKey", "")
    if not key:
        _log("no_session: empty sessionKey field")
        return {"error": "no_session"}

    s = _get_scraper(key)
    try:
        org = _get_org(s)
        if org is None:
            _log("expired: orgs endpoint reported invalid session")
            return {"error": "expired"}
        org_id = org["org_id"]

        r = s.get(
            f"https://claude.ai/api/organizations/{org_id}/usage", timeout=15
        )
        if _is_expired(r):
            ORG_CACHE.unlink(missing_ok=True)
            _log(f"expired: usage endpoint reported invalid session "
                 f"(status={r.status_code} body={r.text[:120]!r})")
            return {"error": "expired"}
        usage = r.json()

        fh = usage.get("five_hour") or {}
        sd = usage.get("seven_day") or {}
        result = {
            "plan":    org.get("plan") or "",
            "limits":  _parse_limits(usage),
            "credits": _parse_credits(usage),
            # legacy 5h/week, kept for older readers of the cache. five_hour
            # is null on plans without a 5-hour window (e.g. Max 20x as of
            # 2026-11) — then fh_pct is None rather than a fake 0 %.
            "fh_pct":   (fh.get("utilization") or 0) if fh else None,
            "fh_reset": fh.get("resets_at"),
            "wd_pct":   sd.get("utilization") or 0,
            "wd_reset": sd.get("resets_at"),
            "fetched_at": datetime.now(tz=timezone.utc).isoformat(),
        }

        CACHE_FILE.write_text(json.dumps(result, indent=2), encoding="utf-8")
        cr = result["credits"]
        fh_txt = "-" if result["fh_pct"] is None else result["fh_pct"]
        _log(f"ok: plan={result['plan'] or '?'} fh={fh_txt} wd={result['wd_pct']} "
             f"limits={len(result['limits'])} "
             f"bal={cr['balance']:.2f}{cr['curr']}")
        return result
    finally:
        # Close the scraper's connection pool on EVERY call. _get_scraper
        # builds a FRESH cloudscraper each time (to dodge Cloudflare
        # fingerprint blocks). Leaving each one's requests.Session open
        # leaked sockets / TLS contexts that piled up over hours until the
        # long-lived process wedged and every fetch failed silently while a
        # fresh process still fetched in 3 s — the "silent-fetch zombie"
        # (layer 2, incidents 2026-06-22…29). Closing here releases the
        # pool deterministically so the process doesn't accumulate state.
        try:
            s.close()
        except Exception:
            pass


if __name__ == "__main__":
    import pprint
    pprint.pprint(fetch_and_save())
