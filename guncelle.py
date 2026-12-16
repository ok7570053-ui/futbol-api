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
    "1H": "Canli",
    "2H": "Canli",
    "PAUSED": "Devre Arasi",
    "HT": "Devre Arasi",
    "FINISHED": "Bitti",
    "PLAYED": "Bitti",
    "FT": "Bitti",
    "ENDED": "Bitti",
    "POSTPONED": "Ertelendi",
    "SUSPENDED": "Askida",
    "CANCELLED": "Iptal",
}

FINISHED_CODES = {"FINISHED", "PLAYED", "FT", "ENDED", "AWARDED", "CANCELLED", "POSTPONED", "SUSPENDED"}


def get_tr_window():
    now_tr = datetime.now(TR_TZ)
    start_tr = now_tr.replace(hour=0, minute=0, second=0, microsecond=0)

    target_date_str = start_tr.strftime("%Y-%m-%d")
    prev_date_str = (start_tr - timedelta(days=1)).strftime("%Y-%m-%d")
    return target_date_str, prev_date_str


def should_include_match(dt_tr, target_date_str, prev_date_str):
    match_date_str = dt_tr.strftime("%Y-%m-%d")
    return match_date_str in (target_date_str, prev_date_str)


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

    score = m.get("score") if isinstance(m.get("score"), dict) else {}
    full_time = score.get("fullTime") if isinstance(score.get("fullTime"), dict) else {}
    half_time = score.get("halfTime") if isinstance(score.get("halfTime"), dict) else {}

    ev_skor = m.get("score_home") if m.get("score_home") is not None else full_time.get("home")
    dep_skor = m.get("score_away") if m.get("score_away") is not None else full_time.get("away")
    iy_ev_skor = m.get("ht_score_home") if m.get("ht_score_home") is not None else half_time.get("home")
    iy_dep_skor = m.get("ht_score_away") if m.get("ht_score_away") is not None else half_time.get("away")

    status_raw = str(m.get("status") or "").upper()
    skor_yazi = f"{ev_skor} - {dep_skor}" if ev_skor is not None and dep_skor is not None else " - "
    iy_skor_yazi = f"{iy_ev_skor} - {iy_dep_skor}" if iy_ev_skor is not None and iy_dep_skor is not None else " - "

    return {
        "id": m.get("id") or m.get("match_id"),
        "kaynak": "pitchapi",
        "lig_kodu": lig_kodu,
        "lig": comp_name or lig_kodu,
        "tarih_tr": match_date_tr,
        "saat_tr": dt_tr.strftime("%H:%M"),
        "tarih_saat_utc": str(utc_str),
        "durum_kod": status_raw,
        "durum": STATUS_MAP.get(status_raw, status_raw),
        "ev_id": ev_id,
        "dep_id": dep_id,
        "ev_sahibi": ev_sahibi,
        "deplasman": deplasman,
        "ev_logo": ev_logo or m.get("home_logo"),
        "dep_logo": dep_logo or m.get("away_logo"),
        "hakem": m.get("referee"),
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
    }


def fetch_matches_for_date(date_str, headers):
    url = f"{PITCHAPI_BASE_URL}/date/{date_str}"
    resp = requests.get(url, headers=headers, params={"status": "all"}, timeout=20)
    if resp.status_code != 200:
        print(f"PitchAPI HTTP {resp.status_code} ({date_str}): {resp.text[:300]}")
    resp.raise_for_status()
    payload = resp.json()

    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        raw_matches = payload["data"].get("matches") or []
    elif isinstance(payload, dict) and isinstance(payload.get("data"), list):
        raw_matches = payload["data"]
    elif isinstance(payload, dict) and isinstance(payload.get("matches"), list):
        raw_matches = payload["matches"]
    elif isinstance(payload, list):
        raw_matches = payload
    else:
        raw_matches = []

    return raw_matches


def fetch_matches(target_date_str, prev_date_str):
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
    for m in matches:
        print(
            f"[{m['tarih_tr']} {m['saat_tr']}] ({m['lig_kodu'] or '-'}) {m['ev_sahibi']} vs {m['deplasman']} "
            f"| Skor: {m['skor_yazi']} (IY: {m['iy_skor_yaz']}) | Durum: {m['durum']}"
        )


def main():
    target_date_str, prev_date_str = get_tr_window()
    print(f"PitchAPI cekimi basladi | Bugun (TR): {target_date_str} | Dun (TR): {prev_date_str}")

    result = fetch_matches(target_date_str, prev_date_str)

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
