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

# Daftar liga Eropa sesuai klub pada daftar terbaru
LEAGUES = {
    "ned.1": "Eredivisie",
    "ned.2": "Eerste Divisie",
    "esp.1": "LaLiga",
    "ita.1": "Serie A",
    "ger.1": "Bundesliga",
    "fra.1": "Ligue 1",
    "eng.2": "Championship",
}

# Mapping kata kunci nama klub -> daftar pemain Indonesia
TRACKED_CLUBS = {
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

def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    no_accent = "".join(c for c in nfkd if not unicodedata.combining(c))
    return no_accent.lower().replace(".", "").strip()

def format_wib(iso_timestamp: str) -> tuple[str, int]:
    dt_utc = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
    dt_wib = dt_utc.astimezone(WIB)
    hari = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"][dt_wib.weekday()]
    bulan = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Ags", "Sep", "Okt", "Nov", "Des"][dt_wib.month - 1]
    return f"{hari}, {dt_wib.day} {bulan} • {dt_wib.strftime('%H:%M')} WIB", int(dt_utc.timestamp())

def find_indo_players(team_name: str) -> list[str]:
    clean_name = normalize_text(team_name)
    for keyword, players in TRACKED_CLUBS.items():
        if re.search(rf"\b{re.escape(keyword)}\b", clean_name):
            return players
    return []

def safe_color(hex_val: str | None, fallback: str = "#1e293b") -> str:
    if not hex_val or hex_val.lower() in {"ffffff", "fff", "f8f9fa"}:
        return fallback
    return f"#{hex_val.lstrip('#')}"

def fetch_league_day(task: tuple[str, str, str]) -> list[tuple[str, str, dict]]:
    league_code, league_label, date_str = task
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league_code}/scoreboard"
    try:
        resp = requests.get(url, headers=HEADERS, params={"dates": date_str}, timeout=12)
        if resp.status_code != 200:
            return []
        events = resp.json().get("events", [])
        return [(league_code, league_label, ev) for ev in events]
    except Exception:
        return []

def fetch_match_details(league_code: str, event_id: str, home_id: str, away_id: str, indo_players: list[dict]) -> dict:
    """Mengambil timeline gol/kartu, statistik tim, dan susunan pemain dari ESPN summary API."""
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league_code}/summary"
    details_out = {
        "venue": "",
        "events": [],
        "stats": [],
        "lineups": {"home": [], "away": []}
    }
    try:
        resp = requests.get(url, headers=HEADERS, params={"event": event_id}, timeout=12)
        if resp.status_code != 200:
            return details_out
        data = resp.json()
    except Exception:
        return details_out

    # 1. Stadion / Venue
    venue_info = data.get("gameInfo", {}).get("venue", {})
    if venue_info.get("fullName"):
        city = venue_info.get("address", {}).get("city", "")
        details_out["venue"] = f"{venue_info['fullName']}{', ' + city if city else ''}"

    # 2. Key Events (Gol, Kartu Merah, Kartu Kuning, Pergantian)
    key_events = data.get("keyEvents", []) or data.get("header", {}).get("competitions", [{}])[0].get("details", [])
    for kev in key_events:
        ev_type = kev.get("type", {}).get("text", "")
        clock = kev.get("clock", {}).get("displayValue", "")
        team_id = str(kev.get("team", {}).get("id", ""))
        side = "home" if team_id == home_id else ("away" if team_id == away_id else "")
        athletes = [a.get("displayName", "") for a in kev.get("athletesInvolved", []) if a.get("displayName")]
        player_str = athletes[0] if athletes else ""

        lower_type = ev_type.lower()
        if "goal" in lower_type or "penalty - scored" in lower_type:
            kind = "goal"
        elif "red card" in lower_type:
            kind = "red_card"
        elif "yellow card" in lower_type:
            kind = "yellow_card"
        elif "substitution" in lower_type:
            kind = "sub"
            if len(athletes) >= 2:
                player_str = f"{athletes[0]} ⇄ {athletes[1]}"
        else:
            continue

        details_out["events"].append({
            "kind": kind,
            "minute": clock,
            "player": player_str,
            "side": side,
            "label": ev_type
        })

    # 3. Statistik Tim (Penguasaan Bola, Tembakan, On Target, dll.)
    box_teams = data.get("boxscore", {}).get("teams", [])
    if len(box_teams) == 2:
        home_stats = {s["name"]: s["displayValue"] for s in box_teams[0].get("statistics", [])}
        away_stats = {s["name"]: s["displayValue"] for s in box_teams[1].get("statistics", [])}
        if str(box_teams[0].get("team", {}).get("id")) != home_id:
            home_stats, away_stats = away_stats, home_stats

        stat_map = [
            ("possessionPct", "Penguasaan Bola", True),
            ("totalShots", "Total Tembakan", False),
            ("shotsOnTarget", "Tembakan ke Gawang", False),
            ("wonCorners", "Tendangan Sudut", False),
            ("foulsCommitted", "Pelanggaran", False),
            ("yellowCards", "Kartu Kuning", False),
        ]
        for key, label, is_pct in stat_map:
            if key in home_stats and key in away_stats:
                details_out["stats"].append({
                    "label": label,
                    "home": home_stats[key] + ("%" if is_pct and "%" not in home_stats[key] else ""),
                    "away": away_stats[key] + ("%" if is_pct and "%" not in away_stats[key] else ""),
                })

    # 4. Susunan Pemain (Lineups) & Deteksi Akurat Status Pemain Indonesia
    rosters = data.get("rosters", [])
    team_roster_released = {"home": False, "away": False}
    found_indo_names = set()

    # Kumpulkan nama pemain yang masuk sebagai pengganti dari timeline (cadangan jika field subbedIn kosong)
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
                if p_obj.get("side") != side:
                    continue
                # Cocokkan nama belakang (misal: "idzes", "tjoe-a-on", "paes")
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
                "is_indo": is_indo
            })

    # Jika roster resmi klub sudah keluar tapi pemain tidak terdaftar -> Tidak Masuk Skuad
    for p_obj in indo_players:
        side = p_obj.get("side", "")
        if team_roster_released.get(side) and p_obj["name"] not in found_indo_names:
            p_obj["status"] = "Tidak Masuk Skuad"

    return details_out

def fetch_all():
    now_wib = datetime.now(WIB)
    dates = [(now_wib + timedelta(days=offset)).strftime("%Y%m%d") for offset in range(-3, 8)]
    tasks = [(code, label, d) for code, label in LEAGUES.items() for d in dates]

    seen_matches = {}

    with ThreadPoolExecutor(max_workers=10) as executor:
        for results in executor.map(fetch_league_day, tasks):
            for league_code, league_label, ev in results:
                ev_id = str(ev["id"])
                if ev_id in seen_matches:
                    continue

                comp = ev["competitions"][0]
                competitors = comp["competitors"]
                home = next(c for c in competitors if c["homeAway"] == "home")
                away = next(c for c in competitors if c["homeAway"] == "away")

                home_full = home["team"]["displayName"]
                away_full = away["team"]["displayName"]
                home_name = home["team"].get("shortDisplayName") or home_full
                away_name = away["team"].get("shortDisplayName") or away_full

                home_players = find_indo_players(home_full)
                away_players = find_indo_players(away_full)

                if not home_players and not away_players:
                    continue

                indo_players = []
                for p in home_players:
                    indo_players.append({"name": p, "club": home_name, "side": "home", "status": "Belum Rilis"})
                for p in away_players:
                    indo_players.append({"name": p, "club": away_name, "side": "away", "status": "Belum Rilis"})

                state = ev["status"]["type"]["state"]
                if state == "in":
                    status = "LIVE"
                    minute = ev["status"].get("displayClock", "")
                elif state == "post":
                    status = "FINISHED"
                    minute = "FT"
                else:
                    status = "UPCOMING"
                    minute = ""

                kickoff_wib, ts = format_wib(ev["date"])
                home_id = str(home["team"]["id"])
                away_id = str(away["team"]["id"])

                # Ambil rincian pertandingan (gol, statistik, lineup)
                details = fetch_match_details(league_code, ev_id, home_id, away_id, indo_players)

                seen_matches[ev_id] = {
                    "id": ev_id,
                    "league": league_label,
                    "status": status,
                    "minute": minute,
                    "kickoff_wib": kickoff_wib,
                    "timestamp": ts,
                    "home_team": {
                        "name": home_name,
                        "short": home["team"].get("abbreviation", home_name[:3].upper()),
                        "logo": home["team"].get("logo", ""),
                        "color": safe_color(home["team"].get("color"), "#1e293b"),
                        "score": int(home["score"]) if status != "UPCOMING" else None
                    },
                    "away_team": {
                        "name": away_name,
                        "short": away["team"].get("abbreviation", away_name[:3].upper()),
                        "logo": away["team"].get("logo", ""),
                        "color": safe_color(away["team"].get("color"), "#334155"),
                        "score": int(away["score"]) if status != "UPCOMING" else None
                    },
                    "indo_players": indo_players,
                    "details": details
                }

    priority = {"LIVE": 0, "UPCOMING": 1, "FINISHED": 2}
    all_matches = sorted(
        seen_matches.values(),
        key=lambda x: (priority[x["status"]], x["timestamp"] if x["status"] != "FINISHED" else -x["timestamp"])
    )

    os.makedirs("data", exist_ok=True)
    output = {
        "updated_at": now_wib.strftime("%d %b %Y, %H:%M WIB"),
        "matches": all_matches
    }
    with open("data/matches.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Berhasil menyimpan {len(all_matches)} pertandingan lengkap dengan rincian ke data/matches.json")

if __name__ == "__main__":
    fetch_all()
