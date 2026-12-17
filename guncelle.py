import os
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

PITCHAPI_KEY = os.environ.get("PITCHAPI_KEY", "").strip()
PITCHAPI_BASE_URL = "https://api.pitchapi.dev/v1"
OUTPUT_FILE = "maclar.json"
TR_TZ = ZoneInfo("Europe/Istanbul")

# İstersen lig filtreleme için kullanabilirsin; boş bırakırsan gelen tüm maçları alır
TARGET_LEAGUES = []

STATUS_MAP = {
    "SCHEDULED": "Baslamadi",
    "TIMED": "Baslamadi",
    "UPCOMING": "Baslamadi",
    "NOT_STARTED": "Baslamadi",
    "NS": "Baslamadi",
    "LIVE": "Canli",
    "IN_PLAY": "Canli",
    "IN_PROGRESS": "Canli",
    "1H": "Canli",
    "2H": "Canli",
    "LIVE_1H": "Canli",
    "LIVE_2H": "Canli",
    "PAUSED": "Devre Arasi",
    "HT": "Devre Arasi",
    "HALFTIME": "Devre Arasi",
    "FINISHED": "Bitti",
    "PLAYED": "Bitti",
    "FT": "Bitti",
    "ENDED": "Bitti",
    "POSTPONED": "Ertelendi",
    "SUSPENDED": "Askida",
    "CANCELLED": "Iptal",
}

LIVE_CODES = {"LIVE", "IN_PLAY", "IN_PROGRESS", "1H", "2H", "LIVE_1H", "LIVE_2H", "PAUSED", "HT", "HALFTIME"}
FINISHED_CODES = {"FINISHED", "PLAYED", "FT", "ENDED", "AWARDED", "CANCELLED", "POSTPONED", "SUSPENDED"}
DONE_MATCH_CODES = {"FINISHED", "PLAYED", "FT", "ENDED", "AWARDED"}


def get_tr_window():
    now_tr = datetime.now(TR_TZ)
    start_tr = now_tr.replace(hour=0, minute=0, second=0, microsecond=0)

    target_date_str = start_tr.strftime("%Y-%m-%d")
    prev_date_str = (start_tr - timedelta(days=1)).strftime("%Y-%m-%d")
    return target_date_str, prev_date_str, now_tr


def get_season_str(dt_tr):
    if dt_tr.month >= 7:
        return f"{dt_tr.year}-{dt_tr.year + 1}"
    return f"{dt_tr.year - 1}-{dt_tr.year}"


def should_include_match(dt_tr, target_date_str, prev_date_str):
    match_date_str = dt_tr.strftime("%Y-%m-%d")
    return match_date_str in (target_date_str, prev_date_str)


def _unwrap_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), dict):
            for k in ("matches", "items", "results", "fixtures", "players", "lineups"):
                if isinstance(payload["data"].get(k), list):
                    return payload["data"][k]
        if isinstance(payload.get("data"), list):
            return payload["data"]
        for k in ("matches", "items", "results", "fixtures", "players", "lineups"):
            if isinstance(payload.get(k), list):
                return payload[k]
    return []


def _unwrap_dict(payload):
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), dict):
            return payload["data"]
        return payload
    return {}


def _safe_get_json(url, headers, params=None):
    try:
        resp = requests.get(url, headers=headers, params=params, timeout=20)
        if resp.status_code == 200:
            return resp.json()
        return None
    except requests.RequestException:
        return None
    except ValueError:
        return None


def _extract_name_and_id(obj, fallback_name_key=None, raw=None):
    if isinstance(obj, dict):
        obj_id = obj.get("id") or obj.get("team_id") or obj.get("league_id")
        name = obj.get("name") or obj.get("title") or obj.get("short_name") or obj.get("shortName")
        code = obj.get("code") or obj.get("tla") or obj.get("country_code")
        logo = obj.get("logo") or obj.get("crest") or obj.get("image_url") or obj.get("logo_url")
        return obj_id, name, code, logo
    if isinstance(obj, str) and obj.strip():
        return None, obj.strip(), None, None
    if fallback_name_key and isinstance(raw, dict):
        val = raw.get(fallback_name_key)
        if isinstance(val, str) and val.strip():
            return None, val.strip(), None, None
    return None, None, None, None


def _extract_referee(m):
    if not isinstance(m, dict):
        return None
    ref = m.get("referee") or m.get("referee_name")
    if isinstance(ref, str) and ref.strip():
        return ref.strip()
    if isinstance(ref, dict):
        return ref.get("name") or ref.get("full_name")
    refs = m.get("referees")
    if isinstance(refs, list) and refs:
        first = refs[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
        if isinstance(first, dict):
            return first.get("name") or first.get("full_name")
    return None


def _extract_scores(m):
    score = m.get("score") if isinstance(m.get("score"), dict) else {}
    full_time = score.get("fullTime") if isinstance(score.get("fullTime"), dict) else {}
    half_time = score.get("halfTime") if isinstance(score.get("halfTime"), dict) else {}

    ev_skor = m.get("score_home") if m.get("score_home") is not None else full_time.get("home")
    dep_skor = m.get("score_away") if m.get("score_away") is not None else full_time.get("away")

    iy_ev_skor = (
        m.get("ht_score_home")
        if m.get("ht_score_home") is not None
        else (
            score.get("ht_home")
            if score.get("ht_home") is not None
            else (
                score.get("halftime_home")
                if score.get("halftime_home") is not None
                else half_time.get("home")
            )
        )
    )
    iy_dep_skor = (
        m.get("ht_score_away")
        if m.get("ht_score_away") is not None
        else (
            score.get("ht_away")
            if score.get("ht_away") is not None
            else (
                score.get("halftime_away")
                if score.get("halftime_away") is not None
                else half_time.get("away")
            )
        )
    )

    if (iy_ev_skor is None or iy_dep_skor is None) and isinstance(m.get("ht_score"), str) and "-" in m["ht_score"]:
        parts = [p.strip() for p in m["ht_score"].split("-")]
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            iy_ev_skor = int(parts[0])
            iy_dep_skor = int(parts[1])

    return ev_skor, dep_skor, iy_ev_skor, iy_dep_skor


def format_match(m, target_date_str, prev_date_str):
    if not isinstance(m, dict):
        return None

    utc_str = (
        m.get("time_utc")
        or m.get("utcDate")
        or m.get("start_time_utc")
        or m.get("date_utc")
        or m.get("date")
    )
    if not utc_str:
        return None

    try:
        dt_utc = datetime.fromisoformat(str(utc_str).replace("Z", "+00:00"))
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=ZoneInfo("UTC"))
    except ValueError:
        return None

    dt_tr = dt_utc.astimezone(TR_TZ)
    if not should_include_match(dt_tr, target_date_str, prev_date_str):
        return None

    match_date_tr = dt_tr.strftime("%Y-%m-%d")

    comp_raw = m.get("league") or m.get("competition") or {}
    home_raw = m.get("home_team") or m.get("homeTeam") or m.get("home") or {}
    away_raw = m.get("away_team") or m.get("awayTeam") or m.get("away") or {}

    comp_id, comp_name, comp_code, _ = _extract_name_and_id(comp_raw, "league_name", m)
    ev_id, ev_sahibi, _, ev_logo = _extract_name_and_id(home_raw, "home_team_name", m)
    dep_id, deplasman, _, dep_logo = _extract_name_and_id(away_raw, "away_team_name", m)

    if not ev_sahibi or not deplasman:
        return None

    lig_kodu = comp_code or (comp_id if isinstance(comp_id, str) else None)
    if TARGET_LEAGUES and lig_kodu not in TARGET_LEAGUES and comp_id not in TARGET_LEAGUES:
        return None

    ev_skor, dep_skor, iy_ev_skor, iy_dep_skor = _extract_scores(m)
    status_raw = str(m.get("status") or "").upper()
    skor_yazi = f"{ev_skor} - {dep_skor}" if ev_skor is not None and dep_skor is not None else " - "
    iy_skor_yazi = f"{iy_ev_skor} - {iy_dep_skor}" if iy_ev_skor is not None and iy_dep_skor is not None else "-"

    return {
        "id": m.get("id") or m.get("match_id"),
        "kaynak": "pitchapi",
        "lig_id": comp_id,
        "lig_kodu": lig_kodu,
        "lig": comp_name or lig_kodu,
        "tarih_tr": match_date_tr,
        "saat_tr": dt_tr.strftime("%H:%M"),
        "tarih_saat_utc": str(utc_str),
        "durum_kod": status_raw,
        "durum": STATUS_MAP.get(status_raw, status_raw or "Baslamadi"),
        "ev_id": ev_id,
        "dep_id": dep_id,
        "ev_sahibi": ev_sahibi,
        "deplasman": deplasman,
        "ev_logo": ev_logo or m.get("home_logo"),
        "dep_logo": dep_logo or m.get("away_logo"),
        "hakem": _extract_referee(m),
        "skor_yazi": skor_yazi,
        "iy_skor_yaz": iy_skor_yazi,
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
            "olay_sayisi": None,
            "gol_dakikalari": [],
            "kadrolar": None,
            "oyuncular": None,
            "momentum": None,
            "h2h": None,
        },
    }


def enrich_live_matches(matches, headers, now_tr):
    if not PITCHAPI_KEY or not matches:
        return

    for m in matches:
        mid = m.get("id")
        if not mid:
            continue

        code = str(m.get("durum_kod") or "").upper()
        if code in FINISHED_CODES:
            continue

        should_probe_live = code in LIVE_CODES
        if not should_probe_live and m.get("tarih_saat_utc"):
            try:
                dt_utc = datetime.fromisoformat(str(m["tarih_saat_utc"]).replace("Z", "+00:00"))
                if dt_utc.tzinfo is None:
                    dt_utc = dt_utc.replace(tzinfo=ZoneInfo("UTC"))
                dt_tr = dt_utc.astimezone(TR_TZ)
                if dt_tr <= now_tr + timedelta(minutes=2) and (now_tr - dt_tr) <= timedelta(hours=3):
                    should_probe_live = True
            except ValueError:
                pass

        if not should_probe_live:
            continue

        live_payload = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/live", headers)
        live_obj = _unwrap_dict(live_payload)
        if not live_obj:
            continue

        if live_obj.get("live") is False and not live_obj.get("status"):
            continue

        live_status = str(live_obj.get("status") or "").upper()
        if live_status:
            m["durum_kod"] = live_status
            m["durum"] = STATUS_MAP.get(live_status, live_status)
        elif live_obj.get("live") is True:
            m["durum_kod"] = "LIVE"
            m["durum"] = "Canli"

        ev_s, dep_s, iy_ev_s, iy_dep_s = _extract_scores(live_obj)
        skor = m.get("skor") or {}
        if ev_s is not None:
            skor["ev"] = ev_s
        if dep_s is not None:
            skor["deplasman"] = dep_s
        if iy_ev_s is not None:
            skor["iy_ev"] = iy_ev_s
        if iy_dep_s is not None:
            skor["iy_deplasman"] = iy_dep_s
        m["skor"] = skor

        if skor.get("ev") is not None and skor.get("deplasman") is not None:
            m["skor_yazi"] = f"{skor['ev']} - {skor['deplasman']}"
        if skor.get("iy_ev") is not None and skor.get("iy_deplasman") is not None:
            m["iy_skor_yaz"] = f"{skor['iy_ev']} - {skor['iy_deplasman']}"

        minute_val = live_obj.get("minute") or live_obj.get("clock") or live_obj.get("elapsed")
        if minute_val is not None and m.get("durum") == "Canli":
            m["durum"] = f"Canli ({minute_val}')"

        detay = m.get("detay") if isinstance(m.get("detay"), dict) else {}
        for k_h in ("xg_home", "home_xg", "xg_ev"):
            if live_obj.get(k_h) is not None and detay.get("xg_ev") is None:
                detay["xg_ev"] = live_obj.get(k_h)
        for k_a in ("xg_away", "away_xg", "xg_dep"):
            if live_obj.get(k_a) is not None and detay.get("xg_dep") is None:
                detay["xg_dep"] = live_obj.get(k_a)
        m["detay"] = detay


def _extract_xg_from_shots(shots_payload):
    items = _unwrap_list(shots_payload)
    if not items:
        return None, None, None, None

    xg_h = 0.0
    xg_a = 0.0
    xgot_h = 0.0
    xgot_a = 0.0
    found_xg = False

    for sh in items:
        if not isinstance(sh, dict):
            continue
        side = str(sh.get("side") or sh.get("team_side") or sh.get("location") or sh.get("team") or "").lower()
        is_home = side in ("home", "ev", "1", "home_team")
        is_away = side in ("away", "dep", "2", "away_team")
        if not is_home and not is_away:
            continue

        val_xg = sh.get("xg") if sh.get("xg") is not None else sh.get("expected_goals")
        val_xgot = sh.get("xgot") if sh.get("xgot") is not None else sh.get("expected_goals_on_target")

        try:
            if val_xg is not None:
                found_xg = True
                if is_home:
                    xg_h += float(val_xg)
                else:
                    xg_a += float(val_xg)
            if val_xgot is not None:
                if is_home:
                    xgot_h += float(val_xgot)
                else:
                    xgot_a += float(val_xgot)
        except (TypeError, ValueError):
            continue

    if not found_xg:
        return None, None, None, None
    return round(xg_h, 2), round(xg_a, 2), round(xgot_h, 2), round(xgot_a, 2)


def _extract_events_summary(events_payload):
    items = _unwrap_list(events_payload)
    if not items:
        return None, []

    goal_minutes = []
    for ev in items:
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or ev.get("event_type") or "").lower()
        if "goal" in etype or "gol" in etype:
            minute = ev.get("minute") or ev.get("time") or ev.get("elapsed")
            side = ev.get("side") or ev.get("team") or ""
            goal_minutes.append({"dakika": minute, "taraf": side, "tur": etype})

    return len(items), goal_minutes


def _normalize_structured_payload(payload):
    if payload is None:
        return None
    if isinstance(payload, dict):
        return _unwrap_dict(payload)
    if isinstance(payload, list):
        return payload
    return None


def enrich_finished_match_details(matches, headers):
    if not PITCHAPI_KEY or not matches:
        return

    for m in matches:
        code = str(m.get("durum_kod") or "").upper()
        mid = m.get("id")
        if code not in DONE_MATCH_CODES or not mid:
            continue

        stats_data = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/stats", headers)
        shots_data = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/shots", headers)
        events_data = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/events", headers)

        xg_h, xg_a, xgot_h, xgot_a = _extract_xg_from_shots(shots_data)
        ev_count, goal_minutes = _extract_events_summary(events_data)

        detay = m.get("detay") if isinstance(m.get("detay"), dict) else {}
        if xg_h is not None:
            detay["xg_ev"] = xg_h
        if xg_a is not None:
            detay["xg_dep"] = xg_a
        if xgot_h is not None:
            detay["xgot_ev"] = xgot_h
        if xgot_a is not None:
            detay["xgot_dep"] = xgot_a
        if stats_data is not None:
            detay["istatistik_ozet"] = _unwrap_dict(stats_data) if isinstance(stats_data, dict) else _unwrap_list(stats_data)
        if ev_count is not None:
            detay["olay_sayisi"] = ev_count
            detay["gol_dakikalari"] = goal_minutes

        m["detay"] = detay


def enrich_extra_match_endpoints(matches, headers):
    if not PITCHAPI_KEY or not matches:
        return

    for m in matches:
        mid = m.get("id")
        if not mid:
            continue

        code = str(m.get("durum_kod") or "").upper()
        detay = m.get("detay") if isinstance(m.get("detay"), dict) else {}

        # 1. Kadrolar (/matches/{id}/lineups)
        if detay.get("kadrolar") is None:
            raw_lineups = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/lineups", headers)
            norm_lineups = _normalize_structured_payload(raw_lineups)
            if norm_lineups:
                detay["kadrolar"] = norm_lineups

        # 2. İkili Rekabet / H2H (/matches/{id}/h2h)
        if detay.get("h2h") is None:
            raw_h2h = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/h2h", headers)
            norm_h2h = _normalize_structured_payload(raw_h2h)
            if norm_h2h:
                detay["h2h"] = norm_h2h

        # 3. Canlı veya bitmiş maçlarda Oyuncu İstatistikleri ve Momentum
        if code in LIVE_CODES or code in DONE_MATCH_CODES:
            if detay.get("oyuncular") is None:
                raw_players = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/players", headers)
                norm_players = _normalize_structured_payload(raw_players)
                if norm_players:
                    detay["oyuncular"] = norm_players

            if detay.get("momentum") is None:
                raw_momentum = _safe_get_json(f"{PITCHAPI_BASE_URL}/matches/{mid}/momentum", headers)
                norm_momentum = _normalize_structured_payload(raw_momentum)
                if norm_momentum:
                    detay["momentum"] = norm_momentum

        m["detay"] = detay


def _compute_team_stats_from_league_matches(league_matches):
    team_records = {}

    for item in league_matches:
        if not isinstance(item, dict):
            continue
        st = str(item.get("status") or "").upper()
        if st not in DONE_MATCH_CODES:
            continue

        utc_str = item.get("time_utc") or item.get("utcDate") or item.get("date") or ""
        home_raw = item.get("home_team") or item.get("homeTeam") or item.get("home") or {}
        away_raw = item.get("away_team") or item.get("awayTeam") or item.get("away") or {}

        ev_id, ev_name, _, _ = _extract_name_and_id(home_raw, "home_team_name", item)
        dep_id, dep_name, _, _ = _extract_name_and_id(away_raw, "away_team_name", item)
        ev_h, dep_a, _, _ = _extract_scores(item)

        if ev_h is None or dep_a is None:
            continue

        try:
            gh = int(ev_h)
            ga = int(dep_a)
        except (TypeError, ValueError):
            continue

        h_key = str(ev_id) if ev_id is not None else str(ev_name or "").strip().lower()
        a_key = str(dep_id) if dep_id is not None else str(dep_name or "").strip().lower()

        if h_key:
            team_records.setdefault(h_key, []).append({
                "date": str(utc_str),
                "gf": gh,
                "ga": ga,
                "res": "G" if gh > ga else ("B" if gh == ga else "M"),
            })
        if a_key:
            team_records.setdefault(a_key, []).append({
                "date": str(utc_str),
                "gf": ga,
                "ga": gh,
                "res": "G" if ga > gh else ("B" if ga == gh else "M"),
            })

    summary = {}
    for t_key, recs in team_records.items():
        recs.sort(key=lambda r: r["date"])
        played = len(recs)
        if played == 0:
            continue
        tot_gf = sum(r["gf"] for r in recs)
        tot_ga = sum(r["ga"] for r in recs)
        last5 = recs[-5:]
        pts = sum(3 if r["res"] == "G" else (1 if r["res"] == "B" else 0) for r in recs)
        summary[t_key] = {
            "oynanan": played,
            "atilan": tot_gf,
            "yenilen": tot_ga,
            "atilan_ort": round(tot_gf / played, 2),
            "yenilen_ort": round(tot_ga / played, 2),
            "puan": pts,
            "form_son5": "".join(r["res"] for r in last5),
        }
    return summary


def enrich_team_stats_from_leagues(matches, headers, now_tr):
    if not PITCHAPI_KEY or not matches:
        return

    league_ids = []
    seen_ligs = set()
    for m in matches:
        lid = m.get("lig_id")
        if lid is not None and str(lid) not in seen_ligs:
            seen_ligs.add(str(lid))
            league_ids.append(lid)

    season_str = get_season_str(now_tr)
    league_stats_map = {}

    for lid in league_ids:
        payload = _safe_get_json(
            f"{PITCHAPI_BASE_URL}/leagues/{lid}/matches",
            headers,
            params={"season": season_str},
        )
        if payload is None:
            payload = _safe_get_json(f"{PITCHAPI_BASE_URL}/leagues/{lid}/matches", headers)
        l_matches = _unwrap_list(payload)
        if l_matches:
            league_stats_map[str(lid)] = _compute_team_stats_from_league_matches(l_matches)

    for m in matches:
        lid_str = str(m.get("lig_id") or "")
        t_map = league_stats_map.get(lid_str)
        if not t_map:
            continue

        h_key = str(m.get("ev_id")) if m.get("ev_id") is not None else str(m.get("ev_sahibi") or "").strip().lower()
        a_key = str(m.get("dep_id")) if m.get("dep_id") is not None else str(m.get("deplasman") or "").strip().lower()

        if h_key and h_key in t_map and not m.get("ev_istatistik"):
            m["ev_istatistik"] = t_map[h_key]
        if a_key and a_key in t_map and not m.get("dep_istatistik"):
            m["dep_istatistik"] = t_map[a_key]


def fetch_matches_for_date(date_str, headers):
    url = f"{PITCHAPI_BASE_URL}/date/{date_str}"
    resp = requests.get(url, headers=headers, params={"status": "all"}, timeout=20)
    if resp.status_code != 200:
        print(f"PitchAPI HTTP {resp.status_code} ({date_str}): {resp.text[:300]}")
    resp.raise_for_status()
    payload = resp.json()
    return _unwrap_list(payload)


def fetch_matches(target_date_str, prev_date_str, now_tr):
    if not PITCHAPI_KEY:
        print("UYARI: PITCHAPI_KEY ortam degiskeni bulunamadi.")
        return []

    headers = {
        "X-API-KEY": PITCHAPI_KEY,
        "Accept": "application/json",
    }

    all_raw = []
    seen_ids = set()

    for d_str in (prev_date_str, target_date_str):
        try:
            day_matches = fetch_matches_for_date(d_str, headers)
            for item in day_matches:
                if isinstance(item, dict):
                    mid = item.get("id") or item.get("match_id")
                    key = str(mid) if mid is not None else json.dumps(item, sort_keys=True, default=str)
                    if key not in seen_ids:
                        seen_ids.add(key)
                        all_raw.append(item)
        except requests.RequestException as e:
            print(f"PitchAPI baglanti hatasi ({d_str}): {e}")
            return None
        except ValueError as e:
            print(f"PitchAPI JSON parse hatasi ({d_str}): {e}")
            return None

    matches = []
    for raw_m in all_raw:
        item = format_match(raw_m, target_date_str, prev_date_str)
        if item:
            matches.append(item)

    enrich_live_matches(matches, headers, now_tr)
    enrich_team_stats_from_leagues(matches, headers, now_tr)
    enrich_finished_match_details(matches, headers)
    enrich_extra_match_endpoints(matches, headers)

    matches.sort(key=lambda x: (x["tarih_tr"], x["saat_tr"], x["lig_kodu"] or "", x["ev_sahibi"] or ""))
    return matches


def preserve_finished_data(new_matches, existing_matches):
    if not existing_matches:
        return new_matches

    by_id = {}
    for old_m in existing_matches:
        if isinstance(old_m, dict) and old_m.get("id") is not None:
            by_id[str(old_m["id"])] = old_m

    merged = []
    for m in new_matches:
        old_m = by_id.get(str(m.get("id")))
        if not old_m:
            merged.append(m)
            continue

        new_code = str(m.get("durum_kod") or "").upper()
        old_code = str(old_m.get("durum_kod") or "").upper()
        new_skor = m.get("skor") or {}
        old_skor = old_m.get("skor") or {}

        new_has_ft = new_skor.get("ev") is not None and new_skor.get("deplasman") is not None
        old_has_ft = old_skor.get("ev") is not None and old_skor.get("deplasman") is not None

        if old_code in FINISHED_CODES and old_has_ft and new_code not in FINISHED_CODES and not new_has_ft:
            m["durum_kod"] = old_m.get("durum_kod")
            m["durum"] = old_m.get("durum")
            m["skor"] = old_skor
            m["skor_yazi"] = old_m.get("skor_yazi")
            m["iy_skor_yaz"] = old_m.get("iy_skor_yaz")

        if not m.get("hakem") and old_m.get("hakem"):
            m["hakem"] = old_m["hakem"]

        if not m.get("ev_istatistik") and old_m.get("ev_istatistik"):
            m["ev_istatistik"] = old_m["ev_istatistik"]
        if not m.get("dep_istatistik") and old_m.get("dep_istatistik"):
            m["dep_istatistik"] = old_m["dep_istatistik"]

        old_detay = old_m.get("detay") if isinstance(old_m.get("detay"), dict) else {}
        new_detay = m.get("detay") if isinstance(m.get("detay"), dict) else {}
        for k, v in old_detay.items():
            if new_detay.get(k) is None and v is not None:
                new_detay[k] = v
        m["detay"] = new_detay

        merged.append(m)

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
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(matches, f, ensure_ascii=False, indent=2)


def print_match_summary(matches):
    live_count = sum(1 for m in matches if str(m.get("durum") or "").lower().startswith("canli") or str(m.get("durum_kod") or "").upper() in LIVE_CODES)
    print(f"Canli tespit edilen mac sayisi: {live_count}")
    for m in matches:
        ev_stat = m.get("ev_istatistik") or {}
        dep_stat = m.get("dep_istatistik") or {}
        stat_info = ""
        if ev_stat or dep_stat:
            stat_info = f" | Ort: {ev_stat.get('atilan_ort', '-')} - {dep_stat.get('atilan_ort', '-')}"
        print(
            f"[{m['tarih_tr']} {m['saat_tr']}] ({m['lig_kodu'] or '-'}) {m['ev_sahibi']} vs {m['deplasman']} "
            f"| Skor: {m['skor_yazi']} (IY: {m['iy_skor_yaz']}) | Durum: {m['durum']}{stat_info}"
        )


def main():
    target_date_str, prev_date_str, now_tr = get_tr_window()
    print(f"PitchAPI cekimi basladi | Bugun (TR): {target_date_str} | Dun (TR): {prev_date_str}")

    result = fetch_matches(target_date_str, prev_date_str, now_tr)

    if result is None:
        existing = load_existing_matches(OUTPUT_FILE)
        print(f"API hatasi nedeniyle mevcut {OUTPUT_FILE} korundu ({len(existing)} mac).")
        return

    existing_matches = load_existing_matches(OUTPUT_FILE)
    result = preserve_finished_data(result, existing_matches)

    print(f"Pencere icin toplam {len(result)} mac bulundu.")
    if result:
        print_match_summary(result)
        save_matches(OUTPUT_FILE, result)
        print(f"{OUTPUT_FILE} guncellendi ({len(result)} mac).")
    else:
        if existing_matches:
            save_matches(OUTPUT_FILE, existing_matches)
            print(f"Yeni mac 0 geldi; mevcut {OUTPUT_FILE} korundu.")
        else:
            save_matches(OUTPUT_FILE, [])
            print(f"Mac yok; {OUTPUT_FILE} bos liste [] olarak kaydedildi.")


if __name__ == "__main__":
    main()
