import os
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

FD_API_KEY = os.environ.get("FOOTBALL_DATA_KEY", "").strip()
FD_BASE_URL = "https://api.football-data.org/v4"
OUTPUT_FILE = "maclar.json"
TR_TZ = ZoneInfo("Europe/Istanbul")

# Football-Data.org ucretsiz planinda acik olan temel yarismalar
FD_COMPETITIONS = [
    "PL",   # Premier League
    "PD",   # LaLiga
    "BL1",  # Bundesliga
    "SA",   # Serie A
    "FL1",  # Ligue 1
    "DED",  # Eredivisie
    "PPL",  # Primeira Liga
    "ELC",  # Championship
    "BSA",  # Brasileiro Serie A
    "CL",   # UEFA Champions League
]

STATUS_MAP = {
    "SCHEDULED": "Baslamadi",
    "TIMED": "Baslamadi",
    "IN_PLAY": "Canli",
    "PAUSED": "Devre Arasi",
    "FINISHED": "Bitti",
    "POSTPONED": "Ertelendi",
    "SUSPENDED": "Askida",
    "CANCELLED": "Iptal",
}


def get_tr_window():
    now_tr = datetime.now(TR_TZ)
    start_tr = now_tr.replace(hour=0, minute=0, second=0, microsecond=0)
    end_tr = start_tr + timedelta(days=1) - timedelta(seconds=1)

    date_from = (start_tr - timedelta(days=2)).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d")
    date_to = (end_tr + timedelta(days=1)).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d")

    target_date_str = start_tr.strftime("%Y-%m-%d")
    prev_date_str = (start_tr - timedelta(days=1)).strftime("%Y-%m-%d")
    return target_date_str, prev_date_str, date_from, date_to


def should_include_match(dt_tr, target_date_str, prev_date_str):
    match_date_str = dt_tr.strftime("%Y-%m-%d")
    return match_date_str in (target_date_str, prev_date_str)


def extract_referee(m):
    referees = m.get("referees")
    if not isinstance(referees, list) or not referees:
        return None
    for ref in referees:
        if isinstance(ref, dict) and ref.get("name"):
            return ref.get("name")
    return None


def format_match(m, target_date_str, prev_date_str):
    utc_str = m.get("utcDate")
    if not utc_str:
        return None

    try:
        dt_utc = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
    except ValueError:
        return None

    dt_tr = dt_utc.astimezone(TR_TZ)
    if not should_include_match(dt_tr, target_date_str, prev_date_str):
        return None

    match_date_tr = dt_tr.strftime("%Y-%m-%d")
    comp = m.get("competition", {}) or {}
    home = m.get("homeTeam", {}) or {}
    away = m.get("awayTeam", {}) or {}
    score = m.get("score", {}) or {}
    full_time = score.get("fullTime", {}) or {}
    half_time = score.get("halfTime", {}) or {}

    ev_skor = full_time.get("home")
    dep_skor = full_time.get("away")
    iy_ev_skor = half_time.get("home")
    iy_dep_skor = half_time.get("away")
    status_raw = m.get("status", "")

    if ev_skor is not None and dep_skor is not None:
        skor_yazi = f"{ev_skor} - {dep_skor}"
    else:
        skor_yazi = " - "

    if iy_ev_skor is not None and iy_dep_skor is not None:
        iy_skor_yazi = f"{iy_ev_skor} - {iy_dep_skor}"
    else:
        iy_skor_yazi = " - "

    return {
        "id": m.get("id"),
        "kaynak": "football-data",
        "lig_kodu": comp.get("code"),
        "lig": comp.get("name"),
        "tarih_tr": match_date_tr,
        "saat_tr": dt_tr.strftime("%H:%M"),
        "tarih_saat_utc": utc_str,
        "durum_kod": status_raw,
        "durum": STATUS_MAP.get(status_raw, status_raw),
        "ev_id": home.get("id"),
        "dep_id": away.get("id"),
        "ev_sahibi": home.get("name"),
        "deplasman": away.get("name"),
        "ev_logo": home.get("crest"),
        "dep_logo": away.get("crest"),
        "hakem": extract_referee(m),
        "skor_yazi": skor_yazi,
        "iy_skor_yazi": iy_skor_yazi,
        "skor": {
            "ev": ev_skor,
            "deplasman": dep_skor,
            "iy_ev": iy_ev_skor,
            "iy_deplasman": iy_dep_skor,
        },
        "ev_istatistik": None,
        "dep_istatistik": None,
        "puan_durumu": None,
    }


def fetch_matches(target_date_str, prev_date_str, date_from, date_to):
    if not FD_API_KEY:
        print("UYARI: FOOTBALL_DATA_KEY ortam degiskeni bulunamadi.")
        return []

    headers = {
        "X-Auth-Token": FD_API_KEY,
        "Accept": "application/json",
    }
    params = {
        "dateFrom": date_from,
        "dateTo": date_to,
        "competitions": ",".join(FD_COMPETITIONS),
    }

    url = f"{FD_BASE_URL}/matches"
    try:
        resp = requests.get(url, headers=headers, params=params, timeout=20)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        print(f"Football-Data API hatasi: {e}")
        return None
    except ValueError as e:
        print(f"Football-Data JSON parse hatasi: {e}")
        return None

    matches = []
    for raw_m in data.get("matches", []):
        item = format_match(raw_m, target_date_str, prev_date_str)
        if item:
            matches.append(item)

    matches.sort(key=lambda x: (x["tarih_tr"], x["saat_tr"], x["lig_kodu"] or "", x["ev_sahibi"] or ""))
    return matches


def parse_competition_standings(comp_code, data):
    comp_info = data.get("competition", {}) or {}
    season_info = data.get("season", {}) or {}
    standings_blocks = data.get("standings", []) or []

    total_table = None
    for block in standings_blocks:
        if isinstance(block, dict) and block.get("type") == "TOTAL":
            total_table = block.get("table", [])
            break

    if not total_table:
        for block in standings_blocks:
            if isinstance(block, dict) and isinstance(block.get("table"), list):
                total_table = block.get("table", [])
                break

    rows = []
    for entry in total_table or []:
        if not isinstance(entry, dict):
            continue
        team = entry.get("team", {}) or {}
        played = int(entry.get("playedGames") or 0)
        won = int(entry.get("won") or 0)
        draw = int(entry.get("draw") or 0)
        lost = int(entry.get("lost") or 0)
        gf = int(entry.get("goalsFor") or 0)
        ga = int(entry.get("goalsAgainst") or 0)
        gd = int(entry.get("goalDifference") if entry.get("goalDifference") is not None else (gf - ga))
        pts = int(entry.get("points") or 0)

        rows.append({
            "sira": entry.get("position"),
            "takim_id": team.get("id"),
            "takim": team.get("name"),
            "kisa_ad": team.get("tla") or team.get("shortName"),
            "logo": team.get("crest"),
            "oynanan": played,
            "galibiyet": won,
            "beraberlik": draw,
            "maglubiyet": lost,
            "atilan": gf,
            "yenilen": ga,
            "averaj": gd,
            "puan": pts,
            "atilan_ort": round(gf / played, 2) if played > 0 else 0.0,
            "yenilen_ort": round(ga / played, 2) if played > 0 else 0.0,
        })

    return {
        "lig_kodu": comp_info.get("code") or comp_code,
        "lig": comp_info.get("name") or comp_code,
        "sezon_baslangic": season_info.get("startDate"),
        "sezon_bitis": season_info.get("endDate"),
        "siralama": rows,
    }


def fetch_standings_for_competitions(comp_codes):
    if not FD_API_KEY or not comp_codes:
        return {}

    headers = {
        "X-Auth-Token": FD_API_KEY,
        "Accept": "application/json",
    }

    standings_by_code = {}
    unique_codes = [c for c in dict.fromkeys(comp_codes) if c]

    for code in unique_codes:
        url = f"{FD_BASE_URL}/competitions/{code}/standings"
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            if resp.status_code == 429:
                time.sleep(2.0)
                resp = requests.get(url, headers=headers, timeout=20)
            resp.raise_for_status()
            data = resp.json()
            parsed = parse_competition_standings(code, data)
            if parsed["siralama"]:
                standings_by_code[code] = parsed
                print(f"Puan durumu cekildi: {code} ({len(parsed['siralama'])} takim)")
            else:
                print(f"UYARI: {code} icin bos puan durumu dondu.")
        except requests.RequestException as e:
            print(f"Puan durumu API hatasi ({code}): {e}")
        except ValueError as e:
            print(f"Puan durumu JSON hatasi ({code}): {e}")

    return standings_by_code


def normalize_team_key(name):
    return "".join(ch for ch in str(name or "").lower().strip() if ch.isalnum())


def enrich_matches_with_standings(matches, standings_by_code):
    if not matches or not standings_by_code:
        return

    lookup_by_comp = {}
    for code, comp_data in standings_by_code.items():
        by_id = {}
        by_name = {}
        for row in comp_data.get("siralama", []):
            stat_obj = {
                "sira": row["sira"],
                "oynanan": row["oynanan"],
                "galibiyet": row["galibiyet"],
                "beraberlik": row["beraberlik"],
                "maglubiyet": row["maglubiyet"],
                "atilan": row["atilan"],
                "yenilen": row["yenilen"],
                "averaj": row["averaj"],
                "puan": row["puan"],
                "atilan_ort": row["atilan_ort"],
                "yenilen_ort": row["yenilen_ort"],
            }
            if row.get("takim_id") is not None:
                by_id[row["takim_id"]] = stat_obj
            norm = normalize_team_key(row.get("takim"))
            if norm:
                by_name[norm] = stat_obj
        lookup_by_comp[code] = (by_id, by_name)

    for m in matches:
        code = m.get("lig_kodu")
        if code not in lookup_by_comp:
            continue

        m["puan_durumu"] = standings_by_code[code].get("siralama", [])
        by_id, by_name = lookup_by_comp[code]

        ev_stat = by_id.get(m.get("ev_id")) or by_name.get(normalize_team_key(m.get("ev_sahibi")))
        dep_stat = by_id.get(m.get("dep_id")) or by_name.get(normalize_team_key(m.get("deplasman")))

        if ev_stat:
            m["ev_istatistik"] = ev_stat
        if dep_stat:
            m["dep_istatistik"] = dep_stat

    # Maci olmayan liglerin puan durumlarini da ilk maca gomerek maclar.json icinde tasimak
    matches[0]["tum_puan_durumlari"] = standings_by_code


def extract_standings_map_from_matches(matches):
    extracted = {}
    for m in matches or []:
        if not isinstance(m, dict):
            continue
        all_tables = m.get("tum_puan_durumlari")
        if isinstance(all_tables, dict):
            for code, st_data in all_tables.items():
                if code and isinstance(st_data, dict) and isinstance(st_data.get("siralama"), list) and st_data["siralama"]:
                    extracted[code] = st_data

        code = m.get("lig_kodu")
        table = m.get("puan_durumu")
        if code and isinstance(table, list) and len(table) > 0 and code not in extracted:
            extracted[code] = {
                "lig_kodu": code,
                "lig": m.get("lig") or code,
                "siralama": table,
            }
    return extracted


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
        ev_s = (m.get("ev_istatistik") or {}).get("sira")
        dep_s = (m.get("dep_istatistik") or {}).get("sira")
        sira_txt = f" [Sira: {ev_s or '-'} vs {dep_s or '-'}]" if (ev_s or dep_s) else ""
        print(
            f"[{m['tarih_tr']} {m['saat_tr']}] ({m['lig_kodu']}) {m['ev_sahibi']} vs {m['deplasman']}{sira_txt} "
            f"| Skor: {m['skor_yazi']} (IY: {m['iy_skor_yazi']}) | Hakem: {m['hakem'] or '-'} | Durum: {m['durum']}"
        )


def main():
    target_date_str, prev_date_str, date_from, date_to = get_tr_window()
    print(f"Football-Data cekimi basladi | Bugun (TR): {target_date_str} | Dun (TR): {prev_date_str} (Tum maclar)")

    result = fetch_matches(target_date_str, prev_date_str, date_from, date_to)

    if result is None:
        existing = load_existing_matches(OUTPUT_FILE)
        print(f"API hatasi nedeniyle mevcut {OUTPUT_FILE} korundu ({len(existing)} mac).")
        return

    existing_matches = load_existing_matches(OUTPUT_FILE)
    existing_standings = extract_standings_map_from_matches(existing_matches)

    # Maci olsun olmasin tum liglerin puan durumunu cek
    fetched_standings = fetch_standings_for_competitions(FD_COMPETITIONS)

    merged_standings = dict(existing_standings)
    for code, st_data in fetched_standings.items():
        merged_standings[code] = st_data

    print(f"Pencere icin toplam {len(result)} mac bulundu.")
    if result:
        enrich_matches_with_standings(result, merged_standings)
        print_match_summary(result)
        save_matches(OUTPUT_FILE, result)
        print(f"{OUTPUT_FILE} guncellendi ({len(result)} mac, {len(merged_standings)} lig puan durumu).")
    else:
        if existing_matches:
            enrich_matches_with_standings(existing_matches, merged_standings)
            save_matches(OUTPUT_FILE, existing_matches)
            print(f"Yeni mac 0 geldi; mevcut {OUTPUT_FILE} korundu ve puan durumlari guncellendi.")
        else:
            save_matches(OUTPUT_FILE, [])
            print(f"Mac yok; {OUTPUT_FILE} bos liste [] olarak kaydedildi.")


if __name__ == "__main__":
    main()
stat:
            m["ev_istatistik"] = ev_stat
        if dep_stat:
            m["dep_istatistik"] = dep_stat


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


def load_existing_standings(filepath):
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            content = json.load(f)
            if isinstance(content, dict):
                return content
    except Exception as e:
        print(f"Mevcut {filepath} okunamadi: {e}")
    return {}


def save_matches(filepath, matches):
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(matches, f, ensure_ascii=False, indent=2)


def save_standings(filepath, standings_map):
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(standings_map, f, ensure_ascii=False, indent=2)


def print_match_summary(matches):
    for m in matches:
        ev_s = (m.get("ev_istatistik") or {}).get("sira")
        dep_s = (m.get("dep_istatistik") or {}).get("sira")
        sira_txt = f" [Sira: {ev_s or '-'} vs {dep_s or '-'}]" if (ev_s or dep_s) else ""
        print(
            f"[{m['tarih_tr']} {m['saat_tr']}] ({m['lig_kodu']}) {m['ev_sahibi']} vs {m['deplasman']}{sira_txt} "
            f"| Skor: {m['skor_yazi']} (IY: {m['iy_skor_yazi']}) | Hakem: {m['hakem'] or '-'} | Durum: {m['durum']}"
        )


def main():
    target_date_str, prev_date_str, date_from, date_to = get_tr_window()
    print(f"Football-Data cekimi basladi | Bugun (TR): {target_date_str} | Dun (TR): {prev_date_str} (Tum maclar)")

    result = fetch_matches(target_date_str, prev_date_str, date_from, date_to)

    # API hatasi olustuysa mevcut maclar.json kaydini koru
    if result is None:
        existing = load_existing_matches(OUTPUT_FILE)
        print(f"API hatasi nedeniyle mevcut {OUTPUT_FILE} korundu ({len(existing)} mac).")
        return

    existing_standings = load_existing_standings(STANDINGS_FILE)
    active_comp_codes = [m.get("lig_kodu") for m in result if m.get("lig_kodu") in FD_COMPETITIONS]
    fetched_standings = fetch_standings_for_competitions(active_comp_codes)

    merged_standings = dict(existing_standings)
    for code, st_data in fetched_standings.items():
        merged_standings[code] = st_data

    if merged_standings:
        save_standings(STANDINGS_FILE, merged_standings)
        print(f"{STANDINGS_FILE} guncellendi ({len(merged_standings)} lig).")

    enrich_matches_with_standings(result, merged_standings)

    print(f"Pencere icin toplam {len(result)} mac bulundu.")
    if result:
        print_match_summary(result)
        save_matches(OUTPUT_FILE, result)
        print(f"{OUTPUT_FILE} guncellendi ({len(result)} mac).")
    else:
        existing = load_existing_matches(OUTPUT_FILE)
        if existing:
            print(f"Yeni mac 0 geldi; mevcut {OUTPUT_FILE} korundu ({len(existing)} mac).")
        else:
            save_matches(OUTPUT_FILE, [])
            print(f"Mac yok; {OUTPUT_FILE} bos liste [] olarak kaydedildi.")


if __name__ == "__main__":
    main()
