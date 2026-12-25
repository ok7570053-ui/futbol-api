from collections import Counter, deque
import json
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
FINISHED_CODES = {"FT", "AET", "PEN", "AWD", "WO", "CANC", "ABD", "PST", "SUSP", "INT"}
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
    return dt_tr.strftime("%Y-%m-%d") in (target_date_str, prev_date_str)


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
    if not APISPORTS_KEY:
        return None

    max_retries = 4
    for attempt in range(max_retries):
        _wait_for_rate_slot()
        try:
            resp = requests.get(
                f"{APISPORTS_BASE_URL}{path}",
                headers=_headers(),
                params=params,
                timeout=25,
            )

            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                try:
                    wait_sec = max(10.0, float(retry_after)) if retry_after else 20.0 * (attempt + 1)
                except ValueError:
                    wait_sec = 20.0 * (attempt + 1)
                print(f"[RATE] 429 ({path}) -> {wait_sec:.0f}s bekleniyor ({attempt + 1}/{max_retries})")
                time.sleep(wait_sec)
                continue

            if resp.status_code != 200:
                print(f"[WARN] API-Sports HTTP {resp.status_code} ({path}): {resp.text[:250]}")
                return None

            payload = resp.json()
            errors = payload.get("errors")
            if isinstance(errors, dict) and errors:
                print(f"[WARN] API-Sports errors ({path}): {errors}")
                if "rateLimit" in errors:
                    time.sleep(20.0 * (attempt + 1))
                    continue

            return payload.get("response") or []
        except (requests.RequestException, ValueError) as exc:
            print(f"[WARN] API-Sports hata ({path}): {exc}")
            time.sleep(3.0 * (attempt + 1))

    return None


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
            num_val = normalized.get("numara")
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
    if isinstance(lineups, list) and len(lineups) >= 2:
        for entry in lineups:
            if isinstance(entry, dict):
                start_xi = entry.get("startXI") or entry.get("starters")
                if isinstance(start_xi, list) and len(start_xi) > 0:
                    return True
        return False
    if isinstance(lineups, dict):
        if lineups.get("source") in {"players_fallback", "squad_cache"}:
            if _has_valid_players(lineups.get("players")):
                return True
            for key in ("lineups", "kadrolar"):
                if _has_valid_lineups(lineups.get(key)):
                    return True
        for side in ("home", "away"):
            block = lineups.get(side)
            if isinstance(block, dict):
                starters = block.get("starters") or block.get("startXI")
                if isinstance(starters, list) and len(starters) > 0:
                    return True
        for key in ("lineups", "kadrolar"):
            if _has_valid_lineups(lineups.get(key)):
                return True
    return False


def _has_valid_players(players):
    if isinstance(players, list) and len(players) > 0:
        return True
    if isinstance(players, dict) and len(players) > 0:
        return True
    return False


def _has_valid_odds(odds):
    if not isinstance(odds, dict):
        return False
    for key in ("mac_sonucu", "alt_ust", "kg_var"):
        vals = odds.get(key)
        if isinstance(vals, list) and len(vals) > 0:
            return True
    return False


def _normalize_odd_values(values):
    if not isinstance(values, list):
        return None
    cleaned = []
    for item in values:
        if not isinstance(item, dict):
            continue
        label = item.get("value")
        raw_odd = item.get("odd")
        try:
            odd_val = float(str(raw_odd).replace(",", ".").strip())
        except (TypeError, ValueError):
            continue
        if odd_val <= 1.0:
            continue
        cleaned.append({"value": label, "odd": odd_val})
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
            json.dump(data, f, ensure_ascii=False, indent=2)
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


def build_stats_payload(stat_rows):
    if not stat_rows or len(stat_rows) < 2:
        return None, None, None, None

    home_stats = stat_rows[0].get("statistics") or []
    away_stats = stat_rows[1].get("statistics") or []
    if not home_stats and not away_stats:
        return None, None, None, None

    ozet = {}
    for row in home_stats:
        key = norm_stat_key(row.get("type"))
        if key:
            ozet.setdefault(key, {"ev": None, "deplasman": None})["ev"] = parse_stat_value(row.get("value"))
    for row in away_stats:
        key = norm_stat_key(row.get("type"))
        if key:
            ozet.setdefault(key, {"ev": None, "deplasman": None})["deplasman"] = parse_stat_value(row.get("value"))

    xg_ev = (ozet.get("expected_goals") or {}).get("ev")
    if xg_ev is None:
        xg_ev = (ozet.get("xg") or {}).get("ev")
    xg_dep = (ozet.get("expected_goals") or {}).get("deplasman")
    if xg_dep is None:
        xg_dep = (ozet.get("xg") or {}).get("deplasman")

    ham = {
        "ev": home_stats,
        "deplasman": away_stats,
    }
    return ozet or None, ham, xg_ev, xg_dep


def extract_goal_minutes(events_rows):
    if not events_rows:
        return None, []
    goals = []
    for ev in events_rows:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "").lower()
        if "goal" in etype:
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
    rows = _safe_get_response("/odds", {"fixture": fixture_id})
    if not rows:
        return None
    bookmakers = rows[0].get("bookmakers") or []
    if not bookmakers:
        return None

    def pick_bet_from_book(bets, keywords):
        for b in bets:
            name = str(b.get("name") or "").lower()
            if any(k in name for k in keywords) and "1st half" not in name and "half" not in name:
                norm_vals = _normalize_odd_values(b.get("values"))
                if norm_vals:
                    return norm_vals
        return None

    sources = []
    mac_sonucu = None
    alt_ust = None
    kg_var = None

    for book in bookmakers:
        bets = book.get("bets") or []
        if not bets:
            continue
        ms = pick_bet_from_book(bets, ("match winner", "1x2"))
        au = pick_bet_from_book(bets, ("goals over/under", "over/under"))
        kg = pick_bet_from_book(bets, ("both teams score", "btts"))

        if ms or au or kg:
            b_name = book.get("name")
            if b_name and b_name not in sources:
                sources.append(b_name)
            if mac_sonucu is None and ms:
                mac_sonucu = ms
            if alt_ust is None and au:
                alt_ust = au
            if kg_var is None and kg:
                kg_var = kg
            if mac_sonucu and alt_ust and kg_var:
                break

    if mac_sonucu or alt_ust or kg_var:
        return {
            "kaynak": ", ".join(sources) if sources else None,
            "mac_sonucu": mac_sonucu,
            "alt_ust": alt_ust,
            "kg_var": kg_var,
        }
    return None


def _sanitize_h2h_rows(h2h_rows):
    if not isinstance(h2h_rows, list):
        return h2h_rows
    cleaned = []
    for item in h2h_rows:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        # h2h içindeki fixture.status verisinin kök maç durumunu ezmesini engelle
        if isinstance(copy_item.get("fixture"), dict):
            fx = dict(copy_item["fixture"])
            fx.pop("status", None)
            copy_item["fixture"] = fx
        cleaned.append(copy_item)
    return cleaned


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
    if not should_include_match(dt_tr, target_date_str, prev_date_str):
        return None

    match_date_tr = forced_day or dt_tr.strftime("%Y-%m-%d")

    comp_id = league.get("id")
    comp_name = league.get("name")
    comp_code = league.get("country")

    if TARGET_LEAGUES and comp_id not in TARGET_LEAGUES and comp_code not in TARGET_LEAGUES:
        return None

    home = teams.get("home") or {}
    away = teams.get("away") or {}
    ev_sahibi = home.get("name") or ""
    deplasman = away.get("name") or ""
    if not ev_sahibi or not deplasman:
        return None

    status_info = fixture.get("status") or {}
    status_raw = str(status_info.get("short") or "").upper()
    elapsed = status_info.get("elapsed")

    durum = STATUS_MAP.get(status_raw, status_raw or "Baslamadi")
    if status_raw in LIVE_CODES and elapsed is not None and status_raw != "HT":
        durum = f"Canli ({elapsed}')"

    ev_skor = goals.get("home")
    dep_skor = goals.get("away")
    iy_ev_skor = halftime.get("home")
    iy_dep_skor = halftime.get("away")

    skor_yazi = f"{ev_skor} - {dep_skor}" if ev_skor is not None and dep_skor is not None else " - "
    iy_skor_yaz = f"{iy_ev_skor} - {iy_dep_skor}" if iy_ev_skor is not None and iy_dep_skor is not None else "-"

    return {
        "id": fixture.get("id"),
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
            played = r.get("played") or 0
            gf = r.get("goals_for") or 0
            ga = r.get("goals_against") or 0
            summary[(str(lid_str), str(tid))] = {
                "sira": r.get("rank"),
                "oynanan": played,
                "atilan": gf,
                "yenilen": ga,
                "atilan_ort": round(gf / played, 2) if played else None,
                "yenilen_ort": round(ga / played, 2) if played else None,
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


def enrich_matches_from_apisports(matches, existing_by_id, standings_map):
    if not APISPORTS_KEY or not matches:
        return

    team_stats_lookup = compute_team_stats_from_standings(standings_map)
    player_backfill_used = 0
    form_cache = load_form_cache()
    squad_cache = load_squad_cache()
    form_calls_ref = [0]

    for m in matches:
        fid = m.get("id")
        if not fid:
            continue

        # Kök durum alanlarını koru (h2h veya başka alt bloklar tarafından ezilmesin)
        root_durum_kod = m.get("durum_kod")
        root_durum = m.get("durum")
        root_dakika = m.get("dakika")
        root_skor = dict(m.get("skor") or {})

        old_m = existing_by_id.get(str(fid)) or {}
        old_detay = old_m.get("detay") if isinstance(old_m.get("detay"), dict) else {}
        detay = m.get("detay") if isinstance(m.get("detay"), dict) else {}

        lid_str = str(m.get("lig_id") or "")
        ev_key = (lid_str, str(m.get("ev_id") or ""))
        dep_key = (lid_str, str(m.get("dep_id") or ""))
        if ev_key in team_stats_lookup:
            m["ev_istatistik"] = dict(team_stats_lookup[ev_key])
        if dep_key in team_stats_lookup:
            m["dep_istatistik"] = dict(team_stats_lookup[dep_key])

        ev_form = _apply_team_form(
            m,
            "ev",
            "ev_istatistik",
            m.get("ev_id"),
            old_m.get("ev_istatistik"),
            form_cache,
            form_calls_ref,
        )
        dep_form = _apply_team_form(
            m,
            "deplasman",
            "dep_istatistik",
            m.get("dep_id"),
            old_m.get("dep_istatistik"),
            form_cache,
            form_calls_ref,
        )
        detay["form_son5"] = {"ev": ev_form, "deplasman": dep_form}

        code = str(root_durum_kod or "").upper()

        if code in STATS_ELIGIBLE_CODES:
            stat_rows = _safe_get_response("/fixtures/statistics", {"fixture": fid})
            ozet, ham, xg_ev, xg_dep = build_stats_payload(stat_rows)
            if ozet is not None:
                detay["istatistik_ozet"] = ozet
            elif old_detay.get("istatistik_ozet") is not None:
                detay["istatistik_ozet"] = old_detay["istatistik_ozet"]

            if ham is not None:
                detay["istatistik_ham"] = ham
            elif old_detay.get("istatistik_ham") is not None:
                detay["istatistik_ham"] = old_detay["istatistik_ham"]

            if xg_ev is not None:
                detay["xg_ev"] = xg_ev
            elif old_detay.get("xg_ev") is not None:
                detay["xg_ev"] = old_detay["xg_ev"]

            if xg_dep is not None:
                detay["xg_dep"] = xg_dep
            elif old_detay.get("xg_dep") is not None:
                detay["xg_dep"] = old_detay["xg_dep"]

            events_rows = _safe_get_response("/fixtures/events", {"fixture": fid})
            ev_count, goal_minutes = extract_goal_minutes(events_rows)
            if ev_count is not None:
                detay["olay_sayisi"] = ev_count
                detay["gol_dakikalari"] = goal_minutes
            elif old_detay.get("olay_sayisi") is not None:
                detay["olay_sayisi"] = old_detay["olay_sayisi"]
                detay["gol_dakikalari"] = old_detay.get("gol_dakikalari") or []

            old_players = old_detay.get("oyuncular")
            if ENABLE_PLAYERS:
                if code in LIVE_CODES:
                    players_rows = _safe_get_response("/fixtures/players", {"fixture": fid})
                    if _has_valid_players(players_rows):
                        detay["oyuncular"] = players_rows
                    elif _has_valid_players(old_players):
                        detay["oyuncular"] = old_players
                elif _has_valid_players(old_players):
                    detay["oyuncular"] = old_players
                elif code in DONE_MATCH_CODES and player_backfill_used < MAX_PLAYER_BACKFILL_PER_RUN:
                    player_backfill_used += 1
                    players_rows = _safe_get_response("/fixtures/players", {"fixture": fid})
                    if _has_valid_players(players_rows):
                        detay["oyuncular"] = players_rows
            elif _has_valid_players(old_players):
                detay["oyuncular"] = old_players

        old_lineups = normalize_lineups_payload(old_detay.get("kadrolar"))
        if _has_valid_lineups(old_lineups):
            detay["kadrolar"] = old_lineups
            _record_squad_cache_from_lineups(old_lineups, squad_cache)
        elif code in STATS_ELIGIBLE_CODES:
            lineups_rows = _safe_get_response("/fixtures/lineups", {"fixture": fid})
            norm_lineups_rows = normalize_lineups_payload(lineups_rows)
            if _has_valid_lineups(norm_lineups_rows):
                detay["kadrolar"] = norm_lineups_rows
                _record_squad_cache_from_lineups(norm_lineups_rows, squad_cache)
            else:
                players_src = detay.get("oyuncular") or old_detay.get("oyuncular")
                if _has_valid_players(players_src):
                    detay["kadrolar"] = {"source": "players_fallback", "players": players_src}
                else:
                    cached_fallback = _build_squad_cache_fallback(m, squad_cache)
                    if cached_fallback is not None:
                        detay["kadrolar"] = cached_fallback
                    elif old_lineups:
                        detay["kadrolar"] = old_lineups
                    else:
                        detay["kadrolar"] = {"status": "unavailable", "source": "provider_missing"}
        elif old_lineups:
            detay["kadrolar"] = old_lineups
        else:
            cached_fallback = _build_squad_cache_fallback(m, squad_cache)
            if cached_fallback is not None:
                detay["kadrolar"] = cached_fallback

        if old_detay.get("sakatliklar") is not None:
            detay["sakatliklar"] = old_detay["sakatliklar"]
        elif code == "NS" or code in LIVE_CODES:
            inj_rows = _safe_get_response("/injuries", {"fixture": fid})
            if inj_rows:
                detay["sakatliklar"] = inj_rows

        old_odds = old_detay.get("oranlar")
        if _has_valid_odds(old_odds):
            detay["oranlar"] = old_odds
        elif code in {"NS"} | LIVE_CODES:
            odds_payload = fetch_odds_internal(fid)
            if _has_valid_odds(odds_payload):
                detay["oranlar"] = odds_payload
            elif old_odds is not None:
                detay["oranlar"] = old_odds

        if old_detay.get("h2h") is not None:
            detay["h2h"] = _sanitize_h2h_rows(old_detay["h2h"])
        elif m.get("ev_id") and m.get("dep_id") and code in {"NS"} | LIVE_CODES:
            h2h_rows = _safe_get_response(
                "/fixtures/headtohead",
                {"h2h": f"{m['ev_id']}-{m['dep_id']}", "last": 5},
            )
            if h2h_rows:
                detay["h2h"] = _sanitize_h2h_rows(h2h_rows)

        m["detay"] = detay
        m["durum_kod"] = root_durum_kod
        m["durum"] = root_durum
        m["dakika"] = root_dakika
        m["skor"] = root_skor

    save_form_cache(form_cache)
    save_squad_cache(squad_cache)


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


def sync_standings(now_tr, extra_league_ids=None):
    leagues_env = os.environ.get("STANDINGS_LEAGUES", "").strip()
    if leagues_env:
        league_ids = [int(x.strip()) for x in leagues_env.split(",") if x.strip().isdigit()]
    else:
        league_ids = list(DEFAULT_STANDINGS_LEAGUES)

    if SYNC_ACTIVE_LEAGUES and extra_league_ids:
        existing_set = set(league_ids)
        added = 0
        for lid in extra_league_ids:
            if lid not in existing_set and added < MAX_ACTIVE_STANDINGS_PER_RUN:
                league_ids.append(lid)
                existing_set.add(lid)
                added += 1

    season = get_season_year(now_tr)
    leagues_out = load_standings_map(STANDINGS_FILE)

    for lid in league_ids:
        resp = _safe_get_response("/standings", {"league": lid, "season": season})
        if resp is None:
            continue
        rows_out = []
        if resp:
            groups = ((resp[0].get("league") or {}).get("standings")) or []
            table = []
            for grp in groups:
                if isinstance(grp, list) and len(grp) > len(table):
                    table = grp
            for r in table:
                team = r.get("team") or {}
                all_s = r.get("all") or {}
                goals = all_s.get("goals") or {}
                rows_out.append({
                    "rank": r.get("rank"),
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
        leagues_out[str(lid)] = rows_out

    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "updatedAt": now_iso,
        "generatedAt": now_iso,
        "updated_at": now_iso,
        "season": season,
        "leagues": leagues_out,
    }
    _atomic_json_write(STANDINGS_FILE, payload)
    print(f"{STANDINGS_FILE} guncellendi ({len(leagues_out)} lig).")
    return leagues_out


def fetch_matches(target_date_str, prev_date_str, now_tr, existing_by_id, standings_map):
    if not APISPORTS_KEY:
        print("UYARI: APISPORTS_KEY ortam degiskeni bulunamadi.")
        return []

    matches = []
    seen_ids = set()
    any_success = False

    for d_str in (prev_date_str, target_date_str):
        day_fixtures = _safe_get_response("/fixtures", {"date": d_str, "timezone": "Europe/Istanbul"})
        raw_count = 0 if day_fixtures is None else len(day_fixtures)
        print(f"[DEBUG] {d_str} -> {raw_count} raw fixture")
        if day_fixtures is None:
            continue
        any_success = True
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

    if not any_success:
        return None

    enrich_matches_from_apisports(matches, existing_by_id, standings_map)
    matches.sort(key=lambda x: (x["tarih_tr"], x["saat_tr"], str(x["lig_kodu"] or ""), x["ev_sahibi"] or ""))
    return matches


def preserve_finished_data(new_matches, existing_matches):
    cutoff_date = (datetime.now(TR_TZ) - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")

    by_id = {}
    for old_m in (existing_matches or []):
        if isinstance(old_m, dict) and old_m.get("id") is not None:
            old_date = str(old_m.get("tarih_tr") or "")
            if old_date and old_date < cutoff_date:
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

        if old_code in DONE_MATCH_CODES and old_has_ft and new_code not in DONE_MATCH_CODES and not new_has_ft:
            m["durum_kod"] = old_m.get("durum_kod")
            m["durum"] = old_m.get("durum")
            m["dakika"] = old_m.get("dakika")
            m["skor"] = old_skor
            m["skor_yazi"] = old_m.get("skor_yazi")
            m["iy_skor_yaz"] = old_m.get("iy_skor_yaz")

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
            elif new_detay.get(k) is None and v is not None:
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


def save_matches(filepath, matches):
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "updatedAt": now_iso,
        "generatedAt": now_iso,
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


def main():
    target_date_str, prev_date_str, now_tr = get_tr_window()
    print(f"API-Sports cekimi basladi | Bugun (TR): {target_date_str} | Dun (TR): {prev_date_str}")

    existing_matches = load_existing_matches(OUTPUT_FILE)
    existing_by_id = {
        str(m["id"]): m
        for m in existing_matches
        if isinstance(m, dict) and m.get("id") is not None
    }

    extra_leagues = sorted({
        int(m["lig_id"])
        for m in existing_matches
        if isinstance(m, dict) and m.get("lig_id") is not None
    }) if SYNC_ACTIVE_LEAGUES else None

    if should_sync_standings(STANDINGS_FILE):
        standings_map = sync_standings(now_tr, extra_league_ids=extra_leagues)
    else:
        standings_map = load_standings_map(STANDINGS_FILE)

    result = fetch_matches(target_date_str, prev_date_str, now_tr, existing_by_id, standings_map)

    if result is None:
        print(f"API hatasi nedeniyle mevcut {OUTPUT_FILE} korundu ({len(existing_matches)} mac).")
        print_run_artifacts_summary(len(existing_matches))
        return

    result = preserve_finished_data(result, existing_matches)

    print(f"Pencere icin toplam {len(result)} mac bulundu.")
    if result:
        print_match_summary(result)
        save_matches(OUTPUT_FILE, result)
        print(f"{OUTPUT_FILE} guncellendi ({len(result)} mac).")
        print_run_artifacts_summary(len(result))
    else:
        if existing_matches:
            save_matches(OUTPUT_FILE, existing_matches)
            print(f"Yeni mac 0 geldi; mevcut {OUTPUT_FILE} korundu.")
            print_run_artifacts_summary(len(existing_matches))
        else:
            save_matches(OUTPUT_FILE, [])
            print(f"Mac yok; {OUTPUT_FILE} bos liste [] olarak kaydedildi.")
            print_run_artifacts_summary(0)


if __name__ == "__main__":
    main()
