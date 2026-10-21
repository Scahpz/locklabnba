import base64
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
import traceback
import uuid
import requests
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

logging.basicConfig(level=logging.INFO)

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI(title="LockLab NBA API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Use DATA_DIR env var for persistent storage (Railway volume at /data, or any writable path)
_data_dir = Path(os.environ.get("DATA_DIR", str(Path(__file__).parent)))
_data_dir.mkdir(parents=True, exist_ok=True)

PARLAYS_FILE = _data_dir / "parlays.json"
SETTINGS_FILE = _data_dir / "settings.json"
USERS_FILE    = _data_dir / "users.json"
PROP_HISTORY_FILE = _data_dir / "prop_history.json"

JWT_SECRET = os.environ.get("JWT_SECRET", "locklab-dev-secret-key-2025-nba")


# ── JWT helpers ────────────────────────────────────────────────────────────────
def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s)


def create_token(user_id: str) -> str:
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64url_encode(json.dumps({"sub": user_id, "iat": int(time.time())}).encode())
    msg = f"{header}.{payload}"
    sig = _b64url_encode(hmac.new(JWT_SECRET.encode(), msg.encode(), hashlib.sha256).digest())
    return f"{msg}.{sig}"


def decode_token(token: str) -> Optional[dict]:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header, payload, sig = parts
        msg = f"{header}.{payload}"
        expected = _b64url_encode(hmac.new(JWT_SECRET.encode(), msg.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        return json.loads(_b64url_decode(payload))
    except Exception:
        return None


def get_token_user_id(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload["sub"]


# ── Password helpers ───────────────────────────────────────────────────────────
_PBKDF2_ITERS = 10000  # low enough for Railway's shared CPU (~50ms vs 10s at 260k)

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _PBKDF2_ITERS)
    return f"{salt}${_PBKDF2_ITERS}${h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if len(parts) == 3:
            salt, iters, hashed = parts
            iters = int(iters)
        else:
            # Legacy format stored without iteration count (260k)
            salt, hashed = parts
            iters = 260000
        h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iters)
        return hmac.compare_digest(h.hex(), hashed)
    except Exception:
        return False


# ── User storage ───────────────────────────────────────────────────────────────
def load_users() -> dict:
    if not USERS_FILE.exists():
        return {}
    try:
        return json.loads(USERS_FILE.read_text())
    except Exception:
        return {}


def save_users(users: dict):
    USERS_FILE.write_text(json.dumps(users, indent=2))

NBA_STATS_HEADERS = {
    "Host": "stats.nba.com",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Origin": "https://www.nba.com",
    "Referer": "https://www.nba.com/",
    "x-nba-stats-origin": "statsconsumer",
    "x-nba-stats-token": "true",
    "Pragma": "no-cache",
    "Cache-Control": "no-cache",
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

NBA_LIVE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json",
    "Referer": "https://www.nba.com/",
}

ESPN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Origin": "https://www.espn.com",
    "Referer": "https://www.espn.com/",
}

TEAM_NAME_TO_ABV = {
    "Atlanta Hawks": "ATL", "Boston Celtics": "BOS", "Brooklyn Nets": "BKN",
    "Charlotte Hornets": "CHA", "Chicago Bulls": "CHI", "Cleveland Cavaliers": "CLE",
    "Dallas Mavericks": "DAL", "Denver Nuggets": "DEN", "Detroit Pistons": "DET",
    "Golden State Warriors": "GSW", "Houston Rockets": "HOU", "Indiana Pacers": "IND",
    "Los Angeles Clippers": "LAC", "Los Angeles Lakers": "LAL", "Memphis Grizzlies": "MEM",
    "Miami Heat": "MIA", "Milwaukee Bucks": "MIL", "Minnesota Timberwolves": "MIN",
    "New Orleans Pelicans": "NOP", "New York Knicks": "NYK", "Oklahoma City Thunder": "OKC",
    "Orlando Magic": "ORL", "Philadelphia 76ers": "PHI", "Phoenix Suns": "PHX",
    "Portland Trail Blazers": "POR", "Sacramento Kings": "SAC", "San Antonio Spurs": "SAS",
    "Toronto Raptors": "TOR", "Utah Jazz": "UTA", "Washington Wizards": "WAS",
}

ODDS_MARKET_TO_PROP = {
    "player_points": "points",
    "player_rebounds": "rebounds",
    "player_assists": "assists",
    "player_threes": "3PM",
    "player_points_rebounds_assists": "PRA",
    "player_points_rebounds": "P+R",
    "player_points_assists": "P+A",
    "player_assists_rebounds": "A+R",
    "player_steals": "steals",
    "player_blocks": "blocks",
}

# ── TTL cache ─────────────────────────────────────────────────────────────────
_cache: dict = {}
_redis_client = None

try:
    import redis
    REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    # 2.0s socket timeout keeps it from hanging when Redis is absent
    _redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=2.0)
    _redis_client.ping()
    logging.info("Redis cache connected successfully.")
except Exception as e:
    logging.warning(f"Redis connection failed, falling back to in-memory caching: {e}")
    _redis_client = None

def cache_get(key: str, ttl: int = 3600):
    if _redis_client:
        try:
            val = _redis_client.get(key)
            if val is not None:
                return json.loads(val)
        except Exception as e:
            logging.warning(f"Redis cache_get error for key {key}: {e}")
    
    # Local fallback
    if key in _cache:
        data, ts = _cache[key]
        if datetime.now() - ts < timedelta(seconds=ttl):
            return data
    return None

def cache_set(key: str, data):
    if _redis_client:
        try:
            # TTL in seconds
            _redis_client.setex(key, 3600, json.dumps(data))
            return
        except Exception as e:
            logging.warning(f"Redis cache_set error for key {key}: {e}")
            
    _cache[key] = (data, datetime.now())


# ── settings ──────────────────────────────────────────────────────────────────
def load_settings() -> dict:
    s = {}
    if SETTINGS_FILE.exists():
        try:
            s = json.loads(SETTINGS_FILE.read_text())
        except Exception:
            pass
    # Environment variables override file — used in production (Railway)
    if os.environ.get("ODDS_API_KEY"):
        s["odds_api_key"] = os.environ["ODDS_API_KEY"]
    if os.environ.get("BOOKMAKERS"):
        s["bookmakers"] = os.environ["BOOKMAKERS"]
    return s

def save_settings(s: dict):
    SETTINGS_FILE.write_text(json.dumps(s, indent=2))

@app.get("/api/settings")
async def get_settings():
    return load_settings()

@app.post("/api/settings")
async def update_settings(data: dict):
    s = load_settings()
    s.update(data)
    save_settings(s)
    return s


# ── NBA.com helpers ───────────────────────────────────────────────────────────
def nba_stats_get(endpoint: str, params: dict, retries: int = 2) -> dict:
    url = f"https://stats.nba.com/stats/{endpoint}"
    for attempt in range(retries + 1):
        time.sleep(0.8 + attempt * 1.0)
        try:
            r = requests.get(url, headers=NBA_STATS_HEADERS, params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.exceptions.HTTPError as e:
            logging.error(f"NBA stats HTTP error {e.response.status_code} on {endpoint}: {e.response.text[:200]}")
            if attempt < retries and e.response.status_code in (429, 503):
                continue
            raise
        except requests.exceptions.RequestException as e:
            logging.error(f"NBA stats request error on {endpoint}: {e}")
            if attempt < retries:
                continue
            raise

def parse_result_set(data: dict, set_name: str) -> list:
    for rs in data.get("resultSets", []):
        if rs["name"] == set_name:
            return [dict(zip(rs["headers"], row)) for row in rs["rowSet"]]
    return []

def current_season() -> str:
    now = datetime.now()
    year = now.year if now.month >= 10 else now.year - 1
    return f"{year}-{str(year + 1)[-2:]}"


# ── prop helpers ──────────────────────────────────────────────────────────────
PROP_COLUMN_MAP = {
    "points": "PTS", "rebounds": "REB", "assists": "AST",
    "3PM": "FG3M", "steals": "STL", "blocks": "BLK", "PRA": None,
}

PROP_MIN_AVG = {
    "points": 8.0, "rebounds": 2.5, "assists": 1.5,
    "3PM": 0.5, "steals": 0.3, "blocks": 0.3, "PRA": 15.0,
    "P+R": 12.0, "P+A": 11.0, "A+R": 4.5,
}

def stat_value(game: dict, prop_type: str) -> float:
    pts = float(game.get("PTS") or 0)
    reb = float(game.get("REB") or 0)
    ast = float(game.get("AST") or 0)
    if prop_type == "PRA": return pts + reb + ast
    if prop_type == "P+R": return pts + reb
    if prop_type == "P+A": return pts + ast
    if prop_type == "A+R": return ast + reb
    col = PROP_COLUMN_MAP.get(prop_type, "PTS")
    return float(game.get(col) or 0)

def to_line(avg: float) -> float:
    return max(0.5, round(avg * 2) / 2)

def parse_matchup(matchup: str):
    m = (matchup or "").strip()
    if " vs. " in m:          # NBA API home: "LAL vs. BOS"
        return True, m.split(" vs. ")[1].strip()
    if m.lower().startswith("vs."):  # ESPN home: "vs. BOS"
        return True, m[3:].strip()
    if " @ " in m:             # NBA API away: "LAL @ BOS"
        return False, m.split(" @ ")[1].strip()
    if m.startswith("@ "):     # ESPN away: "@ LAL"
        return False, m[2:].strip()
    return False, m

def poisson_over_prob(lambda_val: float, line: float) -> float:
    """P(X > line) for Poisson(lambda_val). Uses floor(line) since count data is discrete."""
    if lambda_val <= 0 or line < 0:
        return 0.5
    k = int(math.floor(line))
    # CDF = P(X <= k) = sum_{i=0}^{k} e^{-λ} λ^i / i!
    log_lambda = math.log(lambda_val)
    log_term = -lambda_val  # log(e^{-λ} λ^0 / 0!) = -λ
    cdf = math.exp(log_term)
    for i in range(1, k + 1):
        log_term += log_lambda - math.log(i)
        cdf += math.exp(log_term)
    return round(max(0.0, min(1.0, 1.0 - cdf)), 4)


def calculate_analytics(logs: list, prop_type: str, line: float) -> dict:
    # logs comes from NBA API in reverse-chronological order (most recent first)
    values = [stat_value(g, prop_type) for g in logs]
    last_10, last_5 = values[:10], values[:5]

    avg_last_10 = round(sum(last_10) / len(last_10), 1) if last_10 else line
    avg_last_5  = round(sum(last_5)  / len(last_5),  1) if last_5  else line
    hit_rate    = round(sum(1 for v in last_10 if v > line) / len(last_10) * 100, 1) if last_10 else 50.0
    projection  = round(avg_last_5 * 0.6 + avg_last_10 * 0.4, 1)
    edge        = round(projection - line, 2)

    # Season-wide stats (all games fetched, not just last 10)
    season_games    = len(values)
    season_avg      = round(sum(values) / season_games, 1) if values else None
    season_hit_rate = round(sum(1 for v in values if v > line) / season_games * 100, 1) if values else None

    raw_conf = (hit_rate / 100) * 5 + min(abs(edge) / line * 10, 5) if line > 0 else 5
    confidence_score = min(10, max(1, round(raw_conf)))

    streak_count, direction = 0, ("over" if values and values[0] > line else "under")
    for v in values:
        if (direction == "over" and v > line) or (direction == "under" and v <= line):
            streak_count += 1
        else:
            break

    # Display arrays are reversed to chronological order (oldest first = left side of chart)
    display_logs_10 = list(reversed(logs[:10]))
    display_logs_5  = list(reversed(logs[:5]))

    # L20 stats (use all logs up to 20)
    last_20 = values[:20]
    avg_last_20 = round(sum(last_20) / len(last_20), 1) if last_20 else line
    hit_rate_last_20 = round(sum(1 for v in last_20 if v > line) / len(last_20) * 100, 1) if last_20 else 50.0
    display_logs_20 = list(reversed(logs[:20]))

    # Home/Away splits (parse_matchup already exists and returns (isHome, opp))
    home_logs = [(g, stat_value(g, prop_type)) for g in logs if parse_matchup(g.get("MATCHUP", ""))[0]]
    away_logs = [(g, stat_value(g, prop_type)) for g in logs if not parse_matchup(g.get("MATCHUP", ""))[0]]
    home_vals = [v for _, v in home_logs[:15]]
    away_vals = [v for _, v in away_logs[:15]]
    home_avg = round(sum(home_vals) / len(home_vals), 1) if home_vals else None
    away_avg = round(sum(away_vals) / len(away_vals), 1) if away_vals else None
    home_hit_rate = round(sum(1 for v in home_vals if v > line) / len(home_vals) * 100, 1) if home_vals else None
    away_hit_rate = round(sum(1 for v in away_vals if v > line) / len(away_vals) * 100, 1) if away_vals else None

    return {
        "avg_last_5": avg_last_5,
        "avg_last_10": avg_last_10,
        "hit_rate_last_10": hit_rate,
        "projection": projection,
        "edge": edge,
        "confidence_score": confidence_score,
        "season_avg": season_avg,
        "season_games": season_games,
        "season_hit_rate": season_hit_rate,
        "poisson_hit_prob": poisson_over_prob(projection, line),
        "streak_info": (f"{streak_count} game {direction} streak" if streak_count >= 2 else None),
        "last_10_games": list(reversed(values[:10])),
        "last_5_games":  list(reversed(values[:5])),
        "minutes_last_5": [float(g.get("MIN") or 0) for g in display_logs_5],
        "avg_last_20": avg_last_20,
        "hit_rate_last_20": hit_rate_last_20,
        "last_20_games": list(reversed(values[:20])),
        "home_avg": home_avg,
        "away_avg": away_avg,
        "home_hit_rate": home_hit_rate,
        "away_hit_rate": away_hit_rate,
        "home_games_count": len(home_vals),
        "away_games_count": len(away_vals),
        "game_logs_last_20": [
            {
                "date": g.get("GAME_DATE"),
                "matchup": g.get("MATCHUP"),
                "value": stat_value(g, prop_type),
                "minutes": g.get("MIN"),
                "isHome": parse_matchup(g.get("MATCHUP", ""))[0],
                "opp": parse_matchup(g.get("MATCHUP", ""))[1],
            }
            for g in display_logs_20
        ],
        "game_logs_last_10": [
            {
                "date": g.get("GAME_DATE"),
                "matchup": g.get("MATCHUP"),
                "value": stat_value(g, prop_type),
                "minutes": g.get("MIN"),
                "isHome": parse_matchup(g.get("MATCHUP", ""))[0],
                "opp":    parse_matchup(g.get("MATCHUP", ""))[1],
            }
            for g in display_logs_10
        ],
        "data_source": "nba_api",
    }


# ── /api/player-stats ─────────────────────────────────────────────────────────
class StatsRequest(BaseModel):
    playerName: str
    propType: str
    line: float

def _to_ascii(s: str) -> str:
    """Convert accented / non-ASCII chars to their closest ASCII equivalent.
    ş→s, ü→u, Jokić→Jokic, curly apostrophes→straight, etc."""
    import unicodedata
    s = s.replace('’', "'").replace('‘', "'")  # curly apostrophes
    return unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')

def find_player(name: str):
    from nba_api.stats.static import players as ps
    import re

    # Normalise unicode so "Şengün" matches "Sengun", "Jokić" matches "Jokic"
    clean = _to_ascii(name)

    # Exact match first (with ASCII-cleaned name)
    matches = ps.find_players_by_full_name(clean)
    active = [p for p in matches if p.get("is_active")]
    if active:
        return active[0]
    if matches:
        return matches[0]

    # Fuzzy fallback: remove Jr/Sr/suffixes and all non-alpha chars
    def normalize(n):
        n = _to_ascii(n).lower()
        n = re.sub(r'\b(jr|sr|ii|iii|iv)\b\.?', '', n)
        n = re.sub(r'[^a-z\s]', '', n)
        return ' '.join(n.split())

    target = normalize(name)
    all_players = ps.get_players()
    for p in all_players:
        if normalize(p["full_name"]) == target and p.get("is_active"):
            return p
    for p in all_players:
        if normalize(p["full_name"]) == target:
            return p
    # Partial match: require both first AND last name to avoid wrong-player returns
    parts = target.split()
    if len(parts) >= 2:
        first, last = parts[0], parts[-1]
        candidates = [
            p for p in all_players
            if last in normalize(p["full_name"]).split()
            and first in normalize(p["full_name"]).split()
        ]
        active_c = [p for p in candidates if p.get("is_active")]
        if active_c:
            return active_c[0]
        if candidates:
            return candidates[0]
    return None

def _parse_game_date(s: str):
    for fmt in ("%b %d, %Y", "%Y-%m-%d", "%B %d, %Y"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            continue
    return datetime.min


def _espn_get(url: str, params: dict = None, timeout: int = 10) -> dict:
    r = requests.get(url, params=params or {}, headers=ESPN_HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _espn_parse_stat(val: str) -> float:
    """Parse ESPN stat value: '19' → 19.0, '7-13' → 7.0 (makes only)."""
    if not val or val in ("--", ""):
        return 0.0
    try:
        if "-" in str(val):
            return float(str(val).split("-")[0])
        return float(val)
    except Exception:
        return 0.0


def _espn_boxscore_index(event_id: str) -> dict:
    """
    Fetch ESPN game summary and return {player_name: game_dict} for all players.
    Cached per event so multiple players from the same game share one HTTP call.
    """
    cache_key = f"espn_box_{event_id}"
    cached = cache_get(cache_key, ttl=86400)
    if cached is not None:
        return cached

    try:
        summary = _espn_get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
            {"event": event_id},
        )
    except Exception as e:
        logging.warning(f"ESPN boxscore fetch failed for event {event_id}: {e}")
        return {}

    # Grab game date and team info
    header_comps = summary.get("header", {}).get("competitions", [{}])[0]
    game_date_iso = header_comps.get("date", "")
    game_date = game_date_iso[:10] if game_date_iso else ""
    competitors = header_comps.get("competitors", [])
    home_abbr = next(
        (c.get("team", {}).get("abbreviation") for c in competitors if c.get("homeAway") == "home"),
        None
    )

    players_map = {}
    for team_data in summary.get("boxscore", {}).get("players", []):
        team_abbr = team_data.get("team", {}).get("abbreviation", "")
        is_home = team_abbr == home_abbr
        opp_abbr = next(
            (c.get("team", {}).get("abbreviation") for c in competitors if c.get("team", {}).get("abbreviation") != team_abbr),
            "OPP"
        )
        for stat_group in team_data.get("statistics", []):
            labels = stat_group.get("labels", [])
            for athlete_entry in stat_group.get("athletes", []):
                a = athlete_entry.get("athlete", {})
                name = a.get("displayName", "")
                espn_id = a.get("id")
                stats = athlete_entry.get("stats", [])
                if not name or not stats:
                    continue
                sd = dict(zip(labels, stats))
                # Skip DNP rows (MIN is "--" or "0")
                if sd.get("MIN", "0") in ("--", "0", ""):
                    continue
                players_map[name] = {
                    "GAME_DATE": game_date,
                    "MATCHUP": f"vs. {opp_abbr}" if is_home else f"@ {opp_abbr}",
                    "MIN": sd.get("MIN", "0"),
                    "PTS":  _espn_parse_stat(sd.get("PTS",  "0")),
                    "REB":  _espn_parse_stat(sd.get("REB",  "0")),
                    "AST":  _espn_parse_stat(sd.get("AST",  "0")),
                    "STL":  _espn_parse_stat(sd.get("STL",  "0")),
                    "BLK":  _espn_parse_stat(sd.get("BLK",  "0")),
                    "FG3M": _espn_parse_stat(sd.get("3PT",  "0")),  # "2-5" → 2
                    "_espn_id": int(espn_id) if espn_id else None,
                }
                if espn_id:
                    # Side-effect: cache ESPN ID
                    cache_set(f"espn_id_{name}", int(espn_id))

    if players_map:
        cache_set(cache_key, players_map)
    return players_map


def _espn_get_player_id(player_name: str) -> int | None:
    """Find ESPN athlete ID, building from recent game boxscores if needed."""
    cached = cache_get(f"espn_id_{player_name}", ttl=86400)
    if cached:
        return cached

    # Scan last 10 days of games to build the player→ESPN-ID cache
    for days_ago in range(10):
        date_str = (datetime.now() - timedelta(days=days_ago)).strftime("%Y%m%d")
        try:
            sb = _espn_get(
                "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
                {"dates": date_str, "limit": 20},
            )
            events = sb.get("events", [])
            logging.info(f"ESPN scoreboard {date_str}: {len(events)} events")
            for event in events:
                box = _espn_boxscore_index(event["id"])  # side-effect: caches player IDs
                logging.info(f"  Event {event['id']}: {len(box)} players indexed, looking for '{player_name}'")
                eid = cache_get(f"espn_id_{player_name}", ttl=86400)
                if eid:
                    logging.info(f"Found ESPN ID {eid} for {player_name}")
                    return eid
        except Exception as e:
            logging.error(f"ESPN scoreboard scan failed day -{days_ago} ({date_str}): {e}\n{traceback.format_exc()}")

    # Fallback: ESPN athlete search API
    try:
        search = _espn_get(
            "https://site.api.espn.com/apis/search/v2",
            {"query": player_name, "sport": "basketball", "league": "nba", "type": "athlete", "limit": 5},
        )
        for result in search.get("results", []):
            for item in result.get("contents", []):
                item_name = item.get("displayName", "")
                item_id   = item.get("id")
                if item_name and item_id:
                    cache_set(f"espn_id_{item_name}", int(item_id))
                    if item_name.lower() == player_name.lower():
                        logging.info(f"Found ESPN ID {item_id} for {player_name} via search")
                        return int(item_id)
    except Exception as e:
        logging.error(f"ESPN athlete search failed for {player_name}: {e}\n{traceback.format_exc()}")

    logging.warning(f"ESPN ID not found for {player_name} after all fallbacks")
    return None


def _scoreboard_event_ids_recent(days: int = 40) -> list:
    """
    Scan ESPN scoreboards for the last N days, return event IDs newest-first.
    Cached per-day so every player request shares one scan.
    Covers regular season tail + full first round of playoffs.
    """
    cache_key = f"espn_scoreboard_{days}d_{datetime.now().strftime('%Y%m%d')}"
    cached = cache_get(cache_key, ttl=3600)
    if cached is not None:
        return cached

    event_ids: list = []
    seen: set = set()
    for days_ago in range(days):
        date_str = (datetime.now() - timedelta(days=days_ago)).strftime("%Y%m%d")
        try:
            sb = _espn_get(
                "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
                {"dates": date_str, "limit": 20},
            )
            for event in sb.get("events", []):
                eid = event.get("id")
                if eid and eid not in seen:
                    event_ids.append(eid)
                    seen.add(eid)
        except Exception as e:
            logging.warning(f"Scoreboard {date_str}: {e}")

    logging.info(f"Scoreboard scan {days}d → {len(event_ids)} events, newest={event_ids[:3]}")
    if event_ids:
        cache_set(cache_key, event_ids)
    return event_ids  # newest-first: days_ago=0 (today) appended first


# ── ESPN athlete game logs (primary source — stats.nba.com / cdn.nba.com block cloud IPs) ──
ESPN_ABBR_FIX = {"SA": "SAS", "NY": "NYK", "GS": "GSW", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"}

def _espn_abbr(abbr: str) -> str:
    return ESPN_ABBR_FIX.get(abbr, abbr)


def _norm_name(n: str) -> str:
    """ASCII-fold, lowercase, strip punctuation and Jr/Sr/II suffixes for loose name matching."""
    import re as _re
    words = _re.sub(r"[^a-z ]", "", _to_ascii(n).lower()).split()
    return " ".join(w for w in words if w not in ("jr", "sr", "ii", "iii", "iv"))


def _espn_roster_index() -> dict:
    """{normalized player name: {id, team, pos}} for every NBA roster. Cached 12h."""
    cached = cache_get("espn_roster_index_v1", ttl=43200)
    if cached:
        return cached

    from concurrent.futures import ThreadPoolExecutor
    try:
        teams = _espn_get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams")
        team_ids = [t["team"]["id"] for t in teams["sports"][0]["leagues"][0]["teams"]]
    except Exception as e:
        logging.warning(f"ESPN team list failed: {e}")
        return {}

    def _roster(tid):
        try:
            return _espn_get(f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{tid}/roster")
        except Exception as e:
            logging.warning(f"ESPN roster {tid} failed: {e}")
            return {}

    index = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        for data in pool.map(_roster, team_ids):
            team = _espn_abbr((data.get("team") or {}).get("abbreviation", ""))
            for a in data.get("athletes", []):
                if a.get("id") and a.get("displayName"):
                    index[_norm_name(a["displayName"])] = {
                        "id": int(a["id"]), "team": team,
                        "pos": (a.get("position") or {}).get("abbreviation", ""),
                    }
    if index:
        cache_set("espn_roster_index_v1", index)
    return index


def _espn_season_year() -> int:
    """ESPN labels seasons by end year: 2026-27 → 2027."""
    now = datetime.now()
    return now.year + 1 if now.month >= 10 else now.year


def _espn_athlete_season_logs(espn_id: int, season: int) -> list:
    """Regular season + playoff games (no preseason) for one ESPN season, newest first."""
    cache_key = f"espn_gl_{espn_id}_{season}"
    cached = cache_get(cache_key, ttl=3600 if season == _espn_season_year() else 86400)
    if cached is not None:
        return cached

    try:
        data = _espn_get(
            f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{espn_id}/gamelog",
            {"season": season}, timeout=15,
        )
    except Exception as e:
        logging.warning(f"ESPN gamelog {espn_id}/{season} failed: {e}")
        return []

    labels = data.get("labels", [])
    events = data.get("events", {})
    idx = {lab: i for i, lab in enumerate(labels)}

    def _col(stats, label):
        i = idx.get(label)
        return _espn_parse_stat(stats[i]) if i is not None and i < len(stats) else 0.0

    logs = []
    for st in data.get("seasonTypes", []):
        if "preseason" in st.get("displayName", "").lower():
            continue
        for cat in st.get("categories", []):
            for row in cat.get("events", []):
                ev = events.get(row.get("eventId"), {})
                stats = row.get("stats", [])
                if not ev or not stats:
                    continue
                minutes = stats[idx["MIN"]] if "MIN" in idx else "0"
                if minutes in ("--", "0", ""):
                    continue
                # ESPN dates are UTC; NBA night games roll past midnight UTC, so shift to US time
                game_dt = datetime.fromisoformat(ev.get("gameDate", "").replace("Z", "+00:00")) - timedelta(hours=6)
                opp = _espn_abbr((ev.get("opponent") or {}).get("abbreviation", "OPP"))
                logs.append({
                    "GAME_DATE": game_dt.strftime("%Y-%m-%d"),
                    "MATCHUP": f"@ {opp}" if ev.get("atVs") == "@" else f"vs. {opp}",
                    "MIN": minutes,
                    "PTS": _col(stats, "PTS"), "REB": _col(stats, "REB"),
                    "AST": _col(stats, "AST"), "STL": _col(stats, "STL"),
                    "BLK": _col(stats, "BLK"), "FG3M": _col(stats, "3PT"),
                })

    logs.sort(key=lambda g: g["GAME_DATE"], reverse=True)
    cache_set(cache_key, logs)
    return logs


def fetch_game_logs_from_espn(player_name: str, limit: int = 20) -> list:
    """Current season first, backfilled from last season so early-season props still have a real sample."""
    entry = _espn_roster_index().get(_norm_name(player_name))
    espn_id = entry["id"] if entry else _espn_get_player_id(player_name)
    if not espn_id:
        return []
    season = _espn_season_year()
    logs = _espn_athlete_season_logs(espn_id, season)
    if len(logs) < limit:
        logs = logs + _espn_athlete_season_logs(espn_id, season - 1)
    return logs[:limit]


def fetch_game_logs_from_nba_api(player_name: str) -> list:
    player = find_player(player_name)
    if not player:
        logging.warning(f"Player '{player_name}' not found in static player registry.")
        return []
    
    player_id = player["id"]
    season = current_season()
    logging.info(f"Fetching game logs from stats.nba.com for {player_name} (ID: {player_id}, Season: {season})")
    
    # Try Regular Season logs
    regular_logs = []
    try:
        data = nba_stats_get("playergamelog", {
            "PlayerID": player_id,
            "LeagueID": "00",
            "Season": season,
            "SeasonType": "Regular Season",
            "DateFrom": "",
            "DateTo": ""
        })
        regular_logs = parse_result_set(data, "PlayerGameLog")
    except Exception as e:
        logging.error(f"Failed to fetch Regular Season logs for {player_name}: {e}")
        
    # Try Playoff logs
    playoff_logs = []
    try:
        data = nba_stats_get("playergamelog", {
            "PlayerID": player_id,
            "LeagueID": "00",
            "Season": season,
            "SeasonType": "Playoffs",
            "DateFrom": "",
            "DateTo": ""
        })
        playoff_logs = parse_result_set(data, "PlayerGameLog")
    except Exception:
        pass
        
    all_logs = regular_logs + playoff_logs
    if not all_logs:
        return []
        
    mapped_logs = []
    for g in all_logs:
        # Matchup can be "LAL vs. BOS" or "LAL @ BOS"
        matchup = g.get("MATCHUP", "")
        min_val = g.get("MIN", "0")
        
        mapped_logs.append({
            "GAME_DATE": g.get("GAME_DATE"), # e.g. "FEB 15, 2025"
            "MATCHUP": matchup,
            "MIN": str(min_val),
            "PTS": float(g.get("PTS") or 0),
            "REB": float(g.get("REB") or 0),
            "AST": float(g.get("AST") or 0),
            "STL": float(g.get("STL") or 0),
            "BLK": float(g.get("BLK") or 0),
            "FG3M": float(g.get("FG3M") or 0),
        })
        
    # Sort descending by game date
    mapped_logs.sort(key=lambda x: _parse_game_date(x.get("GAME_DATE")), reverse=True)
    return mapped_logs


def fetch_game_logs(player_name: str) -> list:
    """
    Fetch the last 15 played games for a player.
    Tries the official stats.nba.com API first. If it fails, falls back to scanning recent ESPN boxscores.
    """
    if not player_name:
        return []

    cache_key = f"gamelogs_v10_{player_name}_{datetime.now().strftime('%Y%m%d')}"
    cached = cache_get(cache_key, ttl=3600)
    if cached is not None:
        return cached

    # ESPN athlete gamelog — works from cloud hosts and covers full seasons
    try:
        logs = fetch_game_logs_from_espn(player_name)
        if logs:
            cache_set(cache_key, logs)
            return logs
    except Exception as e:
        logging.warning(f"ESPN gamelog failed for {player_name}: {e}")

    # Then stats.nba.com
    try:
        logs = fetch_game_logs_from_nba_api(player_name)
        if logs:
            capped_logs = logs[:15]
            cache_set(cache_key, capped_logs)
            logging.info(f"fetch_game_logs '{player_name}': successfully retrieved {len(capped_logs)} games from stats.nba.com")
            return capped_logs
    except Exception as e:
        logging.warning(f"Failed to fetch game logs from stats.nba.com for {player_name}: {e}. Falling back to ESPN scanner.")

    # Fallback to ESPN boxscore crawler
    logging.info(f"ESPN scoreboard fallback initiated for '{player_name}'")
    event_ids = _scoreboard_event_ids_recent(days=40)
    if not event_ids:
        logging.warning(f"fetch_game_logs fallback: scoreboard returned no events")
        return []

    import re as _re
    from concurrent.futures import ThreadPoolExecutor

    def _norm_espn(n: str) -> str:
        """Normalize for loose matching: ASCII-fold accents, lowercase, strip punctuation."""
        return ' '.join(_re.sub(r'[^a-z ]', '', _to_ascii(n).lower()).split())

    player_norm = _norm_espn(player_name)

    logs = []
    BATCH = 10  # fetch 10 boxscores in parallel at a time
    for i in range(0, len(event_ids), BATCH):
        batch = event_ids[i : i + BATCH]
        with ThreadPoolExecutor(max_workers=BATCH) as pool:
            boxes = list(pool.map(_espn_boxscore_index, batch))
        for box_index in boxes:
            entry = box_index.get(player_name)  # exact match first (fastest)
            if not entry:
                # Normalized fallback — handles apostrophe/hyphen/accent variants
                for espn_name, espn_data in box_index.items():
                    if _norm_espn(espn_name) == player_norm:
                        entry = espn_data
                        break
            if entry and entry.get("PTS") is not None:
                logs.append(entry)
        if len(logs) >= 15:
            break

    logs.sort(key=lambda g: g.get("GAME_DATE", ""), reverse=True)
    logging.info(f"fetch_game_logs fallback '{player_name}': {len(logs)} games | {[g.get('GAME_DATE') for g in logs[:5]]}")

    if logs:
        cache_set(cache_key, logs)
    return logs


@app.post("/api/player-stats")
async def get_player_stats(req: StatsRequest):
    try:
        logs = fetch_game_logs(req.playerName)
        if not logs:
            raise HTTPException(404, f"No game logs for '{req.playerName}'")
        return {"analytics": calculate_analytics(logs, req.propType, req.line)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


# ── /api/player-gamelogs  (all prop types, one player, one call) ──────────────
class PlayerNameRequest(BaseModel):
    playerName: str

@app.post("/api/player-gamelogs")
async def get_player_gamelogs(req: PlayerNameRequest):
    try:
        logs = fetch_game_logs(req.playerName)
        if not logs:
            return {"player_name": req.playerName, "analytics": {}, "error": "no_logs"}

        result = {}
        for prop_type in ["points", "rebounds", "assists", "3PM", "steals", "blocks", "PRA", "P+R", "P+A", "A+R"]:
            values = [stat_value(g, prop_type) for g in logs[:20]]
            if not values:
                continue
            avg = sum(values) / len(values)
            if avg < PROP_MIN_AVG.get(prop_type, 0):
                continue
            line = to_line(avg)
            result[prop_type] = calculate_analytics(logs, prop_type, line)

        return {"player_name": req.playerName, "analytics": result}
    except Exception as e:
        logging.error(f"player-gamelogs error for {req.playerName}: {traceback.format_exc()}")
        return {"player_name": req.playerName, "analytics": {}, "error": str(e)}


def _analytics_for_player(player_name: str) -> dict:
    """Compute all prop-type analytics for one player. Used by the bulk endpoint."""
    try:
        logs = fetch_game_logs(player_name)
        if not logs:
            return {}
        result = {}
        for prop_type in ["points", "rebounds", "assists", "3PM", "steals", "blocks", "PRA", "P+R", "P+A", "A+R"]:
            values = [stat_value(g, prop_type) for g in logs[:20]]
            if not values:
                continue
            avg = sum(values) / len(values)
            if avg < PROP_MIN_AVG.get(prop_type, 0):
                continue
            result[prop_type] = calculate_analytics(logs, prop_type, to_line(avg))
        return result
    except Exception as e:
        logging.error(f"_analytics_for_player({player_name}): {e}")
        return {}


class BulkGamelogsRequest(BaseModel):
    playerNames: list

@app.post("/api/player-gamelogs-bulk")
async def get_player_gamelogs_bulk(req: BulkGamelogsRequest):
    """
    Fetch game-log analytics for up to 50 players in one request.
    Warms the shared scoreboard cache first, then runs players in parallel.
    """
    from concurrent.futures import ThreadPoolExecutor

    names = list(dict.fromkeys(req.playerNames))[:50]  # dedupe, cap at 50

    # Warm the ESPN roster index once so all workers share the name → ID map
    _espn_roster_index()

    # 8 workers = enough parallelism while avoiding stats.nba.com rate-limit bans
    with ThreadPoolExecutor(max_workers=min(8, len(names))) as pool:
        results_list = list(pool.map(_analytics_for_player, names))

    analytics = {name: data for name, data in zip(names, results_list)}
    return {"analytics": analytics}


# ── season stats (cached) ─────────────────────────────────────────────────────
def fetch_all_player_stats():
    cached = cache_get("player_stats", ttl=86400)
    if cached:
        return cached
    data = nba_stats_get("leaguedashplayerstats", {
        "PerMode": "PerGame", "Season": current_season(),
        "SeasonType": "Regular Season", "LeagueID": "00",
        "MeasureType": "Base", "PaceAdjust": "N", "PlusMinus": "N", "Rank": "N",
        "Outcome": "", "Location": "", "Month": "0", "SeasonSegment": "",
        "DateFrom": "", "DateTo": "", "OpponentTeamID": "0",
        "VsConference": "", "VsDivision": "", "GameSegment": "",
        "Period": "0", "LastNGames": "0",
    })
    rows = parse_result_set(data, "LeagueDashPlayerStats")
    cache_set("player_stats", rows)
    return rows


# ── /api/live-props (season-avg lines, fast) ──────────────────────────────────
def fetch_games_for_date(date_str: str):
    """Fetch NBA games for a specific date (YYYYMMDD). Returns (teams_dict, summary_list)."""
    try:
        sb = _espn_get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
            {"dates": date_str, "limit": 20},
        )
        teams, summary = {}, []
        for event in sb.get("events", []):
            comps = (event.get("competitions") or [{}])[0].get("competitors", [])
            side = {c.get("homeAway"): _espn_abbr(c.get("team", {}).get("abbreviation", "")) for c in comps}
            home, away = side.get("home"), side.get("away")
            if not home or not away:
                continue
            game_time = event.get("date")
            teams[home] = {"opponent": away, "home": home, "away": away, "scheduled_at": game_time}
            teams[away] = {"opponent": home, "home": home, "away": away, "scheduled_at": game_time}
            summary.append({"home": home, "away": away, "scheduled_at": game_time})
        return teams, summary
    except Exception:
        return {}, []


def fetch_today_games():
    today_str = datetime.now().strftime("%Y%m%d")
    return fetch_games_for_date(today_str)


def fetch_upcoming_games():
    """Returns (today_teams, all_teams, combined_summary) for today + tomorrow."""
    today = datetime.now()
    tomorrow = today + timedelta(days=1)
    today_teams, today_summary = fetch_games_for_date(today.strftime("%Y%m%d"))
    tmr_teams,   tmr_summary   = fetch_games_for_date(tomorrow.strftime("%Y%m%d"))
    all_teams = {**tmr_teams, **today_teams}   # today takes priority for team lookups
    combined  = today_summary + tmr_summary
    return today_teams, all_teams, combined

@app.get("/api/live-props")
async def get_live_props():
    cached = cache_get("live_props", ttl=900)
    if cached:
        return cached

    # Real Underdog lines when available; season-average lines below are the fallback
    try:
        ud = await get_underdog_props()
        if ud.get("rawProps"):
            return ud
    except Exception:
        pass

    try:
        today_teams, games_summary = fetch_today_games()
    except Exception:
        return {"game_date": datetime.now().strftime("%A, %B %d"), "games_summary": [], "rawProps": []}

    if not today_teams:
        result = {"game_date": datetime.now().strftime("%A, %B %d"), "games_summary": [], "rawProps": []}
        cache_set("live_props", result)
        return result

    try:
        all_stats = fetch_all_player_stats()
    except Exception:
        result = {"game_date": datetime.now().strftime("%A, %B %d"), "games_summary": games_summary, "rawProps": []}
        cache_set("live_props", result)
        return result

    today_players = [p for p in all_stats if p.get("TEAM_ABBREVIATION") in today_teams]
    today_players.sort(key=lambda x: float(x.get("NBA_FANTASY_PTS") or 0), reverse=True)

    raw_props, seen = [], set()
    prop_configs = [("points","PTS"),("rebounds","REB"),("assists","AST"),("3PM","FG3M"),("steals","STL"),("blocks","BLK")]

    for player in today_players[:150]:
        team = player.get("TEAM_ABBREVIATION", "")
        gi   = today_teams.get(team, {})
        for prop_type, col in prop_configs:
            avg = float(player.get(col) or 0)
            if avg < PROP_MIN_AVG[prop_type]: continue
            key = (player["PLAYER_NAME"], prop_type)
            if key in seen: continue
            seen.add(key)
            raw_props.append({
                "player_name": player["PLAYER_NAME"],
                "prop_type": prop_type,
                "line": to_line(avg),
                "home": gi.get("home", team), "away": gi.get("away", ""),
                "player_team": team,
                "over_odds": -110, "under_odds": -110, "bookmakers": [],
                # Basic season-avg analytics (no game-log required)
                "avg_last_10": round(avg, 1), "avg_last_5": round(avg, 1),
                "hit_rate_last_10": 50.0, "projection": round(avg, 1),
                "edge": 0.0, "confidence_score": 5,
                "streak_info": None, "last_10_games": None, "game_logs_last_10": None,
            })

    for player in today_players[:60]:
        team = player.get("TEAM_ABBREVIATION", "")
        gi   = today_teams.get(team, {})
        pra  = float(player.get("PTS") or 0) + float(player.get("REB") or 0) + float(player.get("AST") or 0)
        if pra >= PROP_MIN_AVG["PRA"]:
            key = (player["PLAYER_NAME"], "PRA")
            if key not in seen:
                seen.add(key)
                raw_props.append({
                    "player_name": player["PLAYER_NAME"],
                    "prop_type": "PRA",
                    "line": to_line(pra),
                    "home": gi.get("home", team), "away": gi.get("away", ""),
                    "player_team": team,
                    "over_odds": -110, "under_odds": -110, "bookmakers": [],
                    "avg_last_10": round(pra, 1), "avg_last_5": round(pra, 1),
                    "hit_rate_last_10": 50.0, "projection": round(pra, 1),
                    "edge": 0.0, "confidence_score": 5,
                    "streak_info": None, "last_10_games": None, "game_logs_last_10": None,
                })

    result = {"game_date": datetime.now().strftime("%A, %B %d"), "games_summary": games_summary, "rawProps": raw_props}
    cache_set("live_props", result)
    return result


# ── /api/odds/props  (real sportsbook lines via The Odds API) ─────────────────
PROP_MARKETS = ",".join(ODDS_MARKET_TO_PROP.keys())

@app.get("/api/odds/props")
async def get_odds_props(bookmakers: str = "draftkings,fanduel,betmgm,caesars,pointsbetus"):
    settings = load_settings()
    api_key = settings.get("odds_api_key", "")
    if not api_key:
        raise HTTPException(400, "odds_api_key not set — add it in Settings")

    # Get today's NBA events
    try:
        r = requests.get(
            "https://api.the-odds-api.com/v4/sports/basketball_nba/events",
            params={"apiKey": api_key, "dateFormat": "iso"},
            timeout=15,
        )
        if r.status_code == 401:
            raise HTTPException(401, "Invalid Odds API key")
        r.raise_for_status()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Odds API error: {e}")

    events = r.json()
    today     = datetime.now().date().isoformat()
    tomorrow  = (datetime.now().date() + timedelta(days=1)).isoformat()
    upcoming_events = [e for e in events if e.get("commence_time", "")[:10] in (today, tomorrow)]

    if not upcoming_events:
        return {"game_date": datetime.now().strftime("%A, %B %d"), "games_summary": [], "rawProps": []}

    games_summary = []
    for e in upcoming_events:
        home_abv = TEAM_NAME_TO_ABV.get(e.get("home_team", ""), e.get("home_team", "")[:3].upper())
        away_abv = TEAM_NAME_TO_ABV.get(e.get("away_team", ""), e.get("away_team", "")[:3].upper())
        games_summary.append({"home": home_abv, "away": away_abv, "scheduled_at": e.get("commence_time")})

    # Fetch props for each event
    raw_props = []
    selected_books = [b.strip() for b in bookmakers.split(",") if b.strip()]

    for event in upcoming_events:
        event_id = event["id"]
        home_abv = TEAM_NAME_TO_ABV.get(event.get("home_team", ""), event.get("home_team", "")[:3].upper())
        away_abv = TEAM_NAME_TO_ABV.get(event.get("away_team", ""), event.get("away_team", "")[:3].upper())

        try:
            time.sleep(0.25)
            r = requests.get(
                f"https://api.the-odds-api.com/v4/sports/basketball_nba/events/{event_id}/odds",
                params={
                    "apiKey": api_key, "regions": "us",
                    "markets": PROP_MARKETS,
                    "bookmakers": bookmakers,
                    "oddsFormat": "american",
                },
                timeout=15,
            )
            if not r.ok:
                continue
            event_odds = r.json()
        except Exception:
            continue

        # Build a lookup: player → prop_type → {book: {line, over, under}}
        player_props: dict = {}
        for bm in event_odds.get("bookmakers", []):
            if bm["key"] not in selected_books:
                continue
            for market in bm.get("markets", []):
                prop_type = ODDS_MARKET_TO_PROP.get(market["key"])
                if not prop_type:
                    continue
                for outcome in market.get("outcomes", []):
                    player_name = outcome.get("description", "")
                    if not player_name:
                        continue
                    if player_name not in player_props:
                        player_props[player_name] = {}
                    if prop_type not in player_props[player_name]:
                        player_props[player_name][prop_type] = {"bookmakers": {}}

                    book_key = bm["key"]
                    if book_key not in player_props[player_name][prop_type]["bookmakers"]:
                        player_props[player_name][prop_type]["bookmakers"][book_key] = {
                            "title": bm["title"], "key": book_key,
                            "line": outcome.get("point"), "over_odds": None, "under_odds": None,
                        }
                    entry = player_props[player_name][prop_type]["bookmakers"][book_key]
                    entry["line"] = outcome.get("point", entry.get("line"))
                    if outcome["name"] == "Over":
                        entry["over_odds"] = outcome.get("price")
                    elif outcome["name"] == "Under":
                        entry["under_odds"] = outcome.get("price")

        # Convert to flat props list
        for player_name, props in player_props.items():
            # Determine player team from home/away team names
            player_team = ""  # will be enriched below if possible

            for prop_type, prop_data in props.items():
                books = list(prop_data["bookmakers"].values())
                if not books:
                    continue
                # Best line: consensus (median) across books
                lines = [b["line"] for b in books if b.get("line") is not None]
                if not lines:
                    continue
                line = sorted(lines)[len(lines) // 2]  # median line

                # Best over odds across books
                best_over = max((b["over_odds"] for b in books if b.get("over_odds") is not None), default=-110)
                best_under = max((b["under_odds"] for b in books if b.get("under_odds") is not None), default=-110)

                raw_props.append({
                    "player_name": player_name,
                    "prop_type": prop_type,
                    "line": line,
                    "home": home_abv,
                    "away": away_abv,
                    "player_team": player_team,
                    "over_odds": best_over,
                    "under_odds": best_under,
                    "bookmakers": books,
                    # Analytics will be null — fetched on demand per player in Trends
                    "avg_last_10": None, "avg_last_5": None,
                    "hit_rate_last_10": None, "projection": None,
                    "edge": None, "confidence_score": 5,
                    "streak_info": None, "last_10_games": None, "game_logs_last_10": None,
                })

    return {
        "game_date": datetime.now().strftime("%A, %B %d"),
        "games_summary": games_summary,
        "rawProps": raw_props,
    }


# ── /api/prizepicks/props  (free, no key required) ───────────────────────────
PRIZEPICKS_STAT_MAP = {
    "Points": "points",
    "Rebounds": "rebounds",
    "Assists": "assists",
    "3-PT Made": "3PM",
    "Pts+Rebs+Asts": "PRA",
    "Blocked Shots": "blocks",
    "Steals": "steals",
    "Pts+Rebs": "P+R",
    "Pts+Asts": "P+A",
    "Ast+Rebs": "A+R",
    "Rebs+Asts": "A+R",
}

PRIZEPICKS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://app.prizepicks.com",
    "Referer": "https://app.prizepicks.com/",
}

@app.get("/api/prizepicks/props")
async def get_prizepicks_props():
    cached = cache_get("prizepicks_props", ttl=900)
    if cached:
        return cached

    try:
        r = requests.get(
            "https://api.prizepicks.com/projections",
            params={"league_id": "7", "per_page": "250", "single_stat": "true"},
            headers=PRIZEPICKS_HEADERS,
            timeout=15,
        )
        r.raise_for_status()
        body = r.json()
    except Exception as e:
        raise HTTPException(502, f"PrizePicks API error: {e}")

    # Build player lookup from included[]
    players_by_id: dict = {}
    for item in body.get("included", []):
        if item.get("type") == "new_player":
            attrs = item.get("attributes", {})
            players_by_id[item["id"]] = {
                "name": attrs.get("name", ""),
                "team": attrs.get("team", ""),
                "position": attrs.get("position", "G"),
            }

    # Parse projections
    raw_props = []
    seen: set = set()
    games_teams: set = set()

    for proj in body.get("data", []):
        if proj.get("type") != "projection":
            continue
        attrs = proj.get("attributes", {})
        stat_type = attrs.get("stat_type", "")
        prop_type = PRIZEPICKS_STAT_MAP.get(stat_type)
        if not prop_type:
            continue

        line = attrs.get("line_score")
        if line is None:
            continue
        line = float(line)

        status = attrs.get("status", "")
        if status in ("cancelled", "suspended"):
            continue

        # Get player info from relationships
        player_rel = proj.get("relationships", {}).get("new_player", {}).get("data", {})
        player_id = player_rel.get("id", "")
        player_info = players_by_id.get(player_id, {})
        player_name = player_info.get("name", attrs.get("description", ""))
        team = player_info.get("team", "")
        position = player_info.get("position", "G")

        if not player_name:
            continue

        key = (player_name, prop_type)
        if key in seen:
            continue
        seen.add(key)
        games_teams.add(team)

        raw_props.append({
            "player_name": player_name,
            "prop_type": prop_type,
            "line": line,
            "home": team,
            "away": "",
            "player_team": team,
            "position": position,
            "over_odds": -110,
            "under_odds": -110,
            "bookmakers": [{"title": "PrizePicks", "key": "prizepicks", "line": line, "over_odds": -110, "under_odds": -110}],
            "avg_last_10": None, "avg_last_5": None,
            "hit_rate_last_10": None, "projection": None,
            "edge": None, "confidence_score": 5,
            "streak_info": None, "last_10_games": None, "game_logs_last_10": None,
        })

    # Build games_summary from today + tomorrow NBA scoreboard
    games_summary = []
    try:
        _, _, games_summary = fetch_upcoming_games()
        team_game: dict = {}
        for gs in games_summary:
            team_game[gs["home"]] = gs
            team_game[gs["away"]] = gs
        for prop in raw_props:
            gs = team_game.get(prop["player_team"])
            if gs:
                prop["home"] = gs["home"]
                prop["away"] = gs["away"]
    except Exception:
        pass

    result = {
        "game_date": datetime.now().strftime("%A, %B %d"),
        "games_summary": games_summary,
        "rawProps": raw_props,
        "source": "prizepicks",
    }
    cache_set("prizepicks_props", result)
    return result


# ── /api/underdog/props  (free, no key required) ─────────────────────────────
UNDERDOG_STAT_MAP = {
    "points": "points",
    "rebounds": "rebounds",
    "assists": "assists",
    "three_points_made": "3PM",
    "pts_rebs_asts": "PRA",
    "blocked_shots": "blocks",
    "blocks": "blocks",
    "steals": "steals",
    "pts_rebs": "P+R",
    "pts_asts": "P+A",
    "ast_rebs": "A+R",
    "rebs_asts": "A+R",
}

UNDERDOG_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Origin": "https://underdogfantasy.com",
    "Referer": "https://underdogfantasy.com/",
}

@app.get("/api/underdog/props")
async def get_underdog_props():
    cached = cache_get("underdog_props", ttl=900)
    if cached:
        return cached

    try:
        r = requests.get(
            "https://api.underdogfantasy.com/v1/over_under_lines",
            params={"sport_id": "NBA"},
            headers=UNDERDOG_HEADERS,
            timeout=20,
        )
        r.raise_for_status()
        body = r.json()
    except Exception as e:
        raise HTTPException(502, f"Underdog API error: {e}")

    # Build lookups
    players_by_id = {p["id"]: p for p in body.get("players", [])}
    appearances_by_id = {a["id"]: a for a in body.get("appearances", [])}

    # Parse game titles for home/away AND build team_id → abbreviation map
    games_by_id = {}
    team_id_to_abbr: dict = {}
    for g in body.get("games", []):
        if g.get("sport_id") != "NBA":
            continue
        title = g.get("abbreviated_title", "")  # "POR @ SAS"
        parts = title.split(" @ ")
        if len(parts) == 2:
            away_abv = parts[0].strip()
            home_abv = parts[1].strip()
            games_by_id[g["id"]] = {"away": away_abv, "home": home_abv, "scheduled_at": g.get("scheduled_at"),
                                    "home_team_id": g.get("home_team_id"), "away_team_id": g.get("away_team_id")}
            if g.get("home_team_id"):
                team_id_to_abbr[g["home_team_id"]] = home_abv
            if g.get("away_team_id"):
                team_id_to_abbr[g["away_team_id"]] = away_abv

    raw_props = []
    seen: set = set()
    games_summary_set: list = []
    seen_games: set = set()

    for line in body.get("over_under_lines", []):
        if line.get("status") not in ("active", None, ""):
            continue

        ou = line.get("over_under", {})
        app_stat = ou.get("appearance_stat", {})
        stat_raw = app_stat.get("stat", "")
        prop_type = UNDERDOG_STAT_MAP.get(stat_raw)
        if not prop_type:
            continue

        stat_value_raw = line.get("stat_value")
        if stat_value_raw is None:
            continue
        line_val = float(stat_value_raw)

        # One-sided "Higher only" specials aren't a two-way market — there's no
        # under price to de-vig against, so they'd show as huge phantom edges
        choices = {opt.get("choice") for opt in line.get("options", [])}
        if not {"higher", "lower"} <= choices:
            continue

        appearance_id = app_stat.get("appearance_id", "")
        appearance = appearances_by_id.get(appearance_id, {})
        player_id = appearance.get("player_id", "")
        match_id = appearance.get("match_id")

        player_info = players_by_id.get(player_id, {})
        if player_info.get("sport_id") != "NBA":
            continue

        player_name = f"{player_info.get('first_name', '')} {player_info.get('last_name', '')}".strip()
        position = player_info.get("position_name", "G")

        if not player_name:
            continue

        key = (player_name, prop_type)
        if key in seen:
            continue
        seen.add(key)

        game = games_by_id.get(match_id, {})
        home = game.get("home", "")
        away = game.get("away", "")

        # Determine which team the player is actually on using team_id lookup
        player_team_id = appearance.get("team_id", "")
        player_team = team_id_to_abbr.get(player_team_id, home)  # fallback to home if unknown

        if match_id and match_id not in seen_games:
            seen_games.add(match_id)
            if home and away:
                games_summary_set.append({"home": home, "away": away, "scheduled_at": game.get("scheduled_at")})

        # Get odds from options
        over_odds, under_odds = -110, -110
        for opt in line.get("options", []):
            try:
                price = int(opt.get("american_price") or -110)
            except (ValueError, TypeError):
                price = -110
            if opt.get("choice") == "higher":
                over_odds = price
            elif opt.get("choice") == "lower":
                under_odds = price

        raw_props.append({
            "player_name": player_name,
            "prop_type": prop_type,
            "line": line_val,
            "home": home,
            "away": away,
            "player_team": player_team,
            "position": position,
            "scheduled_at": game.get("scheduled_at"),
            "over_odds": over_odds,
            "under_odds": under_odds,
            "bookmakers": [{"title": "Underdog Fantasy", "key": "underdog", "line": line_val, "over_odds": over_odds, "under_odds": under_odds}],
            "avg_last_10": None, "avg_last_5": None,
            "hit_rate_last_10": None, "projection": None,
            "edge": None, "confidence_score": 5,
            "streak_info": None, "last_10_games": None, "game_logs_last_10": None,
        })

    result = {
        "game_date": datetime.now().strftime("%A, %B %d"),
        "games_summary": games_summary_set,
        "rawProps": raw_props,
        "source": "underdog",
    }
    cache_set("underdog_props", result)
    return result


# ── /api/draftkings/props  (free, no key required) ───────────────────────────
DK_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://sportsbook.draftkings.com",
    "Referer": "https://sportsbook.draftkings.com/",
}
DK_NBA_GROUP = 42648      # NBA event group at DraftKings
DK_PROPS_CAT  = 583       # "Player Props" offer category

DK_STAT_MAP = {
    "Points":           "points",
    "Rebounds":         "rebounds",
    "Assists":          "assists",
    "3-Pointers Made":  "3PM",
    "Pts + Rebs + Asts":"PRA",
    "Pts + Reb":        "P+R",
    "Pts + Ast":        "P+A",
    "Ast + Reb":        "A+R",
    "Steals":           "steals",
    "Blocked Shots":    "blocks",
}

def _dk_get(path: str, timeout: int = 12) -> dict:
    url = f"https://sportsbook.draftkings.com/sites/US-SB/api/v5{path}"
    r = requests.get(url, params={"format": "json"}, headers=DK_HEADERS, timeout=timeout)
    r.raise_for_status()
    return r.json()

@app.get("/api/draftkings/props")
async def get_dk_props():
    cached = cache_get("dk_props", ttl=900)
    if cached:
        return cached

    # Step 1: discover which subcategory IDs cover our target stat types
    try:
        top = _dk_get(f"/eventgroups/{DK_NBA_GROUP}/categories/{DK_PROPS_CAT}")
    except Exception as e:
        raise HTTPException(502, f"DraftKings unavailable: {e}")

    eg = top.get("eventGroup", {})
    subcat_ids: list[tuple[int, str]] = []   # (subcategoryId, prop_type)
    for ocat in eg.get("offerCategories", []):
        for desc in ocat.get("offerSubcategoryDescriptors", []):
            name = desc.get("name", "")
            pt   = DK_STAT_MAP.get(name)
            if pt:
                subcat_ids.append((desc["subcategoryId"], pt))

    if not subcat_ids:
        logging.warning("DraftKings: no matching subcategories found")
        return {"rawProps": [], "source": "draftkings", "game_date": datetime.now().strftime("%A, %B %d"), "games_summary": []}

    # Step 2: fetch each subcategory in parallel
    def _fetch_subcat(args):
        subcat_id, prop_type = args
        try:
            return prop_type, _dk_get(f"/eventgroups/{DK_NBA_GROUP}/categories/{DK_PROPS_CAT}/subcategories/{subcat_id}")
        except Exception as e:
            logging.warning(f"DraftKings subcat {subcat_id} ({prop_type}): {e}")
            return prop_type, None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(6, len(subcat_ids))) as pool:
        results = list(pool.map(_fetch_subcat, subcat_ids))

    # Step 3: parse offers
    raw_props: list = []
    games_summary: list = []
    seen: set = set()
    seen_games: set = set()

    for prop_type, data in results:
        if not data:
            continue
        eg2 = data.get("eventGroup", {})

        # Build event → team map
        events_by_id: dict = {}
        for evt in eg2.get("events", []):
            eid = evt.get("eventId")
            events_by_id[eid] = {
                "home": evt.get("homeTeamAbbreviation", ""),
                "away": evt.get("awayTeamAbbreviation", ""),
                "scheduled_at": evt.get("startDate", ""),
            }

        for ocat in eg2.get("offerCategories", []):
            for desc in ocat.get("offerSubcategoryDescriptors", []):
                sub = desc.get("offerSubcategory") or {}
                for offer_list in sub.get("offers", []):
                    # Each offer_list = [over_outcome, under_outcome] for one player
                    player_name = None
                    line = None
                    over_odds = -110
                    under_odds = -110
                    event_id = None

                    for outcome in offer_list:
                        if player_name is None:
                            player_name = outcome.get("participant") or outcome.get("label")
                        if line is None:
                            line = outcome.get("line")
                        if event_id is None:
                            event_id = outcome.get("eventId")
                        raw_label = (outcome.get("label") or "").lower()
                        try:
                            odds = int(str(outcome.get("oddsAmerican", "-110")).replace("+", ""))
                        except (ValueError, TypeError):
                            odds = -110
                        if "over" in raw_label:
                            over_odds = odds
                        elif "under" in raw_label:
                            under_odds = odds

                    if not player_name or line is None:
                        continue

                    key = (player_name, prop_type)
                    if key in seen:
                        continue
                    seen.add(key)

                    game = events_by_id.get(event_id, {})
                    home = game.get("home", "")
                    away = game.get("away", "")
                    gkey = f"{away}@{home}"
                    if gkey not in seen_games and home and away:
                        seen_games.add(gkey)
                        games_summary.append({"home": home, "away": away, "scheduled_at": game.get("scheduled_at", "")})

                    raw_props.append({
                        "player_name": player_name,
                        "prop_type":   prop_type,
                        "line":        float(line),
                        "home":        home,
                        "away":        away,
                        "player_team": "",   # filled in by mergeSources from PP/UD
                        "position":    "G",
                        "over_odds":   over_odds,
                        "under_odds":  under_odds,
                        "bookmakers": [{"title": "DraftKings", "key": "draftkings",
                                        "line": float(line), "over_odds": over_odds, "under_odds": under_odds}],
                        "avg_last_10": None, "avg_last_5": None,
                        "hit_rate_last_10": None, "projection": None,
                        "edge": None, "confidence_score": 5,
                        "streak_info": None, "last_10_games": None, "game_logs_last_10": None,
                    })

    result = {
        "game_date":     datetime.now().strftime("%A, %B %d"),
        "games_summary": games_summary,
        "rawProps":      raw_props,
        "source":        "draftkings",
    }
    cache_set("dk_props", result)
    logging.info(f"DraftKings: scraped {len(raw_props)} props")
    return result


# ── /api/free-props  (PrizePicks + Underdog merged, deduped, best line) ────────
@app.get("/api/free-props")
async def get_free_props():
    cached = cache_get("free_props", ttl=900)
    if cached:
        return cached

    pp_data, ud_data = {}, {}

    try:
        pp_res = await get_prizepicks_props()
        pp_data = pp_res if isinstance(pp_res, dict) else {}
    except Exception:
        pass

    try:
        ud_res = await get_underdog_props()
        ud_data = ud_res if isinstance(ud_res, dict) else {}
    except Exception:
        pass

    # Merge props: key = (player_name, prop_type)
    merged: dict = {}

    def add_props(source_data):
        for prop in source_data.get("rawProps", []):
            key = (prop["player_name"], prop["prop_type"])
            if key not in merged:
                merged[key] = {**prop, "bookmakers": list(prop.get("bookmakers", []))}
            else:
                # Add bookmaker entry and average the lines
                existing = merged[key]
                existing["bookmakers"].extend(prop.get("bookmakers", []))
                # Use average line across sources
                lines = [b["line"] for b in existing["bookmakers"] if b.get("line") is not None]
                if lines:
                    existing["line"] = round(sum(lines) / len(lines) * 2) / 2  # round to nearest 0.5

    add_props(pp_data)
    add_props(ud_data)

    # Combine games_summary (dedupe by home+away pair)
    games_seen: set = set()
    games_summary = []
    for gs in (pp_data.get("games_summary") or []) + (ud_data.get("games_summary") or []):
        pair = (gs.get("home"), gs.get("away"))
        if pair not in games_seen:
            games_seen.add(pair)
            games_summary.append(gs)

    result = {
        "game_date": datetime.now().strftime("%A, %B %d"),
        "games_summary": games_summary,
        "rawProps": list(merged.values()),
        "source": "free_combined",
        "sources_used": ([("prizepicks" if pp_data.get("rawProps") else None), ("underdog" if ud_data.get("rawProps") else None)]),
    }
    cache_set("free_props", result)
    return result


# ── /api/parlays CRUD ─────────────────────────────────────────────────────────
def load_parlays() -> list:
    if PARLAYS_FILE.exists():
        try:
            return json.loads(PARLAYS_FILE.read_text())
        except Exception:
            return []
    return []

def save_parlays(parlays: list):
    PARLAYS_FILE.write_text(json.dumps(parlays, indent=2))

@app.get("/api/parlays")
async def list_parlays(request: Request):
    user_id = get_token_user_id(request)
    p = [x for x in load_parlays() if x.get("user_id") == user_id]
    p.sort(key=lambda x: x.get("created_date", ""), reverse=True)
    return p

@app.post("/api/parlays")
async def create_parlay(request: Request, parlay: dict):
    user_id = get_token_user_id(request)
    parlays = load_parlays()
    parlay["id"] = str(uuid.uuid4())
    parlay["user_id"] = user_id
    parlay["created_date"] = datetime.now().isoformat()
    parlays.append(parlay)
    save_parlays(parlays)
    return parlay

@app.put("/api/parlays/{parlay_id}")
async def update_parlay(request: Request, parlay_id: str, data: dict):
    owner_id = get_token_user_id(request)
    parlays = load_parlays()
    for i, p in enumerate(parlays):
        if p["id"] == parlay_id and p.get("user_id") == owner_id:
            parlays[i] = {**p, **data}
            save_parlays(parlays)
            return parlays[i]
    raise HTTPException(404, "Parlay not found")

@app.delete("/api/parlays/{parlay_id}")
async def delete_parlay(request: Request, parlay_id: str):
    user_id = get_token_user_id(request)
    save_parlays([p for p in load_parlays() if not (p["id"] == parlay_id and p.get("user_id") == user_id)])
    return {"ok": True}


# ── /api/scoreboard ───────────────────────────────────────────────────────────
@app.get("/api/scoreboard")
async def get_scoreboard():
    try:
        return _espn_get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard", timeout=15)
    except Exception as e:
        raise HTTPException(500, str(e))

def _espn_num(v):
    """'-142' → -142, 'o235.5' → 235.5, 'EVEN' → 100, junk → None."""
    if v is None:
        return None
    t = str(v).strip().lower().lstrip("ou")
    if t == "even":
        return 100
    try:
        f = float(t)
        return int(f) if f.is_integer() and abs(f) >= 100 else f
    except ValueError:
        return None


def _espn_games_with_odds() -> dict:
    """{gid: game} for today + tomorrow from ESPN, with DraftKings ML / spread / total when posted."""
    cached = cache_get("espn_games_odds", ttl=300)
    if cached is not None:
        return cached

    games = {}
    for offset in (0, 1):
        date_str = (datetime.now() + timedelta(days=offset)).strftime("%Y%m%d")
        try:
            sb = _espn_get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
                           {"dates": date_str, "limit": 20})
        except Exception as e:
            logging.warning(f"ESPN odds scoreboard {date_str}: {e}")
            continue
        for event in sb.get("events", []):
            comp = (event.get("competitions") or [{}])[0]
            side = {c.get("homeAway"): _espn_abbr(c.get("team", {}).get("abbreviation", "")) for c in comp.get("competitors", [])}
            home, away = side.get("home"), side.get("away")
            if not home or not away:
                continue
            gid = f"{away}@{home}"
            game = {"id": gid, "awayAbv": away, "homeAbv": home,
                    "commence_time": event.get("date", ""), "allBooks": []}
            odds = (comp.get("odds") or [None])[0]
            if odds:
                ml, ps, tot = odds.get("moneyline") or {}, odds.get("pointSpread") or {}, odds.get("total") or {}
                close = lambda grp, k: ((grp.get(k) or {}).get("close") or {})
                book = {
                    "key": "draftkings", "title": (odds.get("provider") or {}).get("name", "DraftKings"),
                    "ml_away": _espn_num(close(ml, "away").get("odds")),
                    "ml_home": _espn_num(close(ml, "home").get("odds")),
                    "spread_away": _espn_num(close(ps, "away").get("line")),
                    "spread_away_odds": _espn_num(close(ps, "away").get("odds")),
                    "spread_home": _espn_num(close(ps, "home").get("line")),
                    "spread_home_odds": _espn_num(close(ps, "home").get("odds")),
                    "total_line": _espn_num(close(tot, "over").get("line")) or odds.get("overUnder"),
                    "total_over_odds": _espn_num(close(tot, "over").get("odds")),
                    "total_under_odds": _espn_num(close(tot, "under").get("odds")),
                }
                game.update({
                    "moneyline": {"away": book["ml_away"], "home": book["ml_home"], "bookmaker": book["title"]},
                    "spread": {"away": book["spread_away"], "awayOdds": book["spread_away_odds"],
                               "home": book["spread_home"], "homeOdds": book["spread_home_odds"]},
                    "total": {"line": book["total_line"], "overOdds": book["total_over_odds"], "underOdds": book["total_under_odds"]},
                    "allBooks": [book],
                })
            games[gid] = game
    if games:
        cache_set("espn_games_odds", games)
    return games


@app.get("/api/odds/games")
async def get_game_odds(bookmakers: str = "draftkings,fanduel,betmgm,caesars,pointsbetus"):
    """Game moneyline, spread, and totals. Uses Odds API if key set, else returns game list only."""
    settings = load_settings()
    api_key = settings.get("odds_api_key", "")

    # Base game list (today + tomorrow) with DraftKings lines from ESPN — free, no key
    games_map = _espn_games_with_odds()

    if not api_key:
        return list(games_map.values())

    # Fetch real h2h/spreads/totals from The Odds API
    try:
        r = requests.get(
            "https://api.the-odds-api.com/v4/sports/basketball_nba/odds",
            params={
                "apiKey": api_key,
                "regions": "us",
                "markets": "h2h,spreads,totals",
                "oddsFormat": "american",
                "bookmakers": bookmakers,
            },
            timeout=20,
        )
        if r.status_code == 401:
            raise HTTPException(401, "Invalid Odds API key")
        r.raise_for_status()
        events = r.json()
    except HTTPException:
        raise
    except Exception as e:
        return list(games_map.values())  # fallback to no-odds list

    result = []
    for event in events:
        home_abv = TEAM_NAME_TO_ABV.get(event.get("home_team", ""), event.get("home_team", "")[:3].upper())
        away_abv = TEAM_NAME_TO_ABV.get(event.get("away_team", ""), event.get("away_team", "")[:3].upper())
        gid = f"{away_abv}@{home_abv}"

        all_books = []
        for bm in event.get("bookmakers", []):
            book_entry = {
                "key": bm["key"], "title": bm["title"],
                "ml_away": None, "ml_home": None,
                "spread_away": None, "spread_away_odds": None,
                "spread_home": None, "spread_home_odds": None,
                "total_line": None, "total_over_odds": None, "total_under_odds": None,
            }
            for market in bm.get("markets", []):
                mk = market["key"]
                for outcome in market.get("outcomes", []):
                    name = outcome.get("name", "")
                    price = outcome.get("price")
                    point = outcome.get("point")
                    if mk == "h2h":
                        if name == event.get("away_team"):
                            book_entry["ml_away"] = price
                        elif name == event.get("home_team"):
                            book_entry["ml_home"] = price
                    elif mk == "spreads":
                        if name == event.get("away_team"):
                            book_entry["spread_away"] = point
                            book_entry["spread_away_odds"] = price
                        elif name == event.get("home_team"):
                            book_entry["spread_home"] = point
                            book_entry["spread_home_odds"] = price
                    elif mk == "totals":
                        if name == "Over":
                            book_entry["total_line"] = point
                            book_entry["total_over_odds"] = price
                        elif name == "Under":
                            book_entry["total_under_odds"] = price
            all_books.append(book_entry)

        # Primary odds = first book
        primary = all_books[0] if all_books else {}
        result.append({
            "id": gid,
            "awayAbv": away_abv, "homeAbv": home_abv,
            "commence_time": event.get("commence_time", ""),
            "moneyline": {"away": primary.get("ml_away"), "home": primary.get("ml_home"), "bookmaker": primary.get("title")},
            "spread": {
                "away": primary.get("spread_away"), "awayOdds": primary.get("spread_away_odds"),
                "home": primary.get("spread_home"), "homeOdds": primary.get("spread_home_odds"),
            },
            "total": {"line": primary.get("total_line"), "overOdds": primary.get("total_over_odds"), "underOdds": primary.get("total_under_odds")},
            "allBooks": all_books,
        })

    # Fill in any games from Underdog not in Odds API
    result_ids = {g["id"] for g in result}
    for gid, g in games_map.items():
        if gid not in result_ids:
            result.append(g)

    result.sort(key=lambda g: g.get("commence_time") or "")
    return result


@app.get("/api/team-context")
async def get_team_context():
    """
    Returns team pace, defensive rating, today's injuries, back-to-back teams,
    and (if Odds API key is set) game spreads — everything the grading engine needs.
    """
    cached = cache_get("team_context", ttl=1800)
    if cached:
        return cached

    result = {"teams": {}, "injuries": {}, "back_to_back": [], "game_spreads": {}}

    # ── 2024-25 season fallback stats (used when NBA.com blocks cloud IPs) ───────
    # pos_def: defensive rating allowed vs each position category (G=guards, F=forwards, C=centers)
    # opp_ast/reb/3pm: opponent allows X per game (league avg: ast=25.3, reb=44.3, 3pm=13.9)
    # Higher opp_ast/reb/3pm = weaker defense against that stat = favors OVER
    TEAM_STATS_2025 = {
        "ATL": {"pace": 99.8,  "def_rating": 114.2, "off_rating": 114.8, "pos_def": {"G": 113.5, "F": 114.8, "C": 114.3}, "opp_ast": 27.1, "opp_reb": 45.2, "opp_3pm": 14.8},
        "BOS": {"pace": 100.2, "def_rating": 109.1, "off_rating": 122.2, "pos_def": {"G": 108.9, "F": 109.4, "C": 109.2}, "opp_ast": 22.4, "opp_reb": 43.1, "opp_3pm": 11.8},
        "BKN": {"pace": 97.8,  "def_rating": 116.8, "off_rating": 108.4, "pos_def": {"G": 117.2, "F": 116.5, "C": 116.9}, "opp_ast": 27.8, "opp_reb": 46.3, "opp_3pm": 15.2},
        "CHA": {"pace": 97.5,  "def_rating": 117.4, "off_rating": 108.1, "pos_def": {"G": 117.8, "F": 117.1, "C": 117.2}, "opp_ast": 27.4, "opp_reb": 45.8, "opp_3pm": 15.8},
        "CHI": {"pace": 98.9,  "def_rating": 113.7, "off_rating": 112.3, "pos_def": {"G": 113.2, "F": 114.1, "C": 113.5}, "opp_ast": 25.6, "opp_reb": 44.9, "opp_3pm": 14.2},
        "CLE": {"pace": 98.6,  "def_rating": 109.3, "off_rating": 116.4, "pos_def": {"G": 109.8, "F": 109.2, "C": 108.8}, "opp_ast": 22.8, "opp_reb": 42.8, "opp_3pm": 11.2},
        "DAL": {"pace": 98.2,  "def_rating": 112.1, "off_rating": 116.8, "pos_def": {"G": 112.4, "F": 111.8, "C": 112.2}, "opp_ast": 24.8, "opp_reb": 43.5, "opp_3pm": 13.5},
        "DEN": {"pace": 98.7,  "def_rating": 112.8, "off_rating": 117.9, "pos_def": {"G": 112.5, "F": 113.1, "C": 112.8}, "opp_ast": 25.2, "opp_reb": 44.1, "opp_3pm": 13.8},
        "DET": {"pace": 99.1,  "def_rating": 115.2, "off_rating": 111.7, "pos_def": {"G": 115.5, "F": 115.0, "C": 115.1}, "opp_ast": 26.4, "opp_reb": 46.2, "opp_3pm": 16.1},
        "GSW": {"pace": 99.3,  "def_rating": 113.6, "off_rating": 113.1, "pos_def": {"G": 113.2, "F": 113.8, "C": 114.1}, "opp_ast": 25.8, "opp_reb": 44.5, "opp_3pm": 14.4},
        "HOU": {"pace": 99.5,  "def_rating": 110.8, "off_rating": 114.2, "pos_def": {"G": 110.5, "F": 111.2, "C": 110.9}, "opp_ast": 24.2, "opp_reb": 43.2, "opp_3pm": 13.1},
        "IND": {"pace": 101.3, "def_rating": 113.9, "off_rating": 120.1, "pos_def": {"G": 114.2, "F": 113.6, "C": 113.8}, "opp_ast": 26.8, "opp_reb": 44.9, "opp_3pm": 14.9},
        "LAC": {"pace": 98.1,  "def_rating": 111.5, "off_rating": 112.7, "pos_def": {"G": 111.2, "F": 111.8, "C": 111.5}, "opp_ast": 24.4, "opp_reb": 42.5, "opp_3pm": 13.4},
        "LAL": {"pace": 98.8,  "def_rating": 111.9, "off_rating": 115.6, "pos_def": {"G": 111.6, "F": 112.2, "C": 111.8}, "opp_ast": 24.9, "opp_reb": 43.8, "opp_3pm": 13.7},
        "MEM": {"pace": 99.6,  "def_rating": 113.5, "off_rating": 112.8, "pos_def": {"G": 113.2, "F": 113.8, "C": 113.4}, "opp_ast": 25.5, "opp_reb": 44.4, "opp_3pm": 14.1},
        "MIA": {"pace": 97.9,  "def_rating": 112.7, "off_rating": 110.4, "pos_def": {"G": 108.5, "F": 113.2, "C": 113.9}, "opp_ast": 23.1, "opp_reb": 43.4, "opp_3pm": 11.9},
        "MIL": {"pace": 100.1, "def_rating": 112.4, "off_rating": 116.3, "pos_def": {"G": 112.1, "F": 112.7, "C": 112.3}, "opp_ast": 25.3, "opp_reb": 44.3, "opp_3pm": 13.9},
        "MIN": {"pace": 97.3,  "def_rating": 110.2, "off_rating": 112.9, "pos_def": {"G": 109.1, "F": 110.0, "C": 110.5}, "opp_ast": 23.5, "opp_reb": 43.2, "opp_3pm": 13.0},
        "NOP": {"pace": 98.0,  "def_rating": 116.1, "off_rating": 109.3, "pos_def": {"G": 115.9, "F": 116.3, "C": 116.0}, "opp_ast": 27.2, "opp_reb": 46.8, "opp_3pm": 14.9},
        "NYK": {"pace": 96.8,  "def_rating": 111.2, "off_rating": 117.1, "pos_def": {"G": 111.5, "F": 110.5, "C": 110.9}, "opp_ast": 24.6, "opp_reb": 43.7, "opp_3pm": 13.3},
        "OKC": {"pace": 101.4, "def_rating": 106.8, "off_rating": 119.7, "pos_def": {"G": 106.2, "F": 107.1, "C": 107.3}, "opp_ast": 22.1, "opp_reb": 42.6, "opp_3pm": 12.4},
        "ORL": {"pace": 98.2,  "def_rating": 108.4, "off_rating": 110.6, "pos_def": {"G": 108.8, "F": 107.8, "C": 107.2}, "opp_ast": 22.3, "opp_reb": 43.0, "opp_3pm": 12.1},
        "PHI": {"pace": 98.5,  "def_rating": 114.7, "off_rating": 112.8, "pos_def": {"G": 114.5, "F": 115.0, "C": 114.8}, "opp_ast": 26.9, "opp_reb": 45.1, "opp_3pm": 14.7},
        "PHX": {"pace": 99.4,  "def_rating": 115.5, "off_rating": 113.2, "pos_def": {"G": 115.1, "F": 115.8, "C": 115.9}, "opp_ast": 27.5, "opp_reb": 43.3, "opp_3pm": 15.6},
        "POR": {"pace": 99.2,  "def_rating": 116.4, "off_rating": 110.9, "pos_def": {"G": 116.8, "F": 116.5, "C": 115.6}, "opp_ast": 28.1, "opp_reb": 45.6, "opp_3pm": 16.8},
        "SAC": {"pace": 100.8, "def_rating": 114.9, "off_rating": 116.1, "pos_def": {"G": 115.2, "F": 114.6, "C": 114.8}, "opp_ast": 27.0, "opp_reb": 45.0, "opp_3pm": 15.3},
        "SAS": {"pace": 98.4,  "def_rating": 115.1, "off_rating": 110.3, "pos_def": {"G": 115.4, "F": 115.0, "C": 115.2}, "opp_ast": 27.3, "opp_reb": 45.4, "opp_3pm": 15.8},
        "TOR": {"pace": 98.3,  "def_rating": 116.2, "off_rating": 109.8, "pos_def": {"G": 116.5, "F": 116.0, "C": 116.1}, "opp_ast": 27.6, "opp_reb": 45.2, "opp_3pm": 15.9},
        "UTA": {"pace": 99.0,  "def_rating": 116.8, "off_rating": 109.1, "pos_def": {"G": 116.4, "F": 117.2, "C": 116.9}, "opp_ast": 27.8, "opp_reb": 46.1, "opp_3pm": 16.2},
        "WAS": {"pace": 99.7,  "def_rating": 118.2, "off_rating": 107.6, "pos_def": {"G": 118.5, "F": 118.0, "C": 117.8}, "opp_ast": 28.8, "opp_reb": 47.1, "opp_3pm": 17.1},
    }

    # ── Team advanced stats (pace + defensive rating) ──────────────────────────
    try:
        data = nba_stats_get("leaguedashteamstats", {
            "PerMode": "PerGame", "Season": current_season(),
            "SeasonType": "Regular Season", "LeagueID": "00",
            "MeasureType": "Advanced",
            "PaceAdjust": "N", "PlusMinus": "N", "Rank": "N",
            "Outcome": "", "Location": "", "Month": "0", "SeasonSegment": "",
            "DateFrom": "", "DateTo": "", "OpponentTeamID": "0",
            "VsConference": "", "VsDivision": "", "GameSegment": "",
            "Period": "0", "LastNGames": "0",
        })
        for t in parse_result_set(data, "LeagueDashTeamStats"):
            abbr = t.get("TEAM_ABBREVIATION", "")
            if abbr:
                result["teams"][abbr] = {
                    "pace":       round(float(t.get("PACE")       or 0), 1),
                    "def_rating": round(float(t.get("DEF_RATING") or 0), 1),
                    "off_rating": round(float(t.get("OFF_RATING") or 0), 1),
                }
    except Exception:
        pass

    # Fall back to hardcoded 2024-25 values for any team not returned by the API
    for abbr, stats in TEAM_STATS_2025.items():
        if abbr not in result["teams"]:
            result["teams"][abbr] = stats

    # ── NBA CDN injury report ──────────────────────────────────────────────────
    def _parse_injury_entries(data):
        """Extract team-injury entries from multiple known NBA CDN JSON shapes."""
        # Root-level list
        if isinstance(data, list):
            return data
        # Common wrapper keys
        for key in ("data", "injuryData", "injuries", "players"):
            val = data.get(key)
            if isinstance(val, list) and val:
                return val
        # Nested under "payload" or similar
        for key in ("payload", "result", "resultSets"):
            nested = data.get(key)
            if isinstance(nested, dict):
                for sub in ("injuries", "data", "injuryData"):
                    val = nested.get(sub)
                    if isinstance(val, list) and val:
                        return val
        return []

    for url in [
        "https://cdn.nba.com/static/json/staticData/injuries.json",
        "https://cdn.nba.com/static/json/liveData/injuries/injuries.json",
    ]:
        try:
            r = requests.get(url, headers=NBA_LIVE_HEADERS, timeout=10)
            if not r.ok:
                continue
            data = r.json()
            entries = _parse_injury_entries(data)
            for item in entries:
                # Shape A: { teamAbbreviation, players: [{playerName, status, comment}] }
                team_abbr = (item.get("teamAbbreviation") or item.get("teamAbbr") or item.get("team") or "").upper()
                players_list = item.get("players") or item.get("injuries") or []
                for p in players_list:
                    name   = (p.get("playerName") or p.get("name") or p.get("player") or "").strip()
                    status = (p.get("status") or p.get("injuryStatus") or p.get("injury_status") or "").lower()
                    if name and ("out" in status or "doubtful" in status):
                        result["injuries"][name] = {
                            "status": status,
                            "team": team_abbr,
                            "reason": p.get("comment") or p.get("description") or p.get("reason") or "",
                        }
            if result["injuries"] or entries:
                logging.info(f"Injury report loaded: {len(result['injuries'])} players from {url}")
                break
        except Exception as e:
            logging.warning(f"Injury fetch failed for {url}: {e}")
            continue

    # ── Back-to-back detection (teams playing yesterday) ──────────────────────
    try:
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
        r = requests.get(
            f"https://cdn.nba.com/static/json/liveData/scoreboard/scoreboard_{yesterday}_00.json",
            headers=NBA_LIVE_HEADERS, timeout=10,
        )
        if r.ok:
            for g in r.json().get("scoreboard", {}).get("games", []):
                result["back_to_back"].append(g.get("homeTeam", {}).get("teamTricode", ""))
                result["back_to_back"].append(g.get("awayTeam", {}).get("teamTricode", ""))
            result["back_to_back"] = [t for t in result["back_to_back"] if t]
    except Exception:
        pass

    # ── Game spreads from Odds API (if key is set) ─────────────────────────────
    try:
        settings = load_settings()
        api_key  = settings.get("odds_api_key", "")
        if api_key:
            r = requests.get(
                "https://api.the-odds-api.com/v4/sports/basketball_nba/odds",
                params={"apiKey": api_key, "regions": "us", "markets": "spreads",
                        "oddsFormat": "american"},
                timeout=15,
            )
            if r.ok:
                for event in r.json():
                    home_abv = TEAM_NAME_TO_ABV.get(event.get("home_team", ""),
                               event.get("home_team", "")[:3].upper())
                    away_abv = TEAM_NAME_TO_ABV.get(event.get("away_team", ""),
                               event.get("away_team", "")[:3].upper())
                    gid = f"{away_abv}@{home_abv}"
                    for bm in event.get("bookmakers", [])[:1]:
                        for market in bm.get("markets", []):
                            if market["key"] != "spreads":
                                continue
                            for outcome in market.get("outcomes", []):
                                if outcome.get("name") == event.get("home_team"):
                                    result["game_spreads"][gid] = outcome.get("point", 0)
    except Exception:
        pass

    cache_set("team_context", result)
    return result


# ── Auth models ───────────────────────────────────────────────────────────────
class RegisterRequest(BaseModel):
    email: str
    password: str
    full_name: str = ""


class LoginRequest(BaseModel):
    email: str
    password: str


class UpdateProfileRequest(BaseModel):
    preferred_name: Optional[str] = None
    full_name: Optional[str] = None
    favorite_players: Optional[list] = None


def _user_public(u: dict) -> dict:
    return {k: u[k] for k in ("id", "email", "full_name", "preferred_name", "favorite_players") if k in u}


@app.post("/api/auth/register")
async def auth_register(body: RegisterRequest):
    email = body.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(400, "Invalid email address")
    if len(body.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    users = load_users()
    if any(u["email"] == email for u in users.values()):
        raise HTTPException(409, "An account with this email already exists")
    user_id = str(uuid.uuid4())
    user = {
        "id": user_id,
        "email": email,
        "password_hash": hash_password(body.password),
        "full_name": body.full_name.strip() or email.split("@")[0],
        "preferred_name": "",
        "favorite_players": [],
        "created_at": datetime.utcnow().isoformat(),
    }
    users[user_id] = user
    save_users(users)
    return {"token": create_token(user_id), "user": _user_public(user)}


@app.post("/api/auth/login")
async def auth_login(body: LoginRequest):
    email = body.email.strip().lower()
    users = load_users()
    user = next((u for u in users.values() if u["email"] == email), None)
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    return {"token": create_token(user["id"]), "user": _user_public(user)}


@app.get("/api/auth/me")
async def auth_me(request: Request):
    user_id = get_token_user_id(request)
    users = load_users()
    user = users.get(user_id)
    if not user:
        raise HTTPException(404, "User not found")
    return _user_public(user)


@app.put("/api/auth/me")
async def auth_update_me(request: Request, body: UpdateProfileRequest):
    user_id = get_token_user_id(request)
    users = load_users()
    user = users.get(user_id)
    if not user:
        raise HTTPException(404, "User not found")
    if body.preferred_name is not None:
        user["preferred_name"] = body.preferred_name
    if body.full_name is not None:
        user["full_name"] = body.full_name
    if body.favorite_players is not None:
        user["favorite_players"] = body.favorite_players
    users[user_id] = user
    save_users(users)
    return _user_public(user)


# ── /api/prop-history CRUD ────────────────────────────────────────────────────
def load_prop_history() -> list:
    if PROP_HISTORY_FILE.exists():
        try:
            return json.loads(PROP_HISTORY_FILE.read_text())
        except Exception:
            return []
    return []

def save_prop_history(entries: list):
    PROP_HISTORY_FILE.write_text(json.dumps(entries, indent=2))

@app.get("/api/prop-history")
async def list_prop_history(request: Request):
    user_id = get_token_user_id(request)
    entries = [x for x in load_prop_history() if x.get("user_id") == user_id]
    entries.sort(key=lambda x: x.get("created_date", ""), reverse=True)
    return entries

@app.post("/api/prop-history")
async def create_prop_history_entry(request: Request, entry: dict):
    user_id = get_token_user_id(request)
    entries = load_prop_history()
    game_date = entry.get("game_date", datetime.now().strftime("%Y-%m-%d"))
    # Dedup: same user + player + prop_type + date
    existing = next((e for e in entries
                     if e.get("user_id") == user_id
                     and e.get("player_name") == entry.get("player_name")
                     and e.get("prop_type") == entry.get("prop_type")
                     and e.get("game_date") == game_date), None)
    if existing:
        return existing
    entry["id"] = str(uuid.uuid4())
    entry["user_id"] = user_id
    entry["game_date"] = game_date
    entry["created_date"] = datetime.now().isoformat()
    entry["result"] = "pending"
    entries.append(entry)
    save_prop_history(entries)
    return entry

@app.put("/api/prop-history/{entry_id}")
async def update_prop_history_entry(request: Request, entry_id: str, data: dict):
    user_id = get_token_user_id(request)
    entries = load_prop_history()
    for i, e in enumerate(entries):
        if e["id"] == entry_id and e.get("user_id") == user_id:
            entries[i] = {**e, **data}
            save_prop_history(entries)
            return entries[i]
    raise HTTPException(404, "Entry not found")

@app.delete("/api/prop-history/{entry_id}")
async def delete_prop_history_entry(request: Request, entry_id: str):
    user_id = get_token_user_id(request)
    save_prop_history([e for e in load_prop_history()
                       if not (e["id"] == entry_id and e.get("user_id") == user_id)])
    return {"ok": True}

@app.post("/api/prop-history/settle")
async def settle_prop_history(request: Request):
    """Auto-settle pending prop history entries using stored game logs."""
    from concurrent.futures import ThreadPoolExecutor
    user_id = get_token_user_id(request)
    entries = load_prop_history()
    today = datetime.now().strftime("%Y-%m-%d")
    pending = [e for e in entries
               if e.get("user_id") == user_id
               and e.get("result") == "pending"
               and e.get("game_date", "9999") < today]
    if not pending:
        return {"settled": 0, "message": "No pending entries to settle"}

    players = list({e["player_name"] for e in pending})
    def get_logs(name):
        try:
            return name, fetch_game_logs(name) or []
        except Exception:
            return name, []

    player_logs = {}
    with ThreadPoolExecutor(max_workers=min(5, len(players))) as pool:
        for name, logs in pool.map(get_logs, players):
            player_logs[name] = logs

    pending_ids = {e["id"] for e in pending}
    settled_count = 0
    for i, entry in enumerate(entries):
        if entry.get("id") not in pending_ids:
            continue
        logs = player_logs.get(entry["player_name"], [])
        game_date = entry.get("game_date", "")
        prop_type = entry.get("prop_type", "")
        line = float(entry.get("line", 0))
        direction = entry.get("direction", "OVER")
        matching = next((g for g in logs if game_date in (g.get("GAME_DATE") or "")), None)
        if matching:
            actual = stat_value(matching, prop_type)
            result = "hit" if (direction == "OVER" and actual > line) or (direction == "UNDER" and actual <= line) else "miss"
            entries[i] = {**entry, "result": result, "actual_value": actual}
            settled_count += 1

    save_prop_history(entries)
    return {"settled": settled_count, "total_pending": len(pending)}


@app.get("/health")
async def health():
    return {"status": "ok"}
