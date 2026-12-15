import os
import re
import json
import unicodedata
import requests
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

# Liga domestik utama tempat klub bernaung
DOMESTIC_LEAGUES = {
    "ned.1": "Eredivisie",
    "ned.2": "Eerste Divisie",
    "esp.1": "LaLiga",
    "ita.1": "Serie A",
    "ger.1": "Bundesliga",
    "fra.1": "Ligue 1",
    "eng.2": "Championship",
}

# Kompetisi tambahan (Piala Domestik & Antarklub Eropa) agar jadwal semusim tidak terpotong limit ESPN
EXTRA_COMPETITIONS = {
    "ned": ["ned.cup", "uefa.champions", "uefa.europa", "uefa.europa.conf"],
    "ita": ["ita.coppa", "uefa.champions", "uefa.europa", "uefa.europa.conf"],
    "ger": ["ger.dfb_pokal", "uefa.champions", "uefa.europa", "uefa.europa.conf"],
    "esp": ["esp.copa_del_rey", "uefa.champions", "uefa.europa", "uefa.europa.conf"],
    "fra": ["fra.coupe_de_france", "uefa.champions", "uefa.europa", "uefa.europa.conf"],
    "eng": ["eng.fa", "eng.league_cup"],
}

# Mapping kata kunci nama klub -> daftar pemain Indonesia / klub pantauan
TRACKED_CLUBS = {
    "como": ["COMO"],
    "ajax": ["Maarten Paes"],
    "sittard": ["Justin Hubner", "Ole Romeny"],
    "willem ii": ["Nathan Tjoe-A-On"],
    "go ahead": ["Dean James"],
    "heerenveen": ["Mees Hilgers"],
    "rayo": ["Emil Audero"],
    "sassuolo": ["Jay Idzes"],
    "monchengladbach": ["Kevin Diks"],
    "gladbach": ["Kevin Diks"],
    "lille": ["Calvin Verdonk"],
    "millwall": ["Elkan Baggott"],
}

WIB = timezone(timedelta(hours=7))
OUTPUT_PATH = os.path.join("data", "matches.json")

HARI_ID = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]
BULAN_ID = ["", "Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    no_accent = "".join(c for c in nfkd if not unicodedata.combining(c))
    return no_accent.lower().replace(".", "").strip()


def find_indo_players(team_name: str) -> list[str]:
    clean_name = normalize_text(team_name)
    if clean_name.startswith("jong "):
        return []
    for keyword, players in TRACKED_CLUBS.items():
        if re.search(rf"\b{re.escape(keyword)}\b", clean_name):
            return players
    return []


def format_wib(iso_str: str) -> tuple[str, int]:
    dt_utc = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    dt_wib = dt_utc.astimezone(WIB)
    hari = HARI_ID[dt_wib.weekday()]
    bulan = BULAN_ID[dt_wib.month]
    label = f"{hari}, {dt_wib.day} {bulan} {dt_wib.year} • {dt_wib.strftime('%H:%M')} WIB"
    return label, int(dt_wib.timestamp())


def load_existing_cache() -> dict:
    if not os.path.exists(OUTPUT_PATH):
        return {}
    try:
        with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {str(m["id"]): m for m in data.get("matches", [])}
    except Exception:
        return {}


def fetch_standings_and_teams() -> tuple[dict, dict]:
    """Mengambil klasemen terkini & daftar ID tim yang dipantau dari liga domestik."""
    ranks = {}
    tracked_teams = {}

    def fetch_league_info(league_code: str):
        local_ranks = {}
        local_teams = {}

        teams_url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league_code}/teams"
        try:
            res = requests.get(teams_url, headers=HEADERS, timeout=15)
            if res.status_code == 200:
                t_data = res.json()
                teams_list = (
                    t_data.get("sports", [{}])[0]
                    .get("leagues", [{}])[0]
                    .get("teams", [])
                )
                for item in teams_list:
                    t = item.get("team", {})
                    tid = str(t.get("id", ""))
                    tname = t.get("displayName", "")
                    if tid and find_indo_players(tname):
                        local_teams[tid] = {"league": league_code, "name": tname}
        except Exception as e:
            print(f"[WARN] Gagal ambil daftar tim {league_code}: {e}")

        standings_url = f"https://site.api.espn.com/apis/v2/sports/soccer/{league_code}/standings"
        try:
            res = requests.get(standings_url, headers=HEADERS, timeout=15)
            if res.status_code == 200:
                s_data = res.json()
                for child in s_data.get("children", []):
                    entries = child.get("standings", {}).get("entries", [])
                    for entry in entries:
                        tid = str(entry.get("team", {}).get("id", ""))
                        for st in entry.get("stats", []):
                            if st.get("name") == "rank" and st.get("value") is not None:
                                local_ranks[tid] = int(st["value"])
                                break
        except Exception as e:
            print(f"[WARN] Gagal ambil klasemen {league_code}: {e}")

        return local_ranks, local_teams

    with ThreadPoolExecutor(max_workers=7) as ex:
        results = list(ex.map(fetch_league_info, DOMESTIC_LEAGUES.keys()))

    for r_map, t_map in results:
        ranks.update(r_map)
        tracked_teams.update(t_map)

    return ranks, tracked_teams


def fetch_team_full_schedule(team_id: str, domestic_league: str) -> list[dict]:
    """Mengambil jadwal lengkap semusim per kompetisi agar tidak terpotong limit default ESPN."""
    events_by_id = {}
    country_prefix = domestic_league.split(".")[0]
    comp_slugs = [domestic_league, "all"] + EXTRA_COMPETITIONS.get(country_prefix, [])

    urls = []
    for slug in comp_slugs:
        urls.append(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{team_id}/schedule?season=2026")
        urls.append(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/teams/{team_id}/schedule?fixture=true")

    for url in urls:
        try:
            res = requests.get(url, headers=HEADERS, timeout=12)
            if res.status_code == 200:
                data = res.json()
                for ev in data.get("events", []):
                    eid = str(ev.get("id", ""))
                    if eid:
                        events_by_id[eid] = ev
        except Exception:
            pass

    return list(events_by_id.values())


def extract_score(comp_entry: dict) -> int | None:
    score_val = comp_entry.get("score")
    if score_val is None:
        return None
    if isinstance(score_val, dict):
        val = score_val.get("value")
        return int(val) if val is not None else None
    try:
        return int(float(str(score_val)))
    except ValueError:
        return None


def fetch_match_details(event_id: str, home_id: str, away_id: str, indo_players: list[dict]) -> dict:
    """Mengambil rincian pertandingan (events, stats, lineups) & status akurat pemain."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/all/summary?event={event_id}"
    details_out = {
        "fetched": True,
        "venue": "",
        "events": [],
        "stats": [],
        "lineups": {"home": [], "away": []},
    }

    try:
        res = requests.get(url, headers=HEADERS, timeout=15)
        if res.status_code != 200:
            details_out["fetched"] = False
            return details_out
        data = res.json()
    except Exception:
        details_out["fetched"] = False
        return details_out

    # 1. Stadion
    game_info = data.get("gameInfo", {})
    venue = game_info.get("venue", {})
    if venue:
        city = venue.get("address", {}).get("city", "")
        vname = venue.get("fullName", "")
        details_out["venue"] = f"{vname}, {city}".strip(", ")

    # 2. Timeline Kejadian
    for ev in data.get("keyEvents", []):
        ev_type = ev.get("type", {}).get("type", "")
        text = ev.get("text", "")
        clock = ev.get("clock", {}).get("displayValue", "")
        team_id = str(ev.get("team", {}).get("id", ""))
        side = "home" if team_id == home_id else ("away" if team_id == away_id else "")
        participants = ev.get("participants", [])
        player_name = participants[0].get("athlete", {}).get("displayName", "") if participants else ""

        kind = "other"
        if "goal" in ev_type or "penalty---scored" in ev_type:
            kind = "goal"
        elif "yellow-card" in ev_type:
            kind = "yellow"
        elif "red-card" in ev_type:
            kind = "red"
        elif "substitution" in ev_type:
            kind = "sub"

        if kind != "other":
            details_out["events"].append({
                "clock": clock,
                "kind": kind,
                "side": side,
                "player": player_name,
                "text": text,
            })

    # 3. Statistik Pertandingan
    boxscore = data.get("boxscore", {})
    teams_stats = boxscore.get("teams", [])
    if len(teams_stats) == 2:
        t0_id = str(teams_stats[0].get("team", {}).get("id", ""))
        home_s = teams_stats[0].get("statistics", []) if t0_id == home_id else teams_stats[1].get("statistics", [])
        away_s = teams_stats[1].get("statistics", []) if t0_id == home_id else teams_stats[0].get("statistics", [])

        away_map = {s.get("name"): s.get("displayValue", "0") for s in away_s}
        stat_labels = {
            "possessionPct": "Penguasaan Bola (%)",
            "totalShots": "Total Tembakan",
            "shotsOnTarget": "Tembakan Tepat Sasaran",
            "foulsCommitted": "Pelanggaran",
            "yellowCards": "Kartu Kuning",
            "redCards": "Kartu Merah",
            "wonCorners": "Tendangan Sudut",
            "offsides": "Offside",
        }
        for s in home_s:
            sname = s.get("name")
            if sname in stat_labels:
                details_out["stats"].append({
                    "label": stat_labels[sname],
                    "home": s.get("displayValue", "0"),
                    "away": away_map.get(sname, "0"),
                })

    # 4. Susunan Pemain & Status Pemain Indonesia
    rosters = data.get("rosters", [])
    team_roster_released = {"home": False, "away": False}
    found_indo_names = set()

    subbed_in_names = " ".join(
        normalize_text(ev["player"]) for ev in details_out["events"] if ev["kind"] == "sub"
    )

    for r in rosters:
        r_team_id = str(r.get("team", {}).get("id", ""))
        side = "home" if r_team_id == home_id else "away"
        roster_entries = r.get("roster", [])

        if len(roster_entries) > 0:
            team_roster_released[side] = True

        for entry in roster_entries:
            athlete = entry.get("athlete", {})
            full_name = athlete.get("displayName", "")
            norm_player = normalize_text(full_name)
            starter = entry.get("starter", False)
            subbed_in = entry.get("subbedIn", False) or (norm_player in subbed_in_names and not starter)
            jersey = entry.get("jersey", "")
            pos = entry.get("position", {}).get("abbreviation", "")

            is_indo = False
            for p_obj in indo_players:
                if p_obj["name"] == "COMO":
                    continue
                if p_obj.get("side") != side:
                    continue
                last_name = normalize_text(p_obj["name"]).split()[-1]
                if last_name in norm_player:
                    is_indo = True
                    found_indo_names.add(p_obj["name"])
                    if starter:
                        p_obj["status"] = "Starter"
                    elif subbed_in:
                        p_obj["status"] = "Masuk Pengganti"
                    else:
                        p_obj["status"] = "Cadangan"

            details_out["lineups"][side].append({
                "name": full_name,
                "jersey": jersey,
                "pos": pos,
                "starter": starter,
                "subbed_in": subbed_in,
                "is_indo": is_indo,
            })

    for p_obj in indo_players:
        if p_obj["name"] == "COMO":
            p_obj["status"] = "Klub"
            continue
        side = p_obj.get("side", "")
        if team_roster_released.get(side) and p_obj["name"] not in found_indo_names:
            p_obj["status"] = "Tidak Masuk Skuad"

    return details_out


def fetch_all():
    now_utc = datetime.now(timezone.utc)
    existing_cache = load_existing_cache()

    print("1. Mengambil klasemen liga domestik & ID klub...")
    ranks_map, tracked_teams = fetch_standings_and_teams()
    print(f"   Ditemukan {len(tracked_teams)} klub pantauan & {len(ranks_map)} data peringkat.")

    print("2. Mengambil jadwal semusim penuh seluruh kompetisi...")
    raw_events = {}
    with ThreadPoolExecutor(max_workers=11) as ex:
        futures = [
            ex.submit(fetch_team_full_schedule, tid, info["league"])
            for tid, info in tracked_teams.items()
        ]
        for fut in futures:
            for ev in fut.result():
                eid = str(ev.get("id", ""))
                if eid:
                    raw_events[eid] = ev

    print(f"   Total {len(raw_events)} pertandingan ditemukan sepanjang musim.")

    domestic_names_norm = {normalize_text(v) for v in DOMESTIC_LEAGUES.values()}
    matches = []
    detail_tasks = []

    for eid, ev in raw_events.items():
        comps = ev.get("competitions", [])
        if not comps:
            continue
        comp = comps[0]
        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_team = home_c.get("team", {})
        away_team = away_c.get("team", {})
        home_id = str(home_team.get("id", ""))
        away_id = str(away_team.get("id", ""))
        home_name = home_team.get("displayName", "")
        away_name = away_team.get("displayName", "")

        home_players = find_indo_players(home_name)
        away_players = find_indo_players(away_name)
        if not home_players and not away_players:
            continue

        league_obj = ev.get("league", {}) or comp.get("league", {})
        season_obj = ev.get("season", {})
        league_slug = league_obj.get("slug") or season_obj.get("slug") or ""
        league_name = (
            DOMESTIC_LEAGUES.get(league_slug)
            or league_obj.get("name")
            or league_obj.get("abbreviation")
            or season_obj.get("displayName")
            or "Kompetisi Eropa"
        )
        is_domestic = (
            league_slug in DOMESTIC_LEAGUES
            or normalize_text(league_name) in domestic_names_norm
        )

        status_obj = comp.get("status", {}).get("type", {})
        state = status_obj.get("state", "pre")
        if state == "in":
            status = "LIVE"
        elif state == "post":
            status = "FINISHED"
        else:
            status = "UPCOMING"

        minute = comp.get("status", {}).get("displayClock", "") if status == "LIVE" else ""
        date_iso = ev.get("date", "")
        kickoff_wib, kickoff_ts = format_wib(date_iso)

        indo_players = []
        for p in home_players:
            init_status = "Klub" if p == "COMO" else "Belum Rilis"
            indo_players.append({"name": p, "club": home_name, "side": "home", "status": init_status})
        for p in away_players:
            init_status = "Klub" if p == "COMO" else "Belum Rilis"
            indo_players.append({"name": p, "club": away_name, "side": "away", "status": init_status})

        match_obj = {
            "id": eid,
            "league": league_name,
            "is_domestic": is_domestic,
            "status": status,
            "minute": minute,
            "kickoff_wib": kickoff_wib,
            "kickoff_ts": kickoff_ts,
            "home_team": {
                "id": home_id,
                "name": home_name,
                "short": home_team.get("abbreviation", home_name[:3].upper()),
                "logo": (home_team.get("logos") or [{}])[0].get("href", ""),
                "score": extract_score(home_c) if status != "UPCOMING" else None,
                "rank": ranks_map.get(home_id) if is_domestic else None,
            },
            "away_team": {
                "id": away_id,
                "name": away_name,
                "short": away_team.get("abbreviation", away_name[:3].upper()),
                "logo": (away_team.get("logos") or [{}])[0].get("href", ""),
                "score": extract_score(away_c) if status != "UPCOMING" else None,
                "rank": ranks_map.get(away_id) if is_domestic else None,
            },
            "indo_players": indo_players,
            "details": {
                "fetched": False,
                "venue": "",
                "events": [],
                "stats": [],
                "lineups": {"home": [], "away": []},
            },
        }

        cached = existing_cache.get(eid)
        dt_match = datetime.fromisoformat(date_iso.replace("Z", "+00:00"))
        hours_diff = (dt_match - now_utc).total_seconds() / 3600.0

        if (
            status == "FINISHED"
            and cached
            and cached.get("status") == "FINISHED"
            and cached.get("details", {}).get("fetched")
            and hours_diff < -72
        ):
            match_obj["indo_players"] = cached.get("indo_players", indo_players)
            match_obj["details"] = cached["details"]
        elif status in ("LIVE", "FINISHED") or (-2 <= hours_diff <= 2):
            detail_tasks.append(match_obj)

        matches.append(match_obj)

    print(f"3. Menarik rincian lineup & statistik untuk {len(detail_tasks)} pertandingan...")
    if detail_tasks:
        with ThreadPoolExecutor(max_workers=10) as ex:
            futures = [
                ex.submit(
                    fetch_match_details,
                    m["id"],
                    m["home_team"]["id"],
                    m["away_team"]["id"],
                    m["indo_players"],
                )
                for m in detail_tasks
            ]
            for m, fut in zip(detail_tasks, futures):
                m["details"] = fut.result()

    matches.sort(key=lambda x: x["kickoff_ts"])

    os.makedirs("data", exist_ok=True)
    payload = {
        "updated_at": datetime.now(WIB).strftime("%d %b %Y, %H:%M WIB"),
        "total_matches": len(matches),
        "matches": matches,
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"Selesai! {len(matches)} pertandingan tersimpan di {OUTPUT_PATH}.")


if __name__ == "__main__":
    fetch_all()
