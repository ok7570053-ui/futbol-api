from collections import Counter, deque
import json
import math
from copy import deepcopy
import os
import re
import tempfile
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests

APISPORTS_KEY = os.environ.get("APISPORTS_KEY", "").strip()
APISPORTS_BASE_URL = "https://v3.football.api-sports.io"
OUTPUT_FILE = "maclar.json"
STANDINGS_FILE = "standings.json"
# Repoya form_cache.json ve squad_cache.json dosyaları eklenmez; önbellekler çalışma süresince RAM'de tutulur.
FORM_CACHE_TTL_HOURS = float(os.environ.get("FORM_CACHE_TTL_HOURS", "12"))
SQUAD_CACHE_TTL_HOURS = float(os.environ.get("SQUAD_CACHE_TTL_HOURS", "168"))
RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "3"))
# Optional next-day bulletin, not a new historical retention period.
LOOKAHEAD_DAYS = max(0,min(1,int(os.getenv("LOOKAHEAD_DAYS","1"))))
TR_TZ = ZoneInfo("Europe/Istanbul")

# İstersen lig filtreleme için kullanabilirsin; boş bırakırsan gelen tüm maçları alır
TARGET_LEAGUES = []

DEFAULT_STANDINGS_LEAGUES = [203, 39, 140, 135, 78, 61, 2, 3]
SYNC_ACTIVE_LEAGUES = os.environ.get("SYNC_ACTIVE_LEAGUES", "0").lower() in {"1", "true", "yes"}
MAX_ACTIVE_STANDINGS_PER_RUN = int(os.environ.get("MAX_ACTIVE_STANDINGS_PER_RUN", "25"))
STANDINGS_MAX_AGE_HOURS = float(os.environ.get("STANDINGS_MAX_AGE_HOURS", "6"))
APISPORTS_SEASON = int(os.environ.get("APISPORTS_SEASON", "2026"))

MAX_REQ_PER_MIN = int(os.environ.get("MAX_REQ_PER_MIN", "240"))
MIN_REQ_INTERVAL = float(os.environ.get("MIN_REQ_INTERVAL", "0.15"))
ENABLE_PLAYERS = os.environ.get("ENABLE_PLAYERS", "1").lower() in {"1", "true", "yes"}
MAX_PLAYER_BACKFILL_PER_RUN = int(os.environ.get("MAX_PLAYER_BACKFILL_PER_RUN", "120"))

ENABLE_TEAM_FORM = os.environ.get("ENABLE_TEAM_FORM", "1").lower() in {"1", "true", "yes"}
MAX_TEAM_FORM_PER_RUN = int(os.environ.get("MAX_TEAM_FORM_PER_RUN", "180"))

_REQ_TIMESTAMPS = deque()
_LAST_REQ_AT = 0.0
_MEMORY_FORM_CACHE = {}
_MEMORY_SQUAD_CACHE = {}
RUN_MAX_REQUESTS = int(os.getenv("RUN_MAX_REQUESTS", "500"))
DAILY_RESERVE = int(os.getenv("DAILY_RESERVE", "20"))
LINEUP_WINDOW_MIN = int(os.getenv("LINEUP_WINDOW_MIN", "90"))
MAX_TEAM_STATS_PER_RUN = int(os.getenv("MAX_TEAM_STATS_PER_RUN", "180"))
ODDS_CHECK_INTERVAL_HOURS = float(os.getenv("ODDS_CHECK_INTERVAL_HOURS", "0.25"))
MAX_PRIORITY_ODDS_PER_RUN = max(0, int(os.getenv("MAX_PRIORITY_ODDS_PER_RUN", "100")))
# Give today/near-tomorrow matches a price-reference opportunity before optional detail calls.
PRIORITY_ODDS_WINDOW_MIN = max(300, min(1440, int(os.getenv("PRIORITY_ODDS_WINDOW_MIN", "1440"))))
MAX_RESULT_BACKFILL_PER_RUN = max(0, int(os.getenv("MAX_RESULT_BACKFILL_PER_RUN", "30")))
_LAST_API_STATUS = "NOT_REQUESTED"
_DAILY_REMAINING = None
_REQUEST_COUNT = 0
_API_COUNTS = Counter()
_CACHE_HITS = 0
_RUN_CACHE = {}
SPORTING_DONE = {"FT", "AET", "PEN"}


STATUS_MAP = {
    "TBD": "Baslamadi",
    "NS": "Baslamadi",
    "1H": "Canli",
    "2H": "Canli",
    "ET": "Canli",
    "BT": "Devre Arasi",
    "P": "Canli",
    "LIVE": "Canli",
    "HT": "Devre Arasi",
    "FT": "Bitti",
    "AET": "Bitti",
    "PEN": "Bitti",
    "PST": "Ertelendi",
    "SUSP": "Askida",
    "INT": "Askida",
    "CANC": "Iptal",
    "ABD": "Iptal",
    "AWD": "Bitti",
    "WO": "Bitti",
}

LIVE_CODES = {"1H", "2H", "ET", "BT", "P", "LIVE", "HT"}
FINISHED_CODES = {"FT", "AET", "PEN", "AWD", "WO", "CANC", "ABD"}
DONE_MATCH_CODES = {"FT", "AET", "PEN", "AWD", "WO"}
STATS_ELIGIBLE_CODES = LIVE_CODES | DONE_MATCH_CODES


def norm_team(name):
    s = unicodedata.normalize("NFD", str(name or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_stat_key(label):
    s = unicodedata.normalize("NFD", str(label or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def parse_stat_value(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return val
    text = str(val).strip()
    if not text:
        return None
    if text.endswith("%"):
        try:
            return float(text[:-1].strip())
        except ValueError:
            return text
    try:
        if "." in text:
            return float(text)
        return int(text)
    except ValueError:
        return text


def get_tr_window():
    now_tr = datetime.now(TR_TZ)
    start_tr = now_tr.replace(hour=0, minute=0, second=0, microsecond=0)
    target_date_str = start_tr.strftime("%Y-%m-%d")
    prev_date_str = (start_tr - timedelta(days=1)).strftime("%Y-%m-%d")
    return target_date_str, prev_date_str, now_tr


def get_season_year(dt_tr):
    raw_env = os.environ.get("APISPORTS_SEASON", "").strip()
    if raw_env.isdigit():
        return int(raw_env)
    return dt_tr.year if dt_tr.month >= 7 else dt_tr.year - 1


def should_include_match(dt_tr, target_date_str, prev_date_str):
    next_day = (datetime.fromisoformat(target_date_str) + timedelta(days=1)).date().isoformat()
    return dt_tr.strftime("%Y-%m-%d") in ({target_date_str,prev_date_str,next_day} if LOOKAHEAD_DAYS else {target_date_str,prev_date_str})


def _headers():
    return {
        "x-apisports-key": APISPORTS_KEY,
        "Accept": "application/json",
    }


def _wait_for_rate_slot():
    global _LAST_REQ_AT
    now = time.monotonic()

    gap = now - _LAST_REQ_AT
    if gap < MIN_REQ_INTERVAL:
        time.sleep(MIN_REQ_INTERVAL - gap)

    now = time.monotonic()
    while _REQ_TIMESTAMPS and (now - _REQ_TIMESTAMPS[0]) >= 60.0:
        _REQ_TIMESTAMPS.popleft()

    if len(_REQ_TIMESTAMPS) >= MAX_REQ_PER_MIN:
        sleep_for = 60.0 - (now - _REQ_TIMESTAMPS[0]) + 0.5
        if sleep_for > 0:
            print(f"[PACE] Dakikalik limit kovasi dolu, {sleep_for:.1f}s bekleniyor...")
            time.sleep(sleep_for)
            now = time.monotonic()
            while _REQ_TIMESTAMPS and (now - _REQ_TIMESTAMPS[0]) >= 60.0:
                _REQ_TIMESTAMPS.popleft()

    ts = time.monotonic()
    _REQ_TIMESTAMPS.append(ts)
    _LAST_REQ_AT = ts


def _safe_get_response(path, params=None):
    global _LAST_API_STATUS, _DAILY_REMAINING, _REQUEST_COUNT, MAX_REQ_PER_MIN
    def fail(status):
        global _LAST_API_STATUS
        _LAST_API_STATUS = status
        _API_COUNTS[status] += 1
        return None
    if not APISPORTS_KEY:
        return fail("INVALID_API_KEY")
    for attempt in range(3):
        if _REQUEST_COUNT >= RUN_MAX_REQUESTS or (_DAILY_REMAINING is not None and _DAILY_REMAINING <= DAILY_RESERVE):
            return fail("QUOTA_EXHAUSTED")
        _wait_for_rate_slot()
        _REQUEST_COUNT += 1
        try:
            resp = requests.get(f"{APISPORTS_BASE_URL}{path}", headers=_headers(), params=params, timeout=25)
            headers = {str(k).lower(): v for k,v in resp.headers.items()}
            try:
                if "x-ratelimit-requests-remaining" in headers:
                    _DAILY_REMAINING = int(headers["x-ratelimit-requests-remaining"])
                if "x-ratelimit-limit" in headers:
                    MAX_REQ_PER_MIN = max(1,min(MAX_REQ_PER_MIN,int(headers["x-ratelimit-limit"])))
            except (ValueError, TypeError):
                pass
            if resp.status_code == 429:
                if _DAILY_REMAINING is not None and _DAILY_REMAINING <= DAILY_RESERVE:
                    return fail("QUOTA_EXHAUSTED")
                if attempt < 2:
                    try: delay=max(1,float(headers.get("retry-after",20)))
                    except (ValueError,TypeError): delay=20
                    if delay > 60: return fail("RATE_LIMITED")
                    time.sleep(delay)
                    continue
                return fail("RATE_LIMITED")
            if resp.status_code in (401,403): return fail("INVALID_API_KEY" if resp.status_code==401 else "PLAN_RESTRICTED")
            if resp.status_code >= 500 and attempt < 2:
                time.sleep(2**attempt); continue
            if resp.status_code != 200: return fail("HTTP_ERROR")
            payload=resp.json()
            if not isinstance(payload,dict): return fail("MALFORMED_RESPONSE")
            errors=payload.get("errors")
            if errors:
                msg=str(errors).lower()
                if "rate" in msg and "limit" in msg: return fail("RATE_LIMITED")
                if "quota" in msg or "request limit" in msg: return fail("QUOTA_EXHAUSTED")
                if "plan" in msg or "subscription" in msg: return fail("PLAN_RESTRICTED")
                return fail("API_ERROR")
            if "response" not in payload or not isinstance(payload["response"],(list,dict)):
                return fail("MALFORMED_RESPONSE")
            result=payload["response"]
            _LAST_API_STATUS="SUCCESS" if result else "SUCCESS_EMPTY"
            _API_COUNTS[_LAST_API_STATUS]+=1
            return result
        except requests.Timeout:
            if attempt==2: return fail("REQUEST_TIMEOUT")
        except requests.RequestException:
            if attempt==2: return fail("NETWORK_ERROR")
        except ValueError:
            return fail("MALFORMED_RESPONSE")
        time.sleep(2**attempt)
    return fail("NETWORK_ERROR")


def dedupeById(items, id_getter=None):
    if not isinstance(items, list):
        return []
    seen = set()
    result = []
    for idx, item in enumerate(items):
        if id_getter is not None:
            raw_id = id_getter(item)
        elif isinstance(item, dict):
            player = item.get("player") or item.get("oyuncu") or {}
            raw_id = (
                player.get("id")
                if isinstance(player, dict) and player.get("id") is not None
                else item.get("id")
            )
        else:
            raw_id = None

        if raw_id is not None and str(raw_id).strip() != "":
            key = f"id:{str(raw_id).strip()}"
        elif isinstance(item, dict):
            player = item.get("player") or item.get("oyuncu") or {}
            name_val = (
                (player.get("name") or player.get("isim"))
                if isinstance(player, dict)
                else (item.get("name") or item.get("isim"))
            )
            pos_val = (
                (player.get("pos") or item.get("pos"))
                if isinstance(player, dict)
                else item.get("pos")
            )
            key = f"fallback:{norm_team(name_val)}|{str(pos_val or '').strip()}|{idx}"
        else:
            key = f"raw:{idx}:{repr(item)}"

        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _normalize_player_entry(entry):
    if not isinstance(entry, dict):
        return entry
    normalized = dict(entry)
    player_obj = normalized.get("player")
    if isinstance(player_obj, dict):
        p = dict(player_obj)
        name_val = p.get("name") or p.get("isim") or normalized.get("name") or normalized.get("isim")
        num_val = p.get("number")
        if num_val is None:
            num_val = normalized.get("number",normalized.get("numara"))
        if num_val is None:
            num_val = normalized.get("sayı")
        if num_val is None:
            num_val = normalized.get("sayi")
        if num_val is None:
            num_val = normalized.get("forma")
        if name_val is not None:
            p["name"] = name_val
            p["isim"] = name_val
        if num_val is not None:
            p["number"] = num_val
        normalized["player"] = p
        if name_val is not None:
            normalized["name"] = name_val
            normalized["isim"] = name_val
        if num_val is not None:
            normalized["numara"] = num_val
            normalized["sayı"] = num_val
    else:
        name_val = normalized.get("name") or normalized.get("isim")
        num_val = normalized.get("numara")
        if num_val is None:
            num_val = normalized.get("sayı")
        if num_val is None:
            num_val = normalized.get("sayi")
        if num_val is None:
            num_val = normalized.get("forma")
        if name_val is not None:
            normalized["name"] = name_val
            normalized["isim"] = name_val
        if num_val is not None:
            normalized["numara"] = num_val
            normalized["sayı"] = num_val
    return normalized


def _normalize_lineup_entry(entry):
    if not isinstance(entry, dict):
        return entry
    normalized = dict(entry)
    raw_xi = normalized.get("startXI")
    if raw_xi is None:
        raw_xi = normalized.get("starters") or []
    raw_sub = normalized.get("substitutes")
    if raw_sub is None:
        raw_sub = normalized.get("yerine geçenler") or normalized.get("yerine_gecenler") or []

    norm_xi = dedupeById([_normalize_player_entry(x) for x in raw_xi if isinstance(x, dict)])
    xi_ids = {
        str((x.get("player") or x.get("oyuncu") or x).get("id"))
        for x in norm_xi
        if isinstance(x, dict) and (x.get("player") or x.get("oyuncu") or x).get("id") is not None
    }
    norm_sub = [
        x for x in dedupeById([_normalize_player_entry(x) for x in raw_sub if isinstance(x, dict)])
        if str((x.get("player") or x.get("oyuncu") or x).get("id")) not in xi_ids
    ]
    normalized["startXI"] = norm_xi
    normalized["substitutes"] = norm_sub
    normalized["yerine geçenler"] = norm_sub
    return normalized


def normalize_lineups_payload(lineups):
    if isinstance(lineups, list):
        cleaned = [_normalize_lineup_entry(x) for x in lineups if isinstance(x, dict)]
        return dedupeById(
            cleaned,
            id_getter=lambda e: str(((e.get("team") or e.get("takım") or {}).get("id") or "")),
        )
    if isinstance(lineups, dict):
        out = dict(lineups)
        for key in ("lineups", "kadrolar"):
            if isinstance(out.get(key), list):
                out[key] = [_normalize_lineup_entry(x) for x in out[key] if isinstance(x, dict)]
        for side in ("home", "away"):
            block = out.get(side)
            if isinstance(block, dict):
                nb = dict(block)
                starters = nb.get("starters") or nb.get("startXI") or []
                subs = nb.get("substitutes") or nb.get("yerine geçenler") or []
                nb["startXI"] = dedupeById([_normalize_player_entry(x) for x in starters if isinstance(x, dict)])
                nb["substitutes"] = dedupeById([_normalize_player_entry(x) for x in subs if isinstance(x, dict)])
                out[side] = nb
        return out
    return lineups


def _has_valid_lineups(lineups):
    return any(bool(x.get("startXI") or x.get("starters")) for x in lineup_rows(lineups))


def _has_valid_players(players):
    if not isinstance(players,list): return False
    return any(isinstance(r,dict) and isinstance(r.get("team"),dict) and r["team"].get("id") is not None and any(isinstance(p,dict) and isinstance(p.get("player"),dict) and p["player"].get("id") is not None for p in r.get("players") or []) for r in players)


def _has_valid_odds(odds):
    if not isinstance(odds, dict):
        return False
    if odds.get("fetch_status") in {"SUCCESS", "SUCCESS_EMPTY", "ERROR", "UNSUPPORTED"}:
        return True  # snapshot state, not proof of an open individual market
    return bool(odds.get("bookmakers")) or any(isinstance(odds.get(k), list) and odds[k]
               for k in ("mac_sonucu", "alt_ust", "kg_var"))


def _quote_blocked(row):
    if not isinstance(row, dict):
        return False
    truth = lambda x: x is True or str(x).lower() in {"true", "1"}
    return any(truth(row.get(k)) for k in ("suspended", "blocked", "closed", "stopped", "is_suspended", "is_closed",
                                           "isSuspended", "isClosed", "isBlocked")) or any(row.get(k) is False for k in
            ("active", "available", "enabled", "open", "is_open")) or str(row.get("status") or "").lower() in {
            "suspended", "closed", "blocked", "inactive", "disabled", "stopped", "unavailable"}


def _normalize_odd_values(values):
    if not isinstance(values, list):
        return None
    cleaned = []
    for item in values:
        if not isinstance(item, dict) or _quote_blocked(item):
            continue
        try:
            odd_val = float(str(item.get("odd")).replace(",", ".").strip())
        except (TypeError, ValueError):
            continue
        if not math.isfinite(odd_val) or odd_val <= 1.0:
            continue
        cleaned.append({"value": item.get("value"), "odd": odd_val})
    return cleaned or None

def _normalize_form_str(val):
    if not val:
        return ""
    if isinstance(val, dict):
        val = val.get("form") or val.get("form_son5") or val.get("ev") or val.get("deplasman") or ""
    trans = str.maketrans({"W": "G", "D": "B", "L": "M"})
    s = re.sub(r"[^WDLGBM]", "", str(val).upper().translate(trans))
    return s[-5:]


def load_form_cache(filepath=None):
    now_ts = datetime.now(timezone.utc).timestamp()
    max_age_sec = FORM_CACHE_TTL_HOURS * 3600.0
    cleaned = {}
    for k, entry in list(_MEMORY_FORM_CACHE.items()):
        if isinstance(entry, dict):
            ts = float(entry.get("ts") or 0)
            val = _normalize_form_str(entry.get("form"))
            if val and (now_ts - ts) <= max_age_sec:
                cleaned[str(k)] = val
    return cleaned


def save_form_cache(form_cache, filepath=None):
    now_ts = datetime.now(timezone.utc).timestamp()
    _MEMORY_FORM_CACHE.clear()
    for k, v in (form_cache or {}).items():
        norm_v = _normalize_form_str(v)
        if norm_v:
            _MEMORY_FORM_CACHE[str(k)] = {"form": norm_v, "ts": now_ts}


def load_squad_cache(filepath=None):
    now_ts = datetime.now(timezone.utc).timestamp()
    max_age_sec = SQUAD_CACHE_TTL_HOURS * 3600.0
    cleaned = {}
    for tid, entry in list(_MEMORY_SQUAD_CACHE.items()):
        if not isinstance(entry, dict):
            continue
        ts = float(entry.get("ts") or 0)
        if ts and (now_ts - ts) > max_age_sec:
            continue
        lineup = _normalize_lineup_entry(entry.get("lineup") or entry)
        if lineup.get("startXI"):
            cleaned[str(tid)] = {"lineup": lineup, "ts": ts or now_ts}
    return cleaned


def save_squad_cache(squad_cache, filepath=None):
    now_ts = datetime.now(timezone.utc).timestamp()
    _MEMORY_SQUAD_CACHE.clear()
    for tid, entry in (squad_cache or {}).items():
        if not isinstance(entry, dict):
            continue
        lineup = _normalize_lineup_entry(entry.get("lineup") or entry)
        if lineup.get("startXI"):
            _MEMORY_SQUAD_CACHE[str(tid)] = {
                "lineup": lineup,
                "ts": float(entry.get("ts") or now_ts),
            }


def _record_squad_cache_from_lineups(lineups, squad_cache):
    norm_list = normalize_lineups_payload(lineups)
    if not isinstance(norm_list, list):
        return
    now_ts = datetime.now(timezone.utc).timestamp()
    for entry in norm_list:
        if not isinstance(entry, dict):
            continue
        team = entry.get("team") or entry.get("takım") or {}
        tid = team.get("id")
        if tid is None:
            continue
        clean_entry = _normalize_lineup_entry(entry)
        if clean_entry.get("startXI"):
            squad_cache[str(tid)] = {"lineup": clean_entry, "ts": now_ts}


def _build_squad_cache_fallback(match, squad_cache):
    ev_id = str(match.get("ev_id") or "")
    dep_id = str(match.get("dep_id") or "")
    ev_entry = squad_cache.get(ev_id)
    dep_entry = squad_cache.get(dep_id)
    if not ev_entry and not dep_entry:
        return None
    entries = []
    if ev_entry:
        ev_lineup = dict(ev_entry["lineup"])
        ev_lineup["source"] = "squad_cache"
        ev_lineup["cache_side"] = "home"
        entries.append(ev_lineup)
    if dep_entry:
        dep_lineup = dict(dep_entry["lineup"])
        dep_lineup["source"] = "squad_cache"
        dep_lineup["cache_side"] = "away"
        entries.append(dep_lineup)
    return {
        "status": "cached",
        "source": "squad_cache",
        "lineups": dedupeById(
            entries,
            id_getter=lambda e: str(((e.get("team") or e.get("takım") or {}).get("id") or e.get("cache_side") or "")),
        ),
    }


def _atomic_json_write(filepath, data):
    directory = os.path.dirname(os.path.abspath(filepath)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            # Compact JSON reduces transfer size and parse allocation without losing data.
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def fetch_team_last5_form(team_id, form_cache):
    tid_str = str(team_id or "").strip()
    if not tid_str:
        return ""
    if tid_str in form_cache:
        return form_cache[tid_str]

    rows = _safe_get_response(
        "/fixtures",
        {
            "team": tid_str,
            "last": 5,
            "status": "FT-AET-PEN-AWD-WO",
        },
    )
    if not rows:
        rows = _safe_get_response(
            "/fixtures",
            {
                "team": tid_str,
                "season": APISPORTS_SEASON,
                "last": 5,
                "status": "FT-AET-PEN-AWD-WO",
            },
        )
    if not rows:
        form_cache[tid_str] = ""
        return ""

    chars = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        teams = item.get("teams") or {}
        goals = item.get("goals") or {}
        home = teams.get("home") or {}
        away = teams.get("away") or {}
        h_id = str(home.get("id") or "")
        a_id = str(away.get("id") or "")
        h_goals = goals.get("home")
        a_goals = goals.get("away")
        if h_goals is None or a_goals is None:
            continue

        if h_id == tid_str:
            team_g, opp_g = h_goals, a_goals
        elif a_id == tid_str:
            team_g, opp_g = a_goals, h_goals
        else:
            continue

        if team_g > opp_g:
            chars.append("G")
        elif team_g < opp_g:
            chars.append("M")
        else:
            chars.append("B")

    form_str = "".join(chars[-5:])
    form_cache[tid_str] = form_str
    return form_str


def build_stats_payload(stat_rows, home_id=None, away_id=None):
    if not isinstance(stat_rows,list): return None,None,None,None
    lookup={str((r.get("team") or {}).get("id")):r.get("statistics") or [] for r in stat_rows if isinstance(r,dict)}
    home_stats=lookup.get(str(home_id),[]); away_stats=lookup.get(str(away_id),[])
    if not home_stats and not away_stats: return None,None,None,None
    ozet={}
    for side,rows in (("ev",home_stats),("deplasman",away_stats)):
        for r in rows:
            k=norm_stat_key(r.get("type"))
            if k: ozet.setdefault(k,{"ev":None,"deplasman":None})[side]=parse_stat_value(r.get("value"))
    xg=ozet.get("expected_goals") or ozet.get("xg") or {}
    return ozet,{"ev":home_stats,"deplasman":away_stats},xg.get("ev"),xg.get("deplasman")


def extract_goal_minutes(events_rows):
    if events_rows is None:
        return None, []
    goals = []
    for ev in events_rows:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "").lower()
        if etype == "goal" and not any(x in str(ev.get("detail") or "").lower() for x in ("missed", "cancelled", "canceled", "disallowed")):
            t = ev.get("time") or {}
            team = ev.get("team") or {}
            goals.append({
                "dakika": t.get("elapsed"),
                "uzatma": t.get("extra"),
                "takim": team.get("name"),
                "tur": ev.get("detail"),
            })
    return len(events_rows), goals


def fetch_odds_internal(fixture_id):
    """Retain complete, timestamped provider market snapshots. No inference of a Turkish market."""
    rows = _safe_get_response("/odds", {"fixture": fixture_id})
    stamp = utc_now()
    if not isinstance(rows, list):
        return {"fetch_status": "ERROR", "checked_at": stamp, "fetched_at": stamp,
                "is_live": False, "bookmakers": [], "provider_updated_at": None,
                "fixture_id": fixture_id, "quote_schema": 2, "request_status": _LAST_API_STATUS}
    if not rows:
        return {"fetch_status": "SUCCESS_EMPTY", "checked_at": stamp, "fetched_at": stamp,
                "is_live": False, "bookmakers": [], "provider_updated_at": None,
                "fixture_id": fixture_id, "quote_schema": 2, "request_status": _LAST_API_STATUS}
    # Keep the source timestamp with each bookmaker. Do not combine two updates
    # of a feed or let a different fixture supply the other side of a market.
    books_by_source = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        fixture = row.get("fixture") or {}
        if not isinstance(fixture, dict) or str(fixture.get("id", fixture_id)) != str(fixture_id):
            continue
        if row.get("is_live") or row.get("live") is True:
            continue
        for book in row.get("bookmakers") or []:
            if not isinstance(book, dict) or not isinstance(book.get("bets"), list):
                continue
            source = str(book.get("id") or book.get("name") or "").strip()
            if not source:
                continue
            stamp_raw = book.get("update") or row.get("update")
            try:
                updated = datetime.fromisoformat(str(stamp_raw).replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    raise ValueError("Missing timezone")
                updated = updated.astimezone(timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError):
                updated = None
            previous = books_by_source.get(source)
            if previous and (previous["provider_updated_at"] or "") > (updated or ""):
                continue
            item = {**book, "provider_updated_at": updated}
            if _quote_blocked(row):
                item["closed"] = True
            books_by_source[source] = item
    bookmakers = list(books_by_source.values())
    timestamps = [b["provider_updated_at"] for b in bookmakers if b["provider_updated_at"]]
    def pick_bet_from_book(bets, keywords):
        for b in bets:
            if not isinstance(b, dict) or _quote_blocked(b):
                continue
            if str(b.get("name") or "").lower() in keywords:
                vals = _normalize_odd_values(b.get("values"))
                if vals:
                    return vals
        return None
    sources = []
    ms = au = kg = None
    for book in bookmakers:
        if _quote_blocked(book):
            continue
        bets = book.get("bets") or []
        q1 = pick_bet_from_book(bets, ("match winner", "1x2"))
        q2 = pick_bet_from_book(bets, ("goals over/under",))
        q3 = pick_bet_from_book(bets, ("both teams score", "both teams to score", "btts"))
        if q1 or q2 or q3:
            if book.get("name") and book["name"] not in sources:
                sources.append(book["name"])
            ms = ms or q1
            au = au or q2
            kg = kg or q3
    return {"fetch_status": "SUCCESS" if bookmakers else "SUCCESS_EMPTY", "checked_at": stamp,
            "fetched_at": stamp, "is_live": False, "provider_updated_at": max(timestamps) if timestamps else None,
            "fixture_id": fixture_id, "quote_schema": 2,
            "kaynak": ", ".join(sources) or None, "bookmakers": bookmakers,
            "mac_sonucu": ms, "alt_ust": au, "kg_var": kg}


def refresh_prematch_odds(match, previous, now):
    d = match.setdefault("detay", {})
    old = (previous or {}).get("detay") or {}
    current = d.get("oranlar") or old.get("oranlar") or {}
    d["oranlar"] = current or None
    if age_hours(current.get("checked_at") or current.get("fetched_at")) < ODDS_CHECK_INTERVAL_HOURS:
        return False
    cov = ((d.get("coverage") or old.get("coverage") or {}).get("coverage") or {})
    if cov.get("odds") is False:
        return False
    latest = fetch_odds_internal(match["id"])
    # Even an empty or failed response is an explicit snapshot state; old quotes must not
    # silently return as open, but their previous timestamp is retained for audit.
    if latest.get("fetch_status") == "ERROR":
        latest["previous_fetched_at"] = current.get("fetched_at")
    d["oranlar"] = latest
    return True

def _sanitize_h2h_rows(h2h_rows):
    if not isinstance(h2h_rows,list): return h2h_rows
    return [deepcopy(x) for x in h2h_rows if isinstance(x,dict)]


def format_fixture(item, target_date_str, prev_date_str, forced_day=None):
    if not isinstance(item, dict):
        return None
    fixture = item.get("fixture") or {}
    league = item.get("league") or {}
    teams = item.get("teams") or {}
    goals = item.get("goals") or {}
    score = item.get("score") or {}
    halftime = score.get("halftime") or {}

    utc_str = fixture.get("date")
    if not utc_str:
        return None

    try:
        dt_utc = datetime.fromisoformat(str(utc_str).replace("Z", "+00:00"))
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

    dt_tr = dt_utc.astimezone(TR_TZ)
    if not should_include_match(dt_tr, target_date_str, prev_date_str) and forced_day != "existing":
        return None

    match_date_tr = dt_tr.strftime("%Y-%m-%d")

    comp_id = league.get("id")
    comp_name = league.get("name")
    comp_code = league.get("country")

    if TARGET_LEAGUES and comp_id not in TARGET_LEAGUES and comp_code not in TARGET_LEAGUES:
        return None

    home = teams.get("home") or {}
    away = teams.get("away") or {}
    ev_sahibi = home.get("name") or ""
    deplasman = away.get("name") or ""
    if fixture.get("id") is None or home.get("id") is None or away.get("id") is None or not ev_sahibi or not deplasman:
        return None

    status_info = fixture.get("status") or {}
    status_raw = str(status_info.get("short") or "").upper()
    elapsed = status_info.get("elapsed")

    durum = STATUS_MAP.get(status_raw, status_raw or "Baslamadi")
    if status_raw in LIVE_CODES and elapsed is not None and status_raw != "HT":
        durum = f"Canli ({elapsed}')"

    fulltime = score.get("fulltime") or {}
    ev_skor = goals.get("home")
    dep_skor = goals.get("away")
    if status_raw == "FT" and (ev_skor is None or dep_skor is None) and fulltime.get("home") is not None and fulltime.get("away") is not None:
        ev_skor, dep_skor = fulltime.get("home"), fulltime.get("away")
    iy_ev_skor = halftime.get("home")
    iy_dep_skor = halftime.get("away")

    skor_yazi = f"{ev_skor} - {dep_skor}" if ev_skor is not None and dep_skor is not None else " - "
    iy_skor_yaz = f"{iy_ev_skor} - {iy_dep_skor}" if iy_ev_skor is not None and iy_dep_skor is not None else "-"

    return {
        "id": fixture.get("id"),
        "fixture_id": fixture.get("id"),
        "kickoff_ts": fixture.get("timestamp"),
        "fetched_at": utc_now(),
        "stadyum": fixture.get("venue"),
        "lig_haftasi": league.get("round"),
        "score": score,
        "kaynak": "apisports",
        "anahtar": f"{match_date_tr}|{norm_team(ev_sahibi)}|{norm_team(deplasman)}",
        "lig_id": comp_id,
        "lig_kodu": comp_code,
        "lig": comp_name,
        "sezon": league.get("season"),
        "tarih_tr": match_date_tr,
        "saat_tr": dt_tr.strftime("%H:%M"),
        "tarih_saat_utc": str(utc_str),
        "durum_kod": status_raw,
        "durum": durum,
        "dakika": elapsed,
        "ev_id": home.get("id"),
        "dep_id": away.get("id"),
        "ev_sahibi": ev_sahibi,
        "deplasman": deplasman,
        "ev_logo": home.get("logo"),
        "dep_logo": away.get("logo"),
        "hakem": fixture.get("referee"),
        "skor_yazi": skor_yazi,
        "iy_skor_yaz": iy_skor_yaz,
        "skor": {
            "ev": ev_skor,
            "deplasman": dep_skor,
            "iy_ev": iy_ev_skor,
            "iy_deplasman": iy_dep_skor,
        },
        "ev_istatistik": None,
        "dep_istatistik": None,
        "detay": {
            "xg_ev": None,
            "xg_dep": None,
            "xgot_ev": None,
            "xgot_dep": None,
            "istatistik_ozet": None,
            "istatistik_ham": None,
            "olay_sayisi": None,
            "gol_dakikalari": [],
            "form_son5": {"ev": "", "deplasman": ""},
            "kadrolar": None,
            "oyuncular": None,
            "sakatliklar": None,
            "momentum": None,
            "h2h": None,
            "oranlar": None,
        },
    }


def compute_team_stats_from_standings(standings_map):
    summary = {}
    for lid_str, rows in (standings_map or {}).items():
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            tid = r.get("team_id")
            if tid is None:
                continue
            played = r.get("played")
            gf = r.get("goals_for")
            ga = r.get("goals_against")
            summary[(str(lid_str), str(tid))] = {
                "sira": r.get("rank"),
                "oynanan": played,
                "atilan": gf,
                "yenilen": ga,
                "atilan_ort": round(gf / played, 2) if played and gf is not None else None,
                "yenilen_ort": round(ga / played, 2) if played and ga is not None else None,
                "puan": r.get("points"),
                "form_son5": _normalize_form_str(r.get("form")),
            }
    return summary


def _apply_team_form(match, side_key, stat_key, team_id, old_stat, form_cache, form_calls_ref):
    stat = dict(match.get(stat_key) or {})
    old_detay = match.get("detay") if isinstance(match.get("detay"), dict) else {}
    old_detay_form = _normalize_form_str((old_detay.get("form_son5") or {}).get(side_key))
    old_form = _normalize_form_str((old_stat or {}).get("form_son5")) or old_detay_form
    standings_form = _normalize_form_str(stat.get("form_son5"))

    team_form = ""
    source = stat.get("form_kaynak") or ""

    if ENABLE_TEAM_FORM and team_id:
        tid_str = str(team_id)
        if tid_str in form_cache and form_cache[tid_str]:
            team_form = form_cache[tid_str]
            source = "fixtures_last5_cache"
        elif not standings_form and form_calls_ref[0] < MAX_TEAM_FORM_PER_RUN:
            form_calls_ref[0] += 1
            team_form = fetch_team_last5_form(tid_str, form_cache)
            if team_form:
                source = "fixtures_last5"

    final_form = team_form or standings_form or old_form
    if not source and final_form:
        source = "standings" if standings_form else "cache"

    if final_form:
        stat["form_son5"] = final_form
        stat["form_kaynak"] = source
        match[stat_key] = stat

    detay = match.setdefault("detay", {})
    form_obj = detay.get("form_son5") if isinstance(detay.get("form_son5"), dict) else {"ev": "", "deplasman": ""}
    form_obj[side_key] = final_form or ""
    detay["form_son5"] = form_obj
    return final_form or ""


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def age_hours(value):
    try:
        t=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if t.tzinfo is None: return float("inf")
        return max(0,(datetime.now(timezone.utc)-t).total_seconds()/3600)
    except (ValueError,TypeError): return float("inf")


def merge_present(old,new):
    if new is None or new == "": return deepcopy(old)
    if isinstance(new,dict):
        out=deepcopy(old) if isinstance(old,dict) else {}
        for k,v in new.items(): out[k]=merge_present(out.get(k),v)
        return out
    if isinstance(new,list) and not new and old: return deepcopy(old)
    return deepcopy(new)


def lineup_rows(value):
    if isinstance(value,list): return [x for x in value if isinstance(x,dict)]
    if isinstance(value,dict):
        if isinstance(value.get("lineups"),list): return lineup_rows(value["lineups"])
        if isinstance(value.get("kadrolar"),list): return lineup_rows(value["kadrolar"])
        return [x for x in (value.get("home"),value.get("away")) if isinstance(x,dict)]
    return []


def team_id_of(row):
    return str((row.get("team") or {}).get("id") or row.get("team_id") or "")


def official_lineups(rows,match,old=None):
    allowed={str(match.get("ev_id")),str(match.get("dep_id"))}
    prior={} if isinstance(old,dict) and old.get("source") not in (None,"apisports_fixture_lineups") else {team_id_of(x):x for x in lineup_rows(old) if x.get("source") not in {"squad_cache","players_fallback"}}
    for row in lineup_rows(rows):
        tid=team_id_of(row)
        if tid not in allowed: continue
        entry=_normalize_lineup_entry(row)
        if entry.get("startXI") or entry.get("substitutes"):
            prior[tid]=merge_present(prior.get(tid),entry)
    return [prior[t] for t in (str(match.get("ev_id")),str(match.get("dep_id"))) if t in prior]


def team_stats_payload(raw):
    if not isinstance(raw,dict): return None
    fixtures=raw.get("fixtures") or {}; goals=raw.get("goals") or {}
    def section(side):
        gf=goals.get("for") or {};ga=goals.get("against") or {}
        def n(v):
            try:
                f=float(v);return f if math.isfinite(f) else None
            except (TypeError,ValueError):return None
        return {"oynanan":(fixtures.get("played") or {}).get(side),"galibiyet":(fixtures.get("wins") or {}).get(side),"beraberlik":(fixtures.get("draws") or {}).get(side),"maglubiyet":(fixtures.get("loses") or {}).get(side),"atilan":(gf.get("total") or {}).get(side),"yenilen":(ga.get("total") or {}).get(side),"atilan_ort":n((gf.get("average") or {}).get(side)),"yenilen_ort":n((ga.get("average") or {}).get(side)),"gol_yememe":(raw.get("clean_sheet") or {}).get(side),"gol_atamama":(raw.get("failed_to_score") or {}).get(side)}
    if not fixtures: return None
    return {**section("total"),"ic_saha":section("home"),"deplasman":section("away"),"sezon_istatistikleri":raw,"gol_dakikalari":{"atilan":(goals.get("for") or {}).get("minute"),"yenilen":(goals.get("against") or {}).get("minute")},"form_son5":_normalize_form_str(raw.get("form")),"source":"apisports_team_statistics","fetched_at":utc_now()}


def historical_rows(rows,team_id,cutoff,exclude=None):
    out=[]
    for r in rows if isinstance(rows,list) else []:
        f=r.get("fixture") or {}; teams=r.get("teams") or {}; score=r.get("score") or {}; league=r.get("league") or {}
        if (f.get("status") or {}).get("short") not in SPORTING_DONE or str(f.get("id"))==str(exclude):continue
        try: dt=datetime.fromisoformat(f["date"].replace("Z","+00:00"))
        except (KeyError,ValueError,TypeError):continue
        if dt.tzinfo is None or dt>=cutoff:continue
        h=teams.get("home") or {};a=teams.get("away") or {};side="home" if str(h.get("id"))==str(team_id) else "away" if str(a.get("id"))==str(team_id) else None
        if not side:continue
        opp="away" if side=="home" else "home";other=teams.get(opp) or {};ft=score.get("fulltime") or {};ht=score.get("halftime") or {}
        if (f.get("status") or {}).get("short")=="FT" and (ft.get("home") is None or ft.get("away") is None):ft=r.get("goals") or {}
        if ft.get(side) is None or ft.get(opp) is None:continue
        out.append({"fixture_id":f.get("id"),"kickoff":dt.isoformat(),"league_id":league.get("id"),"season":league.get("season"),"opponent_id":other.get("id"),"opponent_name":other.get("name"),"home_or_away":side,"status":(f.get("status") or {}).get("short"),"goals_for":ft[side],"goals_against":ft[opp],"ht_for":ht.get(side),"ht_against":ht.get(opp),"regular_time_score":ft,"final_score":r.get("goals")})
    return sorted(out,key=lambda r:r["kickoff"])[-20:]


def recent_summary(rows):
    def summary(rr):
        n=len(rr)
        def rate(test,items=rr):return sum(bool(test(r)) for r in items)/len(items) if items else None
        ht=[r for r in rr if r["ht_for"] is not None and r["ht_against"] is not None]
        return {"n":n,"atilan_ort":sum(r["goals_for"] for r in rr)/n if n else None,"yenilen_ort":sum(r["goals_against"] for r in rr)/n if n else None,"win":rate(lambda r:r["goals_for"]>r["goals_against"]),"draw":rate(lambda r:r["goals_for"]==r["goals_against"]),"loss":rate(lambda r:r["goals_for"]<r["goals_against"]),"btts":rate(lambda r:r["goals_for"]>0 and r["goals_against"]>0),"clean_sheet":rate(lambda r:r["goals_against"]==0),"failed_to_score":rate(lambda r:r["goals_for"]==0),"over":{str(l):rate(lambda r:r["goals_for"]+r["goals_against"]>l) for l in (.5,1.5,2.5,3.5,4.5)},"ht_n":len(ht),"ht_over":{str(l):rate(lambda r:r["ht_for"]+r["ht_against"]>l,ht) for l in (.5,1.5,2.5)},"ht_goals_for":sum(r["ht_for"] for r in ht)/len(ht) if ht else None,"ht_goals_against":sum(r["ht_against"] for r in ht)/len(ht) if ht else None,"sh_goals_for":sum(r["goals_for"]-r["ht_for"] for r in ht)/len(ht) if ht else None,"sh_goals_against":sum(r["goals_against"]-r["ht_against"] for r in ht)/len(ht) if ht else None}
    return {str(n):{**summary(rows[-n:]),"home":summary([r for r in rows[-n:] if r["home_or_away"]=="home"]),"away":summary([r for r in rows[-n:] if r["home_or_away"]=="away"])} for n in (5,10,15,20)}


def enrich_matches_from_apisports(matches, existing_by_id, standings_map):
    global _CACHE_HITS
    if not APISPORTS_KEY or not matches:return
    now=datetime.now(timezone.utc);standing=compute_team_stats_from_standings(standings_map)
    # Existing published JSON provides a persistent, timestamped cache across Actions runs.
    team_cache={}; recent_cache={}; squad_cache={};coverage_cache={};calls=Counter()
    for old in existing_by_id.values():
        for side,tidkey in (("ev_istatistik","ev_id"),("dep_istatistik","dep_id")):
            st=old.get(side) or {}; tid=old.get(tidkey); key=(str(old.get("lig_id")),str(old.get("sezon")),str(tid))
            if st.get("source")=="apisports_team_statistics" and age_hours(st.get("fetched_at"))<FORM_CACHE_TTL_HOURS:
                if key not in team_cache or age_hours(st.get("fetched_at"))<age_hours(team_cache[key].get("fetched_at")):team_cache[key]=st
            if st.get("recent_raw") and age_hours(st.get("recent_fetched_at"))<FORM_CACHE_TTL_HOURS:
                if str(tid) not in recent_cache or age_hours(st.get("recent_fetched_at"))<age_hours(recent_cache[str(tid)][1]):recent_cache[str(tid)]=(st["recent_raw"],st["recent_fetched_at"])
        for tid,entry in ((old.get("detay") or {}).get("team_squads") or {}).items():
            if age_hours(entry.get("fetched_at"))<SQUAD_CACHE_TTL_HOURS:squad_cache[tid]=entry
        cov=(old.get("detay") or {}).get("coverage")
        if isinstance(cov,dict) and age_hours(cov.get("fetched_at"))<168:coverage_cache[(str(old.get("lig_id")),str(old.get("sezon")))]=cov
    def request_detail(m,key,path,params,ttl,eligible=True,final=False):
        d=m["detay"];meta=d.setdefault("data_meta",{});old=meta.get(key) or {};current=d.get(key)
        if not eligible:return None,False
        if final and old.get("is_final") and age_hours(old.get("fetched_at"))<72:return current,False
        if final and old.get("status")=="SUCCESS_EMPTY" and old.get("match_status_at_fetch")==m.get("durum_kod") and age_hours(old.get("attempted_at"))<12 and age_hours(m.get("tarih_saat_utc"))>3:return current,False
        if not final and age_hours(old.get("attempted_at") or old.get("fetched_at"))<ttl:return current,False
        if final and old.get("match_status_at_fetch")==m.get("durum_kod") and age_hours(old.get("attempted_at"))<0.25:return current,False
        value=_safe_get_response(path,params);status=_LAST_API_STATUS
        meta[key]={**old,"status":status,"attempted_at":utc_now()}
        if value is not None:
            meta[key].update({"fetched_at":utc_now(),"match_status_at_fetch":m.get("durum_kod"),"is_final":bool(final and value and (now-datetime.fromisoformat(m["tarih_saat_utc"].replace("Z","+00:00"))).total_seconds()>9000),"source":"apisports"})
            return value,True
        return current,False
    # prioritize live fixtures, then imminent NS, then completed fixtures
    def priority(m):
        code=m.get("durum_kod");return (0 if code in LIVE_CODES else 1 if code=="NS" else 2,m.get("tarih_saat_utc") or "")
    # Prepare the upcoming-team inputs before costly optional details and old match backfills.
    # A budgeted first pass prevents one fixture's squad/odds/H2H from starving other forecasts.
    initial_budget=max(0,RUN_MAX_REQUESTS-_REQUEST_COUNT)
    if _DAILY_REMAINING is not None:initial_budget=min(initial_budget,max(0,_DAILY_REMAINING-DAILY_RESERVE))
    # Check upcoming prices before team/squad/H2H requests can consume the available quota.
    # Budget is bounded, including daily reserve; no invented/placeholder prices.
    priority_odds_budget = min(MAX_PRIORITY_ODDS_PER_RUN, max(0, int(initial_budget * .25)))
    for upcoming in sorted(matches, key=lambda x: x.get("tarih_saat_utc") or ""):
        if priority_odds_budget <= 0:
            break
        if upcoming.get("durum_kod") != "NS" or not upcoming.get("id"):
            continue
        try:
            mins = (datetime.fromisoformat(upcoming["tarih_saat_utc"].replace("Z", "+00:00")) - now).total_seconds()/60
        except (KeyError, ValueError, TypeError):
            continue
        if 0 < mins <= PRIORITY_ODDS_WINDOW_MIN:
            if refresh_prematch_odds(upcoming, existing_by_id.get(str(upcoming["id"])), now):
                priority_odds_budget -= 1
    core_budget=int(initial_budget*0.60)
    for upcoming in sorted(matches,key=lambda x:x.get("tarih_saat_utc") or ""):
        if core_budget<=0:break
        if upcoming.get("durum_kod")!="NS":continue
        try:
            if datetime.fromisoformat(upcoming["tarih_saat_utc"].replace("Z","+00:00"))<=now:continue
        except (KeyError,TypeError,ValueError):continue
        lid=upcoming.get("lig_id");season=upcoming.get("sezon")
        for tid in (upcoming.get("ev_id"),upcoming.get("dep_id")):
            if not tid or core_budget<=0:continue
            key=(str(lid),str(season),str(tid))
            if lid and season and key not in team_cache and calls["team"]<MAX_TEAM_STATS_PER_RUN:
                calls["team"]+=1;core_budget-=1
                raw=_safe_get_response("/teams/statistics",{"team":tid,"league":lid,"season":season});team_cache[key]=team_stats_payload(raw)
            if ENABLE_TEAM_FORM and core_budget>0 and str(tid) not in recent_cache and calls["recent"]<MAX_TEAM_FORM_PER_RUN:
                calls["recent"]+=1;core_budget-=1
                rows=_safe_get_response("/fixtures",{"team":tid,"last":20,"status":"FT-AET-PEN"});recent_cache[str(tid)]=(rows,utc_now()) if isinstance(rows,list) else (None,None)
    for m in sorted(matches,key=priority):
        fid=m.get("id");old=existing_by_id.get(str(fid)) or {};code=m.get("durum_kod")
        if not fid:continue
        incoming_detail=m.get("detay") or {}
        latest_odds=incoming_detail.get("oranlar")
        d=merge_present(old.get("detay") or {},incoming_detail)
        if isinstance(latest_odds,dict) and latest_odds.get("fetch_status"):
            d["oranlar"]=latest_odds
        m["detay"]=d
        try:kickoff=datetime.fromisoformat(m["tarih_saat_utc"].replace("Z","+00:00"));mins=(kickoff-now).total_seconds()/60
        except (KeyError,ValueError,TypeError):continue
        finished=code in SPORTING_DONE; live=code in LIVE_CODES;prematch=code=="NS" and mins>0
        leaguekey=(str(m.get("lig_id")),str(m.get("sezon")))
        if leaguekey not in coverage_cache and (prematch or live) and m.get("sezon") and m.get("lig_id"):
            rows=_safe_get_response("/leagues",{"id":m["lig_id"],"season":m["sezon"]})
            cov=next((x.get("coverage") for row in rows or [] for x in row.get("seasons") or [] if str(x.get("year"))==str(m.get("sezon"))),None) if isinstance(rows,list) else None
            coverage_cache[leaguekey]={"coverage":cov,"fetched_at":utc_now()} if cov is not None else {"coverage":None}
        if leaguekey in coverage_cache:d["coverage"]=coverage_cache[leaguekey]
        cov=(d.get("coverage") or {}).get("coverage") or {};fc=cov.get("fixtures") or {}
        for side,tidkey in (("ev_istatistik","ev_id"),("dep_istatistik","dep_id")):
            tid=m.get(tidkey);key=(*leaguekey,str(tid));st=merge_present(old.get(side),standing.get((leaguekey[0]+":"+leaguekey[1],str(tid)))) or {}
            # finished matches retain prior data; never recalculate their pre-match model
            if prematch and tid and m.get("sezon") and m.get("lig_id") and key not in team_cache and calls["team"]<MAX_TEAM_STATS_PER_RUN:
                calls["team"]+=1;raw=_safe_get_response("/teams/statistics",{"team":tid,"league":m["lig_id"],"season":m["sezon"]});team_cache[key]=team_stats_payload(raw)
            if prematch and team_cache.get(key):st=merge_present(st,team_cache[key]);_CACHE_HITS+=1
            if prematch and ENABLE_TEAM_FORM and tid and str(tid) not in recent_cache and calls["recent"]<MAX_TEAM_FORM_PER_RUN:
                calls["recent"]+=1;rows=_safe_get_response("/fixtures",{"team":tid,"last":20,"status":"FT-AET-PEN"});recent_cache[str(tid)]=(rows,utc_now()) if isinstance(rows,list) else (None,None)
            if prematch and str(tid) in recent_cache and recent_cache[str(tid)][0] is not None:
                raw,ts=recent_cache[str(tid)];hist=historical_rows(raw,tid,min(now,kickoff),fid);st.update({"recent_raw":raw,"recent_fetched_at":ts,"son_maclar":hist,"son_mac_analizi":recent_summary(hist),"form_son5":"".join("G" if x["goals_for"]>x["goals_against"] else "M" if x["goals_for"]<x["goals_against"] else "B" for x in hist[-5:])});_CACHE_HITS+=1
            m[side]=st or None
        d["form_son5"]={"ev":(m.get("ev_istatistik") or {}).get("form_son5") or "","deplasman":(m.get("dep_istatistik") or {}).get("form_son5") or ""}
        if live or finished:
            rows,ok=request_detail(m,"statistics_raw","/fixtures/statistics",{"fixture":fid},0.05,fc.get("statistics_fixtures") is not False,finished)
            if ok and rows:
                if len({team_id_of(x) for x in rows if x.get("statistics")})<2:d["data_meta"]["statistics_raw"]["is_final"]=False
                d["statistics_raw"]=rows;oz,ham,xh,xa=build_stats_payload(rows,m.get("ev_id"),m.get("dep_id"));d["istatistik_ozet"]=merge_present(d.get("istatistik_ozet"),oz);d["istatistik_ham"]=merge_present(d.get("istatistik_ham"),ham);d["xg_ev"]=merge_present(d.get("xg_ev"),xh);d["xg_dep"]=merge_present(d.get("xg_dep"),xa)
                for key in ("xgot","expected_goals_on_target"):
                    if oz and key in oz:d["xgot_ev"]=merge_present(d.get("xgot_ev"),oz[key].get("ev"));d["xgot_dep"]=merge_present(d.get("xgot_dep"),oz[key].get("deplasman"))
            rows,ok=request_detail(m,"events","/fixtures/events",{"fixture":fid},0.05,fc.get("events") is not False,finished)
            if ok:d["events"]=rows;d["olay_sayisi"],d["gol_dakikalari"]=extract_goal_minutes(rows)
            if ENABLE_PLAYERS and (live or calls["player_backfill"]<MAX_PLAYER_BACKFILL_PER_RUN):
                if finished:calls["player_backfill"]+=1
                rows,ok=request_detail(m,"oyuncular","/fixtures/players",{"fixture":fid},0.1,fc.get("statistics_players") is not False,finished)
                if ok and _has_valid_players(rows):
                    d["oyuncular"]=merge_team_players(d.get("oyuncular"),rows)
                    if len({team_id_of(x) for x in rows if x.get("players")})<2:d["data_meta"]["oyuncular"]["is_final"]=False
        if live or finished or (prematch and mins<=LINEUP_WINDOW_MIN):
            rows,ok=request_detail(m,"kadrolar","/fixtures/lineups",{"fixture":fid},0.15,fc.get("lineups") is not False,finished)
            if ok:
                lineup=official_lineups(rows,m,d.get("kadrolar"));
                if lineup:d["kadrolar"]=lineup
                if len(lineup)<2 or any(len(x.get("startXI") or [])!=11 for x in lineup):d["data_meta"]["kadrolar"]["is_final"]=False
        # general team squad is NOT a confirmed starting XI
        if prematch:
            squads=d.setdefault("team_squads",{})
            for tid in (m.get("ev_id"),m.get("dep_id")):
                tid=str(tid or "")
                if not tid:continue
                if tid not in squad_cache:
                    rows=_safe_get_response("/players/squads",{"team":tid});squad_cache[tid]={"players":rows,"source":"apisports_squad","fetched_at":utc_now()} if isinstance(rows,list) and rows else None
                if squad_cache[tid]:squads[tid]=squad_cache[tid]
            rows,ok=request_detail(m,"sakatliklar","/injuries",{"fixture":fid},1,cov.get("injuries") is not False)
            if ok:d["sakatliklar"]=rows
            if cov.get("odds") is not False:
                refresh_prematch_odds(m,old,now)
            if m.get("ev_id") and m.get("dep_id"):
                rows,ok=request_detail(m,"h2h","/fixtures/headtohead",{"h2h":f"{m['ev_id']}-{m['dep_id']}","last":10},24)
                if ok:d["h2h"]=[r for r in rows if str((r.get("fixture") or {}).get("id"))!=str(fid) and ((r.get("fixture") or {}).get("status") or {}).get("short") in SPORTING_DONE]
        m["detay"]=d


def merge_team_players(old,new):
    by={team_id_of(x):x for x in old or [] if isinstance(x,dict)} if isinstance(old,list) else {}
    for row in new:
        tid=team_id_of(row)
        if not tid:continue
        if row.get("players"):by[tid]=row
    return list(by.values())


def should_sync_standings(filepath=STANDINGS_FILE):
    if os.environ.get("FORCE_STANDINGS", "").lower() in {"1", "true", "yes"}:
        return True
    if not os.path.exists(filepath):
        return True
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        updated_at = (data.get("updatedAt") or data.get("updated_at")) if isinstance(data, dict) else None
        if updated_at:
            dt = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
            return age_hours >= STANDINGS_MAX_AGE_HOURS
    except Exception:
        return True
    age_hours = (datetime.now(timezone.utc).timestamp() - os.path.getmtime(filepath)) / 3600.0
    return age_hours >= STANDINGS_MAX_AGE_HOURS


def load_standings_map(filepath=STANDINGS_FILE):
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if isinstance(data.get("leagues"), dict):
                return data["leagues"]
            if isinstance(data.get("ligler"), dict):
                return data["ligler"]
    except Exception:
        pass
    return {}


def sync_standings(now_tr, extra_league_ids=None, active_pairs=None):
    leagues_env = os.environ.get("STANDINGS_LEAGUES", "").strip()
    if leagues_env:
        league_ids = [int(x.strip()) for x in leagues_env.split(",") if x.strip().isdigit()]
    else:
        league_ids = list(DEFAULT_STANDINGS_LEAGUES)

    season=get_season_year(now_tr)
    leagues_out=load_standings_map(STANDINGS_FILE)
    pairs=[]
    for lid in league_ids:
        matches=[(l,y) for l,y in (active_pairs or []) if l==lid]
        pairs.extend(matches or [(lid,season)])
    if SYNC_ACTIVE_LEAGUES:
        pairs.extend([x for x in (active_pairs or []) if x not in pairs][:MAX_ACTIVE_STANDINGS_PER_RUN])
    meta={}
    try:
        with open(STANDINGS_FILE,encoding="utf-8") as f:meta=json.load(f).get("league_meta") or {}
    except (OSError,ValueError,AttributeError):pass
    changed=False
    for lid,actual_season in dict.fromkeys(pairs):
        key=f"{lid}:{actual_season}"
        if not os.getenv("FORCE_STANDINGS", "").lower() in {"1","true","yes"} and leagues_out.get(key) and age_hours((meta.get(key) or {}).get("fetched_at"))<STANDINGS_MAX_AGE_HOURS:continue
        resp=_safe_get_response("/standings",{"league":lid,"season":actual_season})
        meta[key]={**(meta.get(key) or {}),"status":_LAST_API_STATUS,"attempted_at":utc_now()}
        if resp is None:
            continue
        rows_out = []
        if resp:
            groups = ((resp[0].get("league") or {}).get("standings")) or []
            table = [row for grp in groups if isinstance(grp,list) for row in grp if isinstance(row,dict)]
            for r in table:
                team = r.get("team") or {}
                all_s = r.get("all") or {}
                goals = all_s.get("goals") or {}
                rows_out.append({
                    "rank": r.get("rank"),
                    "group": r.get("group"),
                    "team_id": team.get("id"),
                    "team_name": team.get("name"),
                    "norm_team": norm_team(team.get("name")),
                    "logo": team.get("logo"),
                    "played": all_s.get("played"),
                    "win": all_s.get("win"),
                    "draw": all_s.get("draw"),
                    "lose": all_s.get("lose"),
                    "goals_for": goals.get("for"),
                    "goals_against": goals.get("against"),
                    "goal_diff": r.get("goalsDiff"),
                    "points": r.get("points"),
                    "form": _normalize_form_str(r.get("form")) or r.get("form"),
                })
        if rows_out:
            for row in rows_out: row["season"]=actual_season
            leagues_out[key]=rows_out;leagues_out[str(lid)]=rows_out;meta[key]["fetched_at"]=utc_now();changed=True

    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "updatedAt": now_iso,
        "generatedAt": now_iso,
        "generated_at": now_iso,
        "updated_at": now_iso,
        "season": season,
        "leagues": leagues_out,
        "league_meta":meta,
    }
    if changed: _atomic_json_write(STANDINGS_FILE, payload)
    print(f"{STANDINGS_FILE} guncellendi ({len(leagues_out)} lig).")
    return leagues_out


def fetch_matches(target_date_str, prev_date_str, now_tr, existing_by_id, standings_map, enrich=True):
    if not APISPORTS_KEY:
        print("UYARI: APISPORTS_KEY ortam degiskeni bulunamadi.")
        return None

    matches = []
    seen_ids = set()
    successful_days = set()

    required_days = (prev_date_str,target_date_str)
    next_day = (datetime.fromisoformat(target_date_str)+timedelta(days=1)).date().isoformat()
    requested_days = (*required_days,next_day) if LOOKAHEAD_DAYS else required_days
    for d_str in requested_days:
        day_fixtures = _safe_get_response("/fixtures", {"date": d_str, "timezone": "Europe/Istanbul"})
        raw_count = 0 if day_fixtures is None else len(day_fixtures)
        print(f"[DEBUG] {d_str} -> {raw_count} raw fixture")
        if not isinstance(day_fixtures,list):
            print(f"[ERROR] Gunluk mac listesi alinamadi: {d_str} ({_LAST_API_STATUS})")
            continue
        successful_days.add(d_str)
        for item in day_fixtures:
            if not isinstance(item, dict):
                continue
            fid = (item.get("fixture") or {}).get("id")
            key = str(fid) if fid is not None else json.dumps(item, sort_keys=True, default=str)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            formatted = format_fixture(item, target_date_str, prev_date_str, forced_day=d_str)
            if formatted:
                matches.append(formatted)

    # Iki gunluk kaynak penceresi eksiksiz cekilmeden snapshot yayinlama.
    # Kismi bulten eski kayitlarin guvenilirligini bozmamali.
    if not set(required_days).issubset(successful_days):
        print("[ERROR] Eksik mac bulteni; onceki snapshot korunacak.")
        return None

    if LOOKAHEAD_DAYS and next_day not in successful_days:
        print("[WARN] Yarin bulteni alinamadi; varsa onceki kayitlar korunacak.")
    backfills = 0
    for old in sorted(existing_by_id.values(),key=lambda m: str(m.get("tarih_tr") or ""), reverse=True):
        if backfills >= MAX_RESULT_BACKFILL_PER_RUN:
            break
        fid=old.get("id");code=old.get("durum_kod")
        # Avoid per-fixture retries for an unavailable optional future bulletin.
        if str(old.get("tarih_tr") or "")>target_date_str:continue
        if not fid or str(old.get("tarih_tr") or "") < (now_tr-timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d"):
            continue
        # For returned fixtures, retry only when terminal scores needed for settlement are incomplete.
        found = next((m for m in matches if str(m.get("id")) == str(fid)), None)
        target = found or old
        sc = target.get("skor") or {}
        missing_terminal = target.get("durum_kod") in SPORTING_DONE and (
            sc.get("ev") is None or sc.get("deplasman") is None or sc.get("iy_ev") is None or sc.get("iy_deplasman") is None
            or (target.get("durum_kod") in {"AET","PEN"} and any(((target.get("score") or {}).get("fulltime") or {}).get(k) is None for k in ("home","away"))))
        if (found and not missing_terminal) or (not found and code in FINISHED_CODES and not missing_terminal):
            continue
        backfills += 1
        rows=_safe_get_response("/fixtures",{"id":fid})
        if isinstance(rows,list) and rows:
            formatted=format_fixture(rows[0],target_date_str,prev_date_str,forced_day="existing")
            if formatted:
                if found:
                    matches[matches.index(found)] = formatted
                else:
                    matches.append(formatted)
                seen_ids.add(str(fid))
    if enrich: enrich_matches_from_apisports(matches, existing_by_id, standings_map)
    matches.sort(key=lambda x: (x["tarih_tr"], x["saat_tr"], str(x["lig_kodu"] or ""), x["ev_sahibi"] or ""))
    return matches


def preserve_finished_data(new_matches, existing_matches):
    cutoff_date = (datetime.now(TR_TZ) - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")

    by_id = {}
    for old_m in (existing_matches or []):
        if isinstance(old_m, dict) and old_m.get("id") is not None:
            old_date = str(old_m.get("tarih_tr") or "")
            if old_date and old_date < cutoff_date and old_m.get("durum_kod") in FINISHED_CODES:
                continue
            by_id[str(old_m["id"])] = old_m

    merged = []
    seen_ids = set()

    for m in new_matches:
        mid = str(m.get("id"))
        seen_ids.add(mid)
        old_m = by_id.get(mid)
        if not old_m:
            merged.append(m)
            continue

        new_code = str(m.get("durum_kod") or "").upper()
        old_code = str(old_m.get("durum_kod") or "").upper()
        new_skor = m.get("skor") or {}
        old_skor = old_m.get("skor") or {}

        new_has_ft = new_skor.get("ev") is not None and new_skor.get("deplasman") is not None
        old_has_ft = old_skor.get("ev") is not None and old_skor.get("deplasman") is not None

        if old_code in FINISHED_CODES and (old_has_ft or old_code in {"CANC","ABD","AWD","WO"}) and new_code not in FINISHED_CODES:
            m["durum_kod"] = old_m.get("durum_kod")
            m["durum"] = old_m.get("durum")
            m["dakika"] = old_m.get("dakika")
            m["skor"] = old_skor
            m["score"] = old_m.get("score")
            m["skor_yazi"] = old_m.get("skor_yazi")
            m["iy_skor_yaz"] = old_m.get("iy_skor_yaz")

        # An updated terminal snapshot may omit halftime / regulation score. Keep only
        # explicitly supplied score pairs; never infer period scores from the final total.
        ms = m.get("skor") or {}
        prev_score = old_m.get("score") or {}
        current_score = m.get("score") or {}
        def valid_pair(obj, a="home", b="away"):
            return isinstance(obj, dict) and obj.get(a) is not None and obj.get(b) is not None
        for period in ("halftime", "fulltime", "extratime", "penalty"):
            if not valid_pair(current_score.get(period)) and valid_pair(prev_score.get(period)):
                # Don't import pre-match empty score, nor a live fulltime field into a finished score.
                if period == "halftime" or old_code in SPORTING_DONE:
                    current_score[period] = prev_score[period]
        ht = current_score.get("halftime") or {}
        if not valid_pair(ms, "iy_ev", "iy_deplasman"):
            if valid_pair(ht):
                ms["iy_ev"],ms["iy_deplasman"]=ht["home"],ht["away"]
            elif valid_pair(old_skor,"iy_ev","iy_deplasman"):
                ms["iy_ev"],ms["iy_deplasman"]=old_skor["iy_ev"],old_skor["iy_deplasman"]
        if not valid_pair(ms,"ev","deplasman") and old_code in SPORTING_DONE and old_has_ft:
            ms["ev"],ms["deplasman"]=old_skor["ev"],old_skor["deplasman"]
        m["skor"],m["score"]=ms,current_score
        if valid_pair(ms,"iy_ev","iy_deplasman"):
            m["iy_skor_yaz"]=f"{ms['iy_ev']} - {ms['iy_deplasman']}"
        if valid_pair(ms,"ev","deplasman"):
            m["skor_yazi"]=f"{ms['ev']} - {ms['deplasman']}"
        if not m.get("hakem") and old_m.get("hakem"):
            m["hakem"] = old_m["hakem"]

        for stat_key in ("ev_istatistik", "dep_istatistik"):
            new_stat = m.get(stat_key)
            old_stat = old_m.get(stat_key)
            if not new_stat and old_stat:
                m[stat_key] = old_stat
            elif isinstance(new_stat, dict) and isinstance(old_stat, dict):
                if not new_stat.get("form_son5") and old_stat.get("form_son5"):
                    new_stat["form_son5"] = old_stat["form_son5"]
                if new_stat.get("form_son5"):
                    new_stat["form_son5"] = _normalize_form_str(new_stat["form_son5"])
                m[stat_key] = new_stat

        old_detay = old_m.get("detay") if isinstance(old_m.get("detay"), dict) else {}
        new_detay = m.get("detay") if isinstance(m.get("detay"), dict) else {}
        for k, v in old_detay.items():
            if k == "kadrolar":
                new_lineups = normalize_lineups_payload(new_detay.get("kadrolar"))
                old_lineups_norm = normalize_lineups_payload(v)
                if not _has_valid_lineups(new_lineups) and _has_valid_lineups(old_lineups_norm):
                    new_detay[k] = old_lineups_norm
                elif (
                    isinstance(new_lineups, dict)
                    and new_lineups.get("status") == "unavailable"
                    and isinstance(old_lineups_norm, dict)
                    and old_lineups_norm.get("status") != "unavailable"
                ):
                    new_detay[k] = old_lineups_norm
                else:
                    new_detay[k] = new_lineups
            elif k == "oyuncular":
                if not _has_valid_players(new_detay.get("oyuncular")) and _has_valid_players(v):
                    new_detay[k] = v
            elif k == "oranlar":
                if not _has_valid_odds(new_detay.get("oranlar")) and _has_valid_odds(v):
                    new_detay[k] = v
            elif k == "form_son5":
                nf = new_detay.get("form_son5") if isinstance(new_detay.get("form_son5"), dict) else {}
                of = v if isinstance(v, dict) else {}
                ev_f = (
                    _normalize_form_str(nf.get("ev"))
                    or _normalize_form_str(of.get("ev"))
                    or _normalize_form_str((m.get("ev_istatistik") or {}).get("form_son5"))
                )
                dep_f = (
                    _normalize_form_str(nf.get("deplasman"))
                    or _normalize_form_str(of.get("deplasman"))
                    or _normalize_form_str((m.get("dep_istatistik") or {}).get("form_son5"))
                )
                new_detay["form_son5"] = {
                    "ev": ev_f,
                    "deplasman": dep_f,
                }
            elif k == "h2h":
                new_detay[k] = _sanitize_h2h_rows(new_detay.get(k) if new_detay.get(k) is not None else v)
            elif k not in {"events","gol_dakikalari","sakatliklar"} and new_detay.get(k) is None and v is not None:
                new_detay[k] = v

        form_obj = new_detay.get("form_son5") if isinstance(new_detay.get("form_son5"), dict) else {}
        ev_f = _normalize_form_str(form_obj.get("ev")) or _normalize_form_str((m.get("ev_istatistik") or {}).get("form_son5"))
        dep_f = _normalize_form_str(form_obj.get("deplasman")) or _normalize_form_str((m.get("dep_istatistik") or {}).get("form_son5"))
        new_detay["form_son5"] = {"ev": ev_f, "deplasman": dep_f}
        m["detay"] = new_detay

        merged.append(m)

    # Saklama penceresi (RETENTION_DAYS) içindeki eski gün maçlarını düşürmeden koru
    for mid, old_m in by_id.items():
        if mid not in seen_ids:
            old_detay = old_m.get("detay") if isinstance(old_m.get("detay"), dict) else {}
            if "kadrolar" in old_detay:
                old_detay["kadrolar"] = normalize_lineups_payload(old_detay["kadrolar"])
            if "h2h" in old_detay:
                old_detay["h2h"] = _sanitize_h2h_rows(old_detay["h2h"])
            merged.append(old_m)

    merged.sort(key=lambda x: (x.get("tarih_tr") or "", x.get("saat_tr") or "", str(x.get("lig_kodu") or ""), x.get("ev_sahibi") or ""))
    return merged


def load_existing_matches(filepath):
    if not os.path.exists(filepath):
        return []
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = json.load(f)
            if isinstance(content, list):
                return content
            if isinstance(content, dict) and isinstance(content.get("matches"), list):
                return content["matches"]
    except Exception as e:
        print(f"Mevcut {filepath} okunamadi: {e}")
    return []


# Small, immutable pre-match input record. This is NOT a second prediction engine.
# Freeze at the existing T-5h lock window, if usable inputs have arrived.
# Keep the last genuine pre-kickoff draft as a separately labelled reference.
PREMATCH_MODEL_SCHEMA = 1
PREMATCH_LOCK_HOURS = 5

def _prematch_team_input(stat):
    if not isinstance(stat, dict):
        return {}
    keys = ("oynanan", "atilan", "yenilen", "atilan_ort", "yenilen_ort", "form_son5")
    out = {k: stat[k] for k in keys if k in stat}
    for side in ("ic_saha", "deplasman"):
        if isinstance(stat.get(side), dict):
            out[side] = {k: stat[side][k] for k in keys if k in stat[side]}
    if isinstance(stat.get("son_mac_analizi"), dict):
        fields = ("n", "atilan_ort", "yenilen_ort", "ht_goals_for", "sh_goals_for")
        out["son_mac_analizi"] = {str(k): {f:v[f] for f in fields if f in v}
            for k,v in stat["son_mac_analizi"].items() if str(k) in {"5","10","20"} and isinstance(v,dict)}
    if isinstance(stat.get("son_maclar"), list):
        fields = ("goals_for", "goals_against", "ht_for", "ht_against")
        out["son_maclar"] = [{k:r[k] for k in fields if k in r}
            for r in stat["son_maclar"][-20:] if isinstance(r,dict)]
    return out

def _prematch_compact_odds(odds):
    # Only the families understood by the existing 29-market model; no duplicate
    # exact score, handicap, player, corners, or other unused provider payload.
    if not isinstance(odds, dict):
        return None
    fields=("fixture_id","quote_schema","kaynak","fetch_status","checked_at","fetched_at",
            "provider_updated_at","is_live","previous_fetched_at","suspended","blocked","closed",
            "stopped","is_suspended","is_closed","isSuspended","isClosed","isBlocked",
            "active","available","enabled","open","status")
    out={k:odds[k] for k in fields if k in odds}
    # Mirror the current HTML's supported labels exactly. Keep timestamps and
    # availability flags, not unrelated raw provider markets.
    allowed={'match winner': 'MS', '1x2': 'MS', 'full time result': 'MS', 'double chance': 'DC', 'both teams score': 'BTTS', 'both teams to score': 'BTTS', 'btts': 'BTTS', 'goals over/under': 'OU', 'total goals over/under': 'OU', 'total home': 'HOME', 'home team total goals': 'HOME', 'home goals over/under': 'HOME', 'home team goals over/under': 'HOME', 'total away': 'AWAY', 'away team total goals': 'AWAY', 'away goals over/under': 'AWAY', 'away team goals over/under': 'AWAY', 'first half winner': 'İY_MS', 'first half result': 'İY_MS', '1st half winner': 'İY_MS', 'second half winner': '2Y_MS', 'second half result': '2Y_MS', '2nd half winner': '2Y_MS', 'goals over/under first half': 'İY_OU', 'first half goals over/under': 'İY_OU', 'goals over/under 1st half': 'İY_OU', 'goals over/under second half': '2Y_OU', 'second half goals over/under': '2Y_OU', 'goals over/under 2nd half': '2Y_OU', 'both teams score first half': 'İY_BTTS', 'both teams to score first half': 'İY_BTTS', 'first half both teams to score': 'İY_BTTS', 'both teams score second half': '2Y_BTTS', 'both teams to score second half': '2Y_BTTS', 'second half both teams to score': '2Y_BTTS', 'home team total goals first half': 'İY_H05', 'home goals over/under first half': 'İY_H05', 'first half home team goals over/under': 'İY_H05', 'away team total goals first half': 'İY_A05', 'away goals over/under first half': 'İY_A05', 'first half away team goals over/under': 'İY_A05', 'home team total goals second half': '2Y_H05', 'home goals over/under second half': '2Y_H05', 'second half home team goals over/under': '2Y_H05', 'away team total goals second half': '2Y_A05', 'away goals over/under second half': '2Y_A05', 'second half away team goals over/under': '2Y_A05', 'ht/ft double': 'HTFT', 'half time/full time': 'HTFT', 'halftime/fulltime': 'HTFT', 'half time/full time result': 'HTFT', 'ht/ft': 'HTFT'}
    meta=("id","name","provider_updated_at","update","is_live","suspended","blocked","closed","stopped","is_suspended","is_closed","isSuspended","isClosed","isBlocked","active","available","enabled","open","is_open","status")
    books=[]
    for b in odds.get("bookmakers") or []:
        if not isinstance(b,dict):continue
        bets=[]
        for bet in b.get("bets") or []:
            if not isinstance(bet,dict):continue
            name=re.sub(r"\s*/\s*","/",re.sub(r"\s+"," ",str(bet.get("name") or "").strip().lower().replace("-"," ").replace("_"," ")))
            family=allowed.get(name)
            if not family:continue
            values=[]
            for q in bet.get("values") or []:
                if not isinstance(q,dict):continue
                v=str(q.get("value") or "").strip().lower().replace(",",".")
                if family in ("OU","HOME","AWAY") or family.endswith(("_OU","_H05","_A05")):
                    line=re.fullmatch(r"(over|under)\s+([0-4]\.5)",v)
                    if not line:continue
                    if family.endswith(("_H05","_A05")) and line[2]!="0.5":continue
                    if family.endswith("_OU") and line[2] not in ("0.5","1.5","2.5"):continue
                    if family in ("HOME","AWAY") and line[2] not in ("0.5","1.5","2.5"):continue
                values.append({k:q[k] for k in ("value","odd")+meta if k in q})
            if values:bets.append({**{k:bet[k] for k in meta if k in bet},"values":values})
        if bets:books.append({**{k:b[k] for k in meta if k in b},"bets":bets})
    if books:out["bookmakers"]=books
    for key in ("mac_sonucu","alt_ust","kg_var"):
        if key in odds and not books:out[key]=odds[key]
    return out or None

def _prematch_standings(match, standings_map):
    lid,season=str(match.get("lig_id")),str(match.get("sezon"))
    rows=standings_map.get(lid+":"+season) or standings_map.get(lid) or []
    ids={str(match.get("ev_id")),str(match.get("dep_id"))}
    return [{k:r[k] for k in ("team_id","team_name","norm_team","played","goals_for","goals_against","form","season") if k in r}
            for r in rows if isinstance(r,dict) and str(r.get("team_id")) in ids and str(r.get("season"))==season]

def _valid_prematch_snapshot(snap, match, kick, now):
    if not isinstance(snap,dict) or snap.get("schema")!=PREMATCH_MODEL_SCHEMA:
        return False
    try:
        captured=datetime.fromisoformat(str(snap["captured_at"]).replace("Z","+00:00"))
        return (str(snap["fixture_id"])==str(match["id"]) and int(snap["kickoff_ts"])==int(kick.timestamp())
                and captured<kick and captured<=now and isinstance(snap.get("inputs"),dict))
    except (KeyError,ValueError,TypeError,OverflowError):
        return False

def capture_prematch_models(matches, existing_by_id, standings_map, now=None):
    now=now or datetime.now(timezone.utc)
    cutoff=(now.astimezone(TR_TZ)-timedelta(days=RETENTION_DAYS)).date().isoformat()
    for m in matches:
        previous=(existing_by_id.get(str(m.get("id"))) or {}).get("prematch_model")
        # Never copy an earlier fixture's model into a different scheduled kickoff.
        m.pop("prematch_model",None)
        try:kick=datetime.fromisoformat(str(m["tarih_saat_utc"]).replace("Z","+00:00"))
        except (KeyError,ValueError,TypeError):continue
        if str(m.get("tarih_tr") or "")<cutoff:
            continue
        if _valid_prematch_snapshot(previous,m,kick,now):
            m["prematch_model"]=previous
            if previous.get("frozen") is True:continue
        else:previous=None
        if kick.astimezone(TR_TZ).date()>(now.astimezone(TR_TZ)+timedelta(days=1)).date():continue
        sc=m.get("skor") or {}
        if (m.get("durum_kod")!="NS" or now>=kick or sc.get("ev") not in (None,0)
            or sc.get("deplasman") not in (None,0) or (m.get("dakika") or 0) not in (0,"0")):
            continue
        ev=_prematch_team_input(m.get("ev_istatistik"));dep=_prematch_team_input(m.get("dep_istatistik"))
        d=m.get("detay") or {}
        standings=_prematch_standings(m,standings_map)
        # Do not freeze a completely empty fixture, or replace a useful prior draft with incomplete data.
        stand_by_id={str(r.get("team_id")):r for r in standings}
        ev_st=stand_by_id.get(str(m.get("ev_id")),{})
        dep_st=stand_by_id.get(str(m.get("dep_id")),{})
        has_team_data=bool(ev.get("oynanan") and dep.get("oynanan") or ev_st.get("played") and dep_st.get("played"))
        if not has_team_data and not (ev.get("son_mac_analizi") and dep.get("son_mac_analizi")):
            continue
        # All model inputs needed by computeMatchLambdas and selection evidence; only
        # starting-XI identity is needed for quality scoring, not full squad profiles.
        lu=d.get("kadrolar")
        lrows=lineup_rows(lu)
        lineups=[]
        for row in lrows:
            if not isinstance(row,dict):continue
            if row.get("source") in {"squad_cache","players_fallback"}:continue
            starters=row.get("startXI") or row.get("starters") or []
            lineups.append({"team":row.get("team") or {"id":row.get("team_id")},
                            "startXI":[{"player":{k:p.get(k) for k in ("id","name","number") if k in p}}
                                       for x in starters if isinstance(x,dict) for p in [x.get("player") or x.get("oyuncu") or x] if isinstance(p,dict)]})
        detail={"form_son5":d.get("form_son5") if isinstance(d.get("form_son5"),dict) else {}}
        if lineups:detail["kadrolar"]=lineups
        for field in ("sakatlar","injuries","sakatliklar"):
            if isinstance(d.get(field),list):detail[field]=[{}] if d[field] else []
        if d.get("sakat_ceza"):detail["sakat_ceza"]=d["sakat_ceza"]
        odds=_prematch_compact_odds(d.get("oranlar"))
        # Preserve a known pre-match quote on a temporary empty/failed provider response.
        prior_odds=((previous or {}).get("inputs") or {}).get("detay",{}).get("oranlar")
        if prior_odds and (not odds or not (odds.get("bookmakers") or odds.get("mac_sonucu") or odds.get("alt_ust") or odds.get("kg_var"))):
            odds=prior_odds
        if odds is not None:detail["oranlar"]=odds
        inputs={"ev_istatistik":ev,"dep_istatistik":dep,"detay":detail,"standings":standings}
        both_forms=bool((ev.get("form_son5") or detail["form_son5"].get("ev") or detail["form_son5"].get("home") or ev_st.get("form")) and
                        (dep.get("form_son5") or detail["form_son5"].get("deplasman") or detail["form_son5"].get("away") or dep_st.get("form")))
        # 35 points team data + 25 form matches baseline minimum 55.
        def has_goals(stat,side,standing):
            def valid(v):
                try:return v is not None and str(v)!="" and 0<=float(v)<100000
                except (ValueError,TypeError):return False
            for kind in ("atilan","yenilen"):
                recent=(stat.get("son_mac_analizi") or {})
                recent=recent.get("10") or recent.get("5") or recent.get("20") or {}
                direct=any(valid(obj.get(kind+"_ort")) or valid(obj.get(kind)) for obj in (stat,stat.get(side) or {}) if obj.get("oynanan"))
                if not (direct or recent.get("n") and valid(recent.get(kind+"_ort")) or standing.get("played") and valid(standing.get("goals_for" if kind=="atilan" else "goals_against"))):
                    return False
            return True
        usable_goals=has_goals(ev,"ic_saha",ev_st) and has_goals(dep,"deplasman",dep_st)
        if previous and not usable_goals:continue
        freeze=has_team_data and both_forms and usable_goals and (kick-now).total_seconds()<=PREMATCH_LOCK_HOURS*3600
        if previous and not both_forms and (previous.get("inputs") or {}).get("ev_istatistik",{}).get("form_son5") and (previous.get("inputs") or {}).get("dep_istatistik",{}).get("form_son5"):
            continue
        m["prematch_model"]={"schema":PREMATCH_MODEL_SCHEMA,"fixture_id":str(m["id"]),
            "kickoff_ts":int(kick.timestamp()),"captured_at":now.isoformat(),"frozen":bool(freeze),"inputs":inputs}

def save_matches(filepath, matches):
    ids=set()
    for m in matches or []:
        if not isinstance(m,dict) or m.get("id") is None or str(m["id"]) in ids or not m.get("ev_sahibi") or not m.get("deplasman"):
            raise ValueError("Invalid or duplicate fixture; prior JSON preserved")
        ids.add(str(m["id"]))
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "updatedAt": now_iso,
        "generatedAt": now_iso,
        "generated_at": now_iso,
        "retentionDays": RETENTION_DAYS,
        "count": len(matches or []),
        "matches": matches or [],
    }
    _atomic_json_write(filepath, payload)


def print_match_summary(matches):
    live_count = sum(
        1 for m in matches
        if str(m.get("durum") or "").lower().startswith("canli")
        or str(m.get("durum_kod") or "").upper() in LIVE_CODES
    )
    report=Counter()
    for m in matches:
        d=m.get("detay") or {};lu=lineup_rows(d.get("kadrolar"));confirmed=[x for x in lu if x.get("source") not in {"squad_cache","players_fallback"} and len(x.get("startXI") or [])==11]
        report["confirmed_both_lineups" if len(confirmed)==2 else "partial_or_temporary_lineups" if lu else "no_lineups"]+=1
        for key in ("oyuncular","h2h","oranlar","sakatliklar","istatistik_ozet"):
            if d.get(key) is not None:report[key]+=1
        if d.get("xg_ev") is not None or d.get("xg_dep") is not None:report["xg"]+=1
        if all((m.get(k) or {}).get("source")=="apisports_team_statistics" for k in ("ev_istatistik","dep_istatistik")):report["team_season_both"]+=1
        if m.get("durum_kod") in FINISHED_CODES:report["finished"]+=1
    print("[DATA_QUALITY]",json.dumps(dict(report),ensure_ascii=False))
    print("Tarih dagilimi:", dict(Counter(m.get("tarih_tr") for m in matches)))
    print(f"Canli tespit edilen mac sayisi: {live_count}")
    for m in matches[:25]:
        ev_stat = m.get("ev_istatistik") or {}
        dep_stat = m.get("dep_istatistik") or {}
        stat_info = ""
        if ev_stat or dep_stat:
            stat_info = (
                f" | Ort: {ev_stat.get('atilan_ort', '-')} - {dep_stat.get('atilan_ort', '-')}"
                f" | Form: {ev_stat.get('form_son5') or '-'} / {dep_stat.get('form_son5') or '-'}"
            )
        print(
            f"[{m['tarih_tr']} {m['saat_tr']}] ({m['lig_kodu'] or '-'}) {m['ev_sahibi']} vs {m['deplasman']} "
            f"| Skor: {m['skor_yazi']} (IY: {m['iy_skor_yaz']}) | Durum: {m['durum']}{stat_info}"
        )


def print_run_artifacts_summary(match_count):
    files_present = [f for f in (OUTPUT_FILE, STANDINGS_FILE) if os.path.exists(f)]
    print(f"[SYNC_HINT] retention_days={RETENTION_DAYS} matches={match_count} files={','.join(files_present)}")
    print(json.dumps({"requests":_REQUEST_COUNT,"daily_remaining":_DAILY_REMAINING,"api_status_counts":dict(_API_COUNTS),"cache_hits":_CACHE_HITS},ensure_ascii=False))


def main():
    if not APISPORTS_KEY:
        print("[ERROR] API key missing; existing files unchanged.")
        return 2
    target_date_str, prev_date_str, now_tr = get_tr_window()
    print(f"API-Sports cekimi basladi | Bugun (TR): {target_date_str} | Dun (TR): {prev_date_str}")

    existing_matches = load_existing_matches(OUTPUT_FILE)
    existing_by_id = {
        str(m["id"]): m
        for m in existing_matches
        if isinstance(m, dict) and m.get("id") is not None
    }

    result = fetch_matches(target_date_str, prev_date_str, now_tr, existing_by_id, {}, enrich=False)
    if result is None:
        print(f"API hatasi nedeniyle mevcut {OUTPUT_FILE} korundu ({len(existing_matches)} mac).")
        print_run_artifacts_summary(len(existing_matches))
        return 1

    active_pairs=sorted({(int(m["lig_id"]),int(m["sezon"])) for m in result if m.get("lig_id") is not None and m.get("sezon") is not None})
    standings_map=sync_standings(now_tr,active_pairs=active_pairs) if should_sync_standings(STANDINGS_FILE) else load_standings_map(STANDINGS_FILE)
    result = preserve_finished_data(result, existing_matches)
    enrich_matches_from_apisports(result,existing_by_id,standings_map)
    capture_prematch_models(result, existing_by_id, standings_map)

    print(f"Pencere icin toplam {len(result)} mac bulundu.")
    if result:
        print_match_summary(result)
        save_matches(OUTPUT_FILE, result)
        print(f"{OUTPUT_FILE} guncellendi ({len(result)} mac).")
        print_run_artifacts_summary(len(result))
    else:
        if existing_matches:
            print(f"Yeni mac 0 geldi; mevcut {OUTPUT_FILE} korundu.")
            print_run_artifacts_summary(len(existing_matches))
        else:
            save_matches(OUTPUT_FILE, [])
            print(f"Mac yok; {OUTPUT_FILE} bos liste [] olarak kaydedildi.")
            print_run_artifacts_summary(0)


    return 0


if __name__ == "__main__":
    raise SystemExit(main())
