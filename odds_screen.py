#!/usr/bin/env python3
"""Open source positive EV and arbitrage screen you run yourself.

One file, Python 3.9+, standard library only. MIT licence. No telemetry: the
only host this program talks to is the odds API you point it at.
"""
import argparse
import getpass
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

__version__ = "0.1.0"
DEFAULT_BASE = "https://parlay-api.com/v1"
SIGNUP_URL = "https://parlay-api.com/signup"
FREE_PLAN_CREDITS = 1000
PROP_LIMIT = 10000  # the most rows one props request returns
PROPS_PER_APP = 150  # rows shown per pick'em app, so one app never crowds out another
MAX_UNCHANGED = 900  # seconds a game line may stay unchanged and still be scored
KEY_VARS = ("PARLAY_API_KEY", "PARLAYAPI_KEY")  # read for the default API only
SANDBOX_PREFIXES = ("basketball_", "americanfootball_", "icehockey_", "baseball_", "soccer_", "tennis_")
PICKEM = {"prizepicks", "underdog", "sleeper", "pick6", "betr", "parlayplay", "dabble"}
EXCHANGES = {"kalshi", "polymarket", "novig", "prophetx", "sxbet"}
SPORTS = [
    "basketball_nba", "americanfootball_nfl", "icehockey_nhl", "baseball_mlb",
    "basketball_ncaab", "americanfootball_ncaaf", "basketball_wnba", "soccer_epl",
    "soccer_usa_mls", "soccer_uefa_champs_league", "mma_mixed_martial_arts",
    "tennis_atp", "tennis_wta",
]
DEFAULT_PROP_MARKETS = {
    "basketball": "player_points",  # three markets pass PROP_LIMIT on a full NBA night
    "americanfootball": "player_pass_yds,player_rush_yds,player_reception_yds",
    "icehockey": "player_shots_on_goal,player_points",
    "baseball": "batter_hits,batter_total_bases,pitcher_strikeouts",
}


# ---------------------------------------------------------------- odds maths

def to_decimal(price, fmt="american"):
    """Decimal odds, or None when the price cannot be a real price."""
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price):
        return None
    if fmt == "decimal":
        return float(price) if price > 1 else None
    if price >= 100:
        return 1 + price / 100.0
    if price <= -100:
        return 1 + 100.0 / -price
    return None


def to_american(decimal):
    if decimal >= 2:
        return int(round((decimal - 1) * 100))
    return int(round(-100 / (decimal - 1)))


def devig(decimals):
    """Proportional margin removal: fair probabilities that add up to 1."""
    implied = [1.0 / d for d in decimals]
    total = sum(implied)
    return [p / total for p in implied]


def parse_time(value):
    """Epoch seconds from ISO 8601, epoch seconds or epoch milliseconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    text = re.sub(r"\.\d+", "", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# ---------------------------------------------------------------- game lines

def _market_sets(event, market_key, fmt, now):
    """{line_key: {book_key: {outcome_label: quote}}} for one market of one game."""
    home = event.get("home_team")
    sets = {}
    for book in event.get("bookmakers") or []:
        key = book.get("key")
        if not key or key in PICKEM:
            continue
        for market in book.get("markets") or []:
            if market.get("key") != market_key:
                continue
            # The book's stamp says when its prices were last read. A market's own
            # stamp can mean "last changed", which would call a quiet line stale.
            stamp = parse_time(book.get("last_update") or market.get("last_update"))
            # Kept beside it: how long this market has shown the same price.
            changed = parse_time(market.get("last_update"))
            oldest = parse_time(market.get("oldest_price_ms"))  # one side is older than the stamp
            if oldest is not None:
                changed = oldest if changed is None else min(changed, oldest)
                stamp = stamp if stamp is None else min(stamp, changed)
            # topped_up: the API sent the book's last price again, so the book's time is no proof
            # that this price was read. Only the price's own stamp counts.
            reserved = bool(book.get("topped_up"))
            if reserved:
                stamp = changed
            lines = {}
            for o in market.get("outcomes") or []:
                name, dec = o.get("name"), to_decimal(o.get("price"), fmt)
                if not name or dec is None:
                    continue
                point = o.get("point")
                label = name
                line = None
                if market_key.endswith("spreads"):
                    if not isinstance(point, (int, float)) or home is None:
                        continue
                    line = point if name == home else -point
                    label = "%s %+g" % (name, point)
                elif market_key.endswith("totals"):
                    if not isinstance(point, (int, float)):
                        continue
                    line = point
                    label = "%s %g" % (name, point)
                lines.setdefault(line, {})[label] = {
                    "book": key,
                    "title": book.get("title") or key,
                    "decimal": dec,
                    "exchange": key in EXCHANGES,
                    "age": None if stamp is None else max(0, now - stamp),
                    "unchanged": None if changed is None else max(0, now - changed),
                    "reserved": reserved,
                }
            for line, quotes in lines.items():
                if len(quotes) < 2:
                    continue
                # A two way and a three way market never share a set.
                set_key = (line, tuple(sorted(quotes)))
                sets.setdefault(set_key, {})[key] = quotes
    return sets


def analyse_game(event, now, fmt="american", stale_after=180, min_books=3,
                 max_unchanged=MAX_UNCHANGED):
    """Best prices, no margin consensus, +EV and arbitrage for one game."""
    game = {
        "id": event.get("id"),
        "name": "%s at %s" % (event.get("away_team") or "?", event.get("home_team") or "?"),
        "start": parse_time(event.get("commence_time")),
        "markets": [],
    }
    started = game["start"] is not None and game["start"] <= now
    ev_rows, arbs = [], []
    keys = []
    for book in event.get("bookmakers") or []:
        for market in book.get("markets") or []:
            if market.get("key") and market["key"] not in keys:
                keys.append(market["key"])
    for market_key in keys:
        for (line, labels), books in _market_sets(event, market_key, fmt, now).items():
            def fresh(q):
                if q["age"] is None or q["age"] > stale_after:
                    return False
                return q["unchanged"] is None or q["unchanged"] <= max_unchanged

            for quotes_of_book in books.values():
                for q in quotes_of_book.values():
                    q["fresh"] = fresh(q)

            usable = {b: qs for b, qs in books.items() if all(fresh(q) for q in qs.values())}
            fair = {b: devig([qs[name]["decimal"] for name in labels]) for b, qs in usable.items()}
            consensus = None
            if len(fair) >= 2:
                consensus = [sum(f[i] for f in fair.values()) / len(fair) for i in range(len(labels))]
            outcomes = []
            for i, label in enumerate(labels):
                quotes = sorted((qs[label] for qs in books.values()),
                                key=lambda q: (not fresh(q), -q["decimal"]))
                best = quotes[0] if quotes and fresh(quotes[0]) else None
                outcomes.append({
                    "label": label,
                    "best": best,
                    "fair": None if consensus is None else consensus[i],
                    "quotes": quotes,
                })
            where = {"game": game["name"], "start": game["start"], "market": market_key,
                     "ways": len(labels)}
            game["markets"].append({"market": market_key, "line": line, "ways": len(labels),
                                    "books": len(books), "fresh_books": len(usable),
                                    "outcomes": outcomes})
            if started:
                continue
            for i, label in enumerate(labels):
                for book, qs in usable.items():
                    others = [f[i] for b, f in fair.items() if b != book]
                    if len(others) < min_books:
                        continue
                    p = sum(others) / len(others)
                    edge = p * qs[label]["decimal"] - 1
                    if edge > 0:
                        ev_rows.append(dict(where, label=label, ev=edge, fair=p,
                                            books=len(others), quote=qs[label]))
            best = [o["best"] for o in outcomes]
            if all(best) and len({q["book"] for q in best}) > 1:
                total = sum(1 / q["decimal"] for q in best)
                if total < 1:
                    arbs.append(dict(where, profit=1 / total - 1, legs=[
                        {"label": o["label"], "quote": o["best"],
                         "stake": 100 / o["best"]["decimal"] / total} for o in outcomes]))
    game["markets"].sort(key=lambda m: (m["market"], m["line"] if m["line"] is not None else 0))
    return game, ev_rows, arbs


# ---------------------------------------------------------------- props

def analyse_props(rows, now, stale_after=180, fmt="american", waited=0):
    """Pick'em lines next to sportsbook lines, with the books' no margin chance.

    Pick'em apps pay by entry type, so the prices on their rows are never used.
    """
    groups = {}
    for r in rows:
        player = r.get("player") or r.get("player_name")
        line = r.get("line")
        book = r.get("bookmaker") or r.get("source")
        if not player or not book or not isinstance(line, (int, float)):
            continue
        when = parse_time(r.get("commence_time"))
        if when is not None and when <= now:
            continue
        match = r.get("event_id") or r.get("canonical_event_id")
        if not match:
            day = None if when is None else int((when - 12 * 3600) // 86400)
            match = (day, tuple(sorted(t for t in (r.get("home_team"), r.get("away_team")) if t)))
        player = re.sub(r"\s*\([A-Z]{2,4}\)$", "", player.strip())  # "Name (WAS)" is "Name"
        g = groups.setdefault((player.lower(), r.get("market_key"), match), {
            "player": player, "market": r.get("market_key"), "pickem": [], "books": []})
        age = r.get("age_seconds")
        if isinstance(age, (int, float)):
            age += waited  # the reply's age was true when it was fetched
        else:
            stamp = parse_time(r.get("last_update") or r.get("last_update_ms"))
            age = None if stamp is None else max(0, now - stamp)
        changed = parse_time(r.get("last_update") or r.get("last_update_ms"))
        unchanged = None if changed is None else max(0, now - changed)
        entry = {"book": book, "line": line, "age": age, "unchanged": unchanged}
        if book in PICKEM:
            kind = str(r.get("odds_type") or r.get("offer_type") or "").lower()
            entry["kind"] = "" if kind in ("", "standard", "balanced", "none") else kind
            g["pickem"].append(entry)
        else:
            over = to_decimal(r.get("over_price"), fmt)
            under = to_decimal(r.get("under_price"), fmt)
            entry["over"], entry["under"] = over, under
            g["books"].append(entry)
    out = []
    for g in groups.values():
        newest = {}
        for b in sorted(g["books"], key=lambda e: float("inf") if e["age"] is None else e["age"]):
            newest.setdefault((b["book"], b["line"]), b)  # one vote per book and line
        g["books"] = list(newest.values())

        def fresh(e):
            return e["age"] is not None and e["age"] <= stale_after

        def from_even(e):
            """Smallest for a book's main line: two sides first, then closest to even."""
            if e["over"] and e["under"]:
                return (0, abs(devig([e["over"], e["under"]])[0] - 0.5))
            price = e["over"] or e["under"]
            return (1, abs(1 / price - 0.5) if price else 1)

        main = {}  # one line per book: a ladder of alternate lines is not many books
        for e in g["books"]:
            if fresh(e) and (e["book"] not in main or from_even(e) < from_even(main[e["book"]])):
                main[e["book"]] = e
        lines = sorted(e["line"] for e in main.values())

        for pick in g["pickem"]:
            same = [b for b in g["books"]
                    if b["line"] == pick["line"] and b["over"] and b["under"] and fresh(b)]
            fair_over = None
            if same:
                fair_over = sum(devig([b["over"], b["under"]])[0] for b in same) / len(same)
            median = None
            if lines:
                mid = len(lines) // 2
                median = lines[mid] if len(lines) % 2 else (lines[mid - 1] + lines[mid]) / 2
            if median is None:
                continue
            out.append({
                "player": g["player"], "market": g["market"], "app": pick["book"],
                "line": pick["line"], "kind": pick["kind"], "age": pick["age"],
                "unchanged": pick["unchanged"],
                "stale": not fresh(pick), "fair_over": fair_over, "books": len(same),
                "book_line": median, "gap": median - pick["line"],
            })
    # Fresh, comparable, and furthest from a coin flip first.
    # Apps pay their special lines differently, so standard lines come first.
    out.sort(key=lambda x: (x["stale"], x["fair_over"] is None, bool(x["kind"]), x["books"] < 3,
                            -abs((x["fair_over"] or 0.5) - 0.5), -abs(x["gap"])))
    return out


def analyse(odds, props, now, fmt="american", stale_after=180, min_books=3, props_waited=0,
            max_unchanged=MAX_UNCHANGED, props_cut=False):
    games, ev_rows, arbs = [], [], []
    for event in odds or []:
        g, e, a = analyse_game(event, now, fmt, stale_after, min_books, max_unchanged)
        games.append(g)
        ev_rows += e
        arbs += a
    games.sort(key=lambda g: g["start"] or 0)
    ev_rows.sort(key=lambda x: -x["ev"])
    arbs.sort(key=lambda x: -x["profit"])
    rows = props.get("props", []) if isinstance(props, dict) else (props or [])
    shown, apps = [], {}
    for row in analyse_props(rows, now, stale_after, fmt, props_waited):
        apps[row["app"]] = apps.get(row["app"], 0) + 1
        if apps[row["app"]] <= PROPS_PER_APP:
            shown.append(row)
    return {"games": games, "ev": ev_rows[:200], "arbs": arbs[:100],
            "props": shown, "prop_apps": apps,
            "prop_rows": len(rows), "props_cut": props_cut or len(rows) >= PROP_LIMIT}


# ---------------------------------------------------------------- local files

def config_dir():
    root = os.environ.get("ODDS_SCREEN_HOME")
    if root:
        return Path(root)
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "odds-screen"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "odds-screen"


def write_private(path, text):
    """Write a file only its owner can read, without a readable moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".%d.tmp" % os.getpid())
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


def key_path(base):
    """One key file per API host, so a key is never sent to a different host."""
    host = urllib.parse.urlsplit(base).netloc.lower()
    return config_dir() / ("key-" + re.sub(r"[^a-z0-9.-]", "_", host))


def is_default_api(base):
    parts = urllib.parse.urlsplit(base)
    return parts.scheme == "https" and parts.netloc.lower() == urllib.parse.urlsplit(DEFAULT_BASE).netloc


def load_key(base):
    """PARLAY_API_KEY for the default API only; otherwise the key saved for that host.

    A generic name such as ODDS_API_KEY is never read: it often holds another
    provider's key, which must not be sent anywhere else.
    """
    if is_default_api(base):
        for name in KEY_VARS:
            env = os.environ.get(name, "").strip()
            if env:
                return env
    try:
        return key_path(base).read_text().strip() or None
    except OSError:
        return None


class BudgetError(Exception):
    pass


class Budget:
    """Credits this program may spend per calendar month (UTC), kept on disk.

    A charge is written before the request leaves, so a crash or a lost reply
    can only make the count too high, never too low.
    """

    def __init__(self, limit, path=None):
        self.limit = limit
        self.path = path or config_dir() / "spent.json"
        self._lock = threading.Lock()

    @contextmanager
    def _locked(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock = self.path.with_name(self.path.name + ".lock")
            deadline = time.time() + 5
            while True:
                try:
                    os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL, 0o600))
                    break
                except FileExistsError:
                    if time.time() > deadline:
                        raise BudgetError("Another copy holds %s. Close it, or delete that file." % lock)
                    time.sleep(0.05)
            try:
                yield
            finally:
                os.unlink(str(lock))

    def _read(self):
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        try:
            data = json.loads(self.path.read_text())
            if data["month"] == month:
                return month, int(data["spent"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            raise BudgetError("Cannot read %s. Nothing is spent until you fix or delete it." % self.path)
        return month, 0

    def spent(self):
        return self._read()[1]

    def reserve(self, cost):
        with self._locked():
            month, spent = self._read()
            if spent + cost > self.limit:
                raise BudgetError("Budget reached: %d of %d credits used this month, this needs %d."
                                  % (spent, self.limit, cost))
            write_private(self.path, json.dumps({"month": month, "spent": spent + cost}))

    def adjust(self, delta):
        with self._locked():
            month, spent = self._read()
            write_private(self.path, json.dumps({"month": month, "spent": max(0, spent + delta)}))


# ---------------------------------------------------------------- API client

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect must never carry the key somewhere else


def _server_reason(error, key):
    """The API's own words for a refusal (when the credits reset, which value is wrong)."""
    try:
        detail = json.loads(error.read(65536).decode("utf-8"))["detail"]
        text = detail["message"] if isinstance(detail, dict) else detail
        if not isinstance(text, str):
            return ""
    except Exception:  # no body, or another API's shape
        return ""
    if key:  # another API may echo it back
        text = text.replace(key, "***").replace(urllib.parse.quote_plus(key), "***")
    text = " ".join(text.split())
    if len(text) > 2000:  # cut between words: half a payment link is worse than none
        text = text[:2000].rsplit(" ", 1)[0] + " ..."
    return text


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, base, key=None, key_query=None, timeout=25):
        parts = urllib.parse.urlsplit(base)
        local = parts.hostname in ("127.0.0.1", "localhost", "::1")
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise ValueError("--api-base must start with https://")
        self.base = base.rstrip("/")
        self.key = key
        self.key_query = key_query
        self.timeout = timeout
        self.opener = urllib.request.build_opener(_NoRedirect)

    def get(self, path, params):
        headers = {"Accept": "application/json", "User-Agent": "odds-screen/" + __version__}
        params = dict(params)
        if self.key:
            if self.key_query:
                params[self.key_query] = self.key
            else:
                headers["X-API-Key"] = self.key
        url = self.base + path + "?" + urllib.parse.urlencode(params, safe=",")
        try:
            with self.opener.open(urllib.request.Request(url, headers=headers), timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8")), r.headers
        except urllib.error.HTTPError as e:
            hint = {401: "The key was not accepted. Run again with --login.",
                    403: "Refused: no credits left, or your plan does not include this.",
                    404: "This API has no such endpoint or sport.",
                    429: "Too many requests. Wait before refreshing."}.get(e.code, "The API answered with an error.")
            if e.code in (400, 402, 403, 422, 429):
                hint = _server_reason(e, self.key) or hint
            raise ApiError(e.code, "HTTP %d. %s" % (e.code, hint))
        except (urllib.error.URLError, OSError, ValueError) as e:
            # Never include the URL: it can hold the key.
            raise ApiError(None, "Could not read the API (%s)." % type(e).__name__)


def request_cost(kind, markets, regions):
    """Credits for one request: odds cost markets x regions, props cost 3."""
    if kind == "props":
        return 3
    return len([m for m in markets.split(",") if m]) * len([r for r in regions.split(",") if r])


def refreshes(credits, cost):
    return credits // cost if cost else 0


class Screen:
    def __init__(self, api, budget, demo=False, regions="us", markets="h2h,spreads,totals",
                 prop_markets=None, stale_after=180, min_books=3, example=False, min_interval=10,
                 max_unchanged=MAX_UNCHANGED):
        self.api, self.budget = api, budget
        self.demo, self.example = demo, example
        self.regions, self.markets = regions, markets
        self.prop_markets = prop_markets
        self.stale_after, self.min_books = stale_after, min_books
        self.min_interval = min_interval
        self.max_unchanged = max_unchanged
        self.default_api = is_default_api(getattr(api, "base", DEFAULT_BASE))
        self.errors = {}  # sport -> why the last refresh failed, until one succeeds
        self._lock = threading.Lock()
        self._cache = {}

    @property
    def free(self):
        return self.demo or self.example

    def costs(self, props):
        if self.free:
            return 0
        return request_cost("odds", self.markets, self.regions) + (request_cost("props", "", "") if props else 0)

    def _paid_get(self, path, params, cost):
        if not self.free:
            self.budget.reserve(cost)
        try:
            data, headers = self.api.get(path, params)
        except ApiError as e:
            # These statuses are refused before billing. Anything else may have been billed.
            if not self.free and e.status in (400, 401, 402, 403, 404, 422, 429):
                self.budget.adjust(-cost)
            raise
        if not self.free:
            actual = str(headers.get("x-requests-last", ""))
            if actual.isdigit() and int(actual) != cost:
                self.budget.adjust(int(actual) - cost)
        offset = 0.0
        try:
            offset = parsedate_to_datetime(headers["date"]).timestamp() - time.time()
        except (TypeError, ValueError, KeyError):
            pass
        remaining = str(headers.get("x-requests-remaining", ""))
        more = str(headers.get("x-result-has-more", "")).lower() == "true"
        return data, offset, int(remaining) if remaining.isdigit() else None, more

    def refresh(self, sport, props=False):
        if not re.match(r"^[a-z0-9_]{2,60}$", sport):
            raise ApiError(400, "That is not a sport key.")
        with self._lock:
            try:
                if self._fetch(sport, props):
                    self.errors.pop(sport, None)
            except (ApiError, BudgetError) as e:
                self.errors[sport] = str(e)
                raise
            except Exception as e:  # a reply in another shape
                self.errors[sport] = "Could not read that reply (%s)." % type(e).__name__
                raise

    def _fetch(self, sport, props):
        """Fetch what is older than min_interval. False when nothing was."""
        entry = self._cache.setdefault(sport, {"odds": None, "props": None, "at": 0, "props_at": 0,
                                               "offset": 0, "remaining": None, "props_cut": False})
        # A second click, or a retry after props failed, must not buy the same reply twice.
        want_odds = time.time() - entry["at"] >= self.min_interval
        want_props = props and time.time() - entry["props_at"] >= self.min_interval
        if not want_odds and not want_props:
            return False
        if self.example:
            odds, rows = example_board(sport, time.time())
            entry.update(odds=odds, props=rows, at=time.time(), props_at=time.time())
            return True
        prefix = "/sandbox/sports/" if self.demo else "/sports/"
        if want_odds:
            params = {"regions": self.regions, "markets": self.markets, "oddsFormat": "american"}
            data, offset, left, _ = self._paid_get(prefix + sport + "/odds", params,
                                                   request_cost("odds", self.markets, self.regions))
            if not isinstance(data, list):
                raise ApiError(None, "The odds reply was not a list of games.")
            if self.demo:  # the sandbox invents Kalshi prices for games we have none for
                data = [dict(g, bookmakers=[b for b in g.get("bookmakers") or [] if b.get("key") != "kalshi"])
                        for g in data]
            entry.update(odds=data, offset=offset, remaining=left, at=time.time())
        if want_props:
            wanted = self.prop_markets or DEFAULT_PROP_MARKETS.get(sport.split("_")[0], "")
            params = {"oddsFormat": "american", "limit": PROP_LIMIT}
            if wanted:
                params["markets"] = wanted
            data, offset, left, more = self._paid_get(prefix + sport + "/props", params, 3)
            if self.demo:
                rows = data.get("props", []) if isinstance(data, dict) else data
                data = [r for r in rows if r.get("bookmaker") != "kalshi"]
            entry.update(props=data, props_at=time.time(), props_cut=more)
            if left is not None:
                entry["remaining"] = left
        return True

    def state(self, sport):
        entry = self._cache.get(sport)
        monthly_cost = request_cost("odds", self.markets, self.regions)
        sports = [s for s in SPORTS if not self.demo or s.startswith(SANDBOX_PREFIXES)]
        out = {
            "mode": "example" if self.example else "demo" if self.demo else "live",
            "sports": sports if sport in sports else [sport] + sports,
            "error": self.errors.get(sport),
            "sport": sport,
            "stale_after": self.stale_after,
            "budget": {
                "limit": self.budget.limit, "spent": self.budget.spent(),
                "cost": self.costs(False), "cost_props": self.costs(True),
                "free_plan": FREE_PLAN_CREDITS if self.default_api else None,
                "free_refreshes": refreshes(FREE_PLAN_CREDITS, monthly_cost),
                "free_refreshes_props": refreshes(FREE_PLAN_CREDITS, monthly_cost + 3),
                "remaining": entry and entry["remaining"],
                "markets": self.markets, "regions": self.regions,
            },
            "fetched_ago": None,
            "board": None,
        }
        if entry and entry["odds"] is not None:
            now = time.time() + entry["offset"]
            out["fetched_ago"] = max(0, time.time() - entry["at"])
            out["board"] = analyse(entry["odds"], entry["props"], now, "american",
                                   self.stale_after, self.min_books,
                                   time.time() - (entry["props_at"] or time.time()),
                                   self.max_unchanged, entry["props_cut"])
        return out


# ---------------------------------------------------------------- example data

def example_board(sport, now):
    """A small invented board (no real teams, players or prices) for trying the screen offline."""
    def iso(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    books = ["book_a", "book_b", "book_c", "book_d", "book_e"]

    def book(key, ml, spread, total, age):
        # Two books also show a price that has not moved for a while: one scored, one too long.
        quiet = {"book_d": 340, "book_b": 1500}.get(key, 0)
        out = {"key": key, "title": key.replace("_", " ").title(), "last_update": iso(now - age), "markets": [
            {"key": "h2h", "outcomes": [{"name": home, "price": ml[0]}, {"name": away, "price": ml[1]}]},
            {"key": "spreads", "outcomes": [{"name": home, "point": -3.5, "price": spread[0]},
                                            {"name": away, "point": 3.5, "price": spread[1]}]},
            {"key": "totals", "outcomes": [{"name": "Over", "point": total[0], "price": total[1]},
                                           {"name": "Under", "point": total[0], "price": total[2]}]}]}
        for market in out["markets"]:
            market["last_update"] = iso(now - age - quiet)
        return out

    odds = []
    games = [("Harbor City Gulls", "Ridgeview Foxes"), ("Northfield Owls", "Cedar Falls Comets")]
    for n, (home, away) in enumerate(games):
        quotes = [((-160, 135), (-110, -110), (221.5, -110, -110), 8),
                  ((-155, 130), (-108, -112), (221.5, -112, -108), 21),
                  ((-165, 140), (-112, -108), (221.5, -105, -115), 35),
                  ((-135, 120), (-115, -105), (221.5, -110, -110), 14),
                  ((-170, 190), (100, -120), (221.5, 112, -135), 640 if n else 12)]
        odds.append({"id": "example_%d" % n, "commence_time": iso(now + 7200 + 3600 * n),
                     "home_team": home, "away_team": away,
                     "bookmakers": [book(k, *q) for k, q in zip(books, quotes)]})
    props = []
    for player, line, app_line, over, under in [("Sam Example", 24.5, 22.5, -125, -105),
                                                ("Alex Sample", 7.5, 7.5, -150, 115),
                                                ("Jo Placeholder", 5.5, 5.5, 105, -130)]:
        base = {"player": player, "market_key": "player_points", "home_team": games[0][0],
                "away_team": games[0][1], "commence_time": iso(now + 7200)}
        for b, age in zip(books[:4], (9, 24, 40, 17)):
            props.append(dict(base, bookmaker=b, line=line, over_price=over, under_price=under, age_seconds=age))
        props.append(dict(base, bookmaker="prizepicks", line=app_line, age_seconds=30))
        props.append(dict(base, bookmaker="underdog", line=line, age_seconds=420 if "Jo" in player else 45))
    return odds, props


# ---------------------------------------------------------------- local server

def make_handler(screen, default_sport, token):
    page = (PAGE.replace("__TOKEN__", token).replace("__SIGNUP__", SIGNUP_URL)
            .replace("__PER_APP__", str(PROPS_PER_APP))).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        server_version = "odds-screen"
        sys_version = ""

        def log_message(self, *args):
            pass

        def _local(self):
            # Stops another website from reaching this server through DNS tricks.
            host = self.headers.get("Host", "")
            port = self.server.server_address[1]
            return host in ("127.0.0.1:%d" % port, "localhost:%d" % port)

        def _send(self, status, body, kind="application/json"):
            if not isinstance(body, bytes):
                body = json.dumps(body, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                             "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _state(self, sport):
            try:
                out = screen.state(sport)
            except BudgetError as e:
                return self._send(500, {"error": str(e)})
            self._send(200, out)

        def _sport(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            sport = query.get("sport", [default_sport])[0]
            return sport if re.match(r"^[a-z0-9_]{2,60}$", sport) else default_sport, query

        def do_GET(self):
            if not self._local():
                return self._send(403, {"error": "local requests only"})
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                return self._send(200, page, "text/html")
            if path == "/api/state" and self.headers.get("X-Screen-Token") == token:
                return self._state(self._sport()[0])
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._local() or self.headers.get("X-Screen-Token") != token:
                return self._send(403, {"error": "reload the page"})
            if urllib.parse.urlsplit(self.path).path != "/api/refresh":
                return self._send(404, {"error": "not found"})
            sport, query = self._sport()
            try:
                screen.refresh(sport, query.get("props", ["0"])[0] == "1")
            except Exception:  # kept in screen.errors and shown by the page
                pass
            self._state(sport)

    return Handler


def serve(screen, sport, port, open_browser=True):
    token = secrets.token_urlsafe(18)
    handler = make_handler(screen, sport, token)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    print("Screen running at %s   (Ctrl+C stops it)" % url, flush=True)
    if open_browser:
        threading.Timer(0.3, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()


def build_parser():
    p = argparse.ArgumentParser(prog="odds-screen",
                                description="Positive EV and arbitrage screen that runs on your computer.")
    p.add_argument("--login", action="store_true", help="save your API key (file mode 600) and exit")
    p.add_argument("--logout", action="store_true", help="delete the saved key and exit")
    p.add_argument("--demo", action="store_true", help="keyless sandbox data, even if a key is saved")
    p.add_argument("--example", action="store_true", help="built in invented board, no network at all")
    p.add_argument("--sport", default="basketball_nba")
    p.add_argument("--budget", type=int, default=FREE_PLAN_CREDITS,
                   help="most credits this program may use per month (default %(default)s)")
    p.add_argument("--regions", default="us")
    p.add_argument("--markets", default="h2h,spreads,totals", help="fewer markets cost fewer credits")
    p.add_argument("--prop-markets", help="comma separated prop market keys")
    p.add_argument("--stale", type=int, default=180, help="seconds after which a price is stale")
    p.add_argument("--max-unchanged", type=int, default=MAX_UNCHANGED,
                   help="seconds a game line may stay unchanged and still be scored (default %(default)s)")
    p.add_argument("--min-books", type=int, default=3, help="other books needed for an EV number")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--api-base", default=DEFAULT_BASE, help="another API with the same response shape")
    p.add_argument("--key-query", help="send the key as this query parameter instead of the X-API-Key header")
    p.add_argument("--version", action="version", version=__version__)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    path = key_path(args.api_base)
    if args.login:
        key = getpass.getpass("Paste your API key (input hidden): ").strip()
        if not key:
            print("Nothing saved.")
            return 1
        write_private(path, key + "\n")
        print("Saved to %s" % path)
        return 0
    if args.logout:
        if path.exists():
            path.unlink()
        print("No key is saved for this API.")
        return 0
    key = None if (args.demo or args.example) else load_key(args.api_base)
    demo = not args.example and (args.demo or not key)
    if demo and args.api_base != DEFAULT_BASE:
        print("The keyless sandbox exists on the default API only. Run --login for this one.")
        return 1
    try:
        api = Api(args.api_base, key, args.key_query)
    except ValueError as e:
        print(e)
        return 1
    screen = Screen(api, Budget(max(0, args.budget)), demo=demo, example=args.example,
                    regions=args.regions, markets=args.markets, prop_markets=args.prop_markets,
                    stale_after=args.stale, min_books=max(1, args.min_books),
                    max_unchanged=args.max_unchanged)
    if args.example:
        print("Example mode: an invented board. No network requests.")
    elif demo:
        print("Demo mode: fictional sandbox prices, no key, no credits.")
        print("For real prices get a free key at %s and run with --login." % SIGNUP_URL)
    else:
        cost = screen.costs(False)
        print("Live mode. One refresh costs %d credits, %d with props. Budget %d a month."
              % (cost, screen.costs(True), screen.budget.limit))
    serve(screen, args.sport, args.port, not args.no_browser)
    return 0


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Odds screen</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#15181e;--mute:#5d6675;--line:#dfe3ea;--accent:#2f5bea;--good:#0a7a47;--goodbg:#e3f5ec;--warn:#8a5a00;--warnbg:#fdf0d2}
:root[data-theme=dark]{--bg:#0d0f13;--card:#161a21;--ink:#e8ebf1;--mute:#97a0b0;--line:#272d38;--accent:#7b9bff;--good:#4fd394;--goodbg:#112a1f;--warn:#f0bd55;--warnbg:#2d230d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;font-variant-numeric:tabular-nums}
main,header{max-width:1100px;margin:0 auto;padding:10px 12px}
header{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
h1{font-size:17px;margin:0 auto 0 0}
button,select{font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:8px;padding:7px 11px;min-height:36px;max-width:100%}
button{cursor:pointer}button.go{background:var(--accent);border-color:var(--accent);color:var(--bg);font-weight:600}
button:disabled{opacity:.5;cursor:default}
label{display:flex;gap:5px;align-items:center;color:var(--mute)}
.note{padding:9px 12px;border-radius:8px;background:var(--warnbg);color:var(--warn);margin:0 0 10px;overflow-wrap:anywhere}
.meter{color:var(--mute);margin:0 0 10px}
progress{width:100%;height:6px}
nav{display:flex;gap:4px;overflow-x:auto;margin-bottom:10px;border-bottom:1px solid var(--line)}
nav button{border:0;background:none;border-bottom:2px solid transparent;border-radius:0;color:var(--mute);white-space:nowrap;padding:8px 9px}
nav button[aria-selected=true]{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:10px;overflow-wrap:anywhere}
.card h2{font-size:14px;margin:0 0 2px}
.sub{color:var(--mute);font-size:12px}
.row{display:flex;justify-content:space-between;gap:10px;align-items:baseline;border-top:1px solid var(--line);padding:6px 0 0;margin-top:6px}
.row>div{min-width:0}.row>div:last-child{text-align:right;flex:0 0 auto;max-width:56%}
.price{font-weight:700;font-size:15px}
.tag{display:inline-block;border-radius:6px;padding:1px 6px;font-size:12px;background:var(--line)}
.tag.good{background:var(--goodbg);color:var(--good)}.tag.warn{background:var(--warnbg);color:var(--warn)}
details summary{cursor:pointer;color:var(--mute);font-size:12px;margin-top:6px}
.quotes{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
.quotes span.old{opacity:.55;text-decoration:line-through}
.empty{color:var(--mute);text-align:center;padding:30px 10px}
a{color:var(--accent)}
footer{color:var(--mute);font-size:12px;padding:14px 0 30px}
@media(min-width:760px){.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.grid>.card{margin:0}.grid{margin-bottom:10px}}
</style></head><body>
<header>
<h1>Odds screen</h1>
<button id="theme" aria-label="Switch dark and light">Theme</button>
<select id="sport" aria-label="Sport"></select>
<label><input type="checkbox" id="props"> Props</label>
<label>Auto <select id="auto"><option value="0">off</option><option value="60">1 min</option><option value="300">5 min</option><option value="900">15 min</option></select></label>
<button id="go" class="go">Refresh</button>
</header>
<main>
<div id="notes"></div>
<div class="meter" id="meter"></div>
<nav id="tabs" role="tablist"></nav>
<div id="view" aria-live="polite"></div>
<footer>For your own research, adults only, where betting is legal. Not betting advice. Prices move and can be wrong: check every price at the source. Exchange fees and limits are not included. Nothing is sent anywhere except to the odds API.</footer>
</main>
<script>
"use strict";
const TOKEN="__TOKEN__", SIGNUP="__SIGNUP__", PER_APP=__PER_APP__;
const $=id=>document.getElementById(id);
const store={get:k=>{try{return localStorage.getItem(k)}catch(e){return null}},set:(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}}};
let S=null,tab="best",app="",shown="",got=0,busy=false,timer=null;
function setTheme(t){document.documentElement.dataset.theme=t;store.set("theme",t)}
setTheme(new URLSearchParams(location.search).get("theme")||store.get("theme")||(matchMedia("(prefers-color-scheme: dark)").matches?"dark":"light"));
$("theme").onclick=()=>setTheme(document.documentElement.dataset.theme==="dark"?"light":"dark");
function el(tag,cls,...kids){const e=document.createElement(tag);if(cls)e.className=cls;for(const k of kids)if(k!=null&&k!==false)e.append(k);return e}
const MK={h2h:"Moneyline",spreads:"Spread",totals:"Total"};
const am=d=>d>=2?"+"+Math.round((d-1)*100):String(Math.round(-100/(d-1)));
const pct=(x,n=1)=>(100*x).toFixed(n)+"%";
const nice=s=>String(s||"").replace(/_/g," ");
const since=()=>(Date.now()-got)/1000;
const span=a=>a<90?Math.round(a)+" s":a<5400?Math.round(a/60)+" min":Math.round(a/3600)+" h";
// Two different ages: when the source was last read, and how long the price has been the same.
function ageTag(q){const read=q.age==null?null:q.age+since(),same=q.unchanged==null?null:q.unchanged+since();
 const stale=read==null||read>S.stale_after,quiet=q.fresh===false&&!stale;
 let t=read==null?"age unknown":q.reserved?"last price sent again, "+span(read)+" old":"read "+span(read)+" ago";
 if(same!=null&&read!=null&&same-read>60)t+=", unchanged "+span(same);
 return el("span","tag"+(stale||quiet?" warn":""),(stale?"stale, ":quiet?"left out, ":"")+t)}
const when=t=>t?new Date(t*1000).toLocaleString([],{weekday:"short",hour:"numeric",minute:"2-digit"}):"";
function quote(q){return el("div",null,el("span","price",am(q.decimal))," "+q.title,el("div","sub",ageTag(q),q.exchange?" exchange, fee not included":null))}
function head(x){return[el("h2",null,x.game),el("div","sub",(MK[x.market]||nice(x.market))+(x.ways>2?" ("+x.ways+" way)":"")+" · "+when(x.start))]}
function empty(t){return el("div","empty",t)}
// Pricing and invoice links in a refusal can be clicked. Any other address stays text.
function errorNote(t){return el("div","note",...t.split(/(https:\/\/(?:parlay-api\.com|invoice\.stripe\.com)\/\S*[^\s.,;:)])/).map((s,i)=>{
 if(!(i%2))return s;const a=el("a",null,s);a.href=s;a.rel="noreferrer";a.target="_blank";return a}))}
const VIEWS={
best(b){if(!b.games.length)return empty("No upcoming games with prices for this sport.");
 const title=m=>(MK[m.market]||nice(m.market))+(m.ways>2?" ("+m.ways+" way)":"");
 const block=m=>el("div",null,el("div","row",el("div",null,el("strong",null,title(m))),el("div","sub",m.fresh_books+" of "+m.books+" books fresh")),
   ...m.outcomes.map(o=>el("div",null,el("div","row",el("div",null,o.label,el("div","sub",o.fair==null?"no fair value (needs 2 fresh books)":"fair "+pct(o.fair)+" ("+am(1/o.fair)+")")),
     o.best?quote(o.best):el("div","sub","no current price")),
    el("details",null,el("summary",null,"all "+o.quotes.length+" prices"),el("div","quotes",...o.quotes.map(q=>el("span","tag"+(q.fresh?"":" old"),q.title+" "+am(q.decimal))))))));
 // The line most books post is shown; other points fold away.
 const card=g=>{const main=[],rest=[];for(const m of [...g.markets].sort((x,y)=>y.fresh_books-x.fresh_books||y.books-x.books))(main.some(n=>n.market===m.market&&n.ways===m.ways)?rest:main).push(m);
  const order=["h2h","spreads","totals"];main.sort((x,y)=>order.indexOf(x.market)-order.indexOf(y.market));
  return el("div","card",el("h2",null,g.name),el("div","sub",when(g.start)),...main.map(block),
   rest.length?el("details",null,el("summary",null,rest.length+" other lines"),...rest.map(block)):null)};
 return el("div",null,...b.games.map(card))},
ev(b){if(!b.ev.length)return empty("No price beats the no margin consensus of the other fresh books right now.");
 return el("div","grid",...b.ev.map(x=>el("div","card",...head(x),el("div","row",el("div",null,x.label,el("div",null,el("span","tag good","EV +"+pct(x.ev))),el("div","sub","fair "+pct(x.fair)+" from "+x.books+" other books"+(x.ev>.15?". Very large: likely an error or old price":""))),quote(x.quote)))))},
arbs(b){if(!b.arbs.length)return empty("No arbitrage between fresh prices right now. That is the normal state.");
 return el("div","grid",...b.arbs.map(x=>el("div","card",...head(x),el("span","tag good","+"+pct(x.profit,2)+" if every leg fills at these prices"),
  ...x.legs.map(l=>el("div","row",el("div",null,l.label,el("div","sub","stake "+l.stake.toFixed(2)+" of 100")),quote(l.quote))))))},
props(b){if(!b.prop_rows)return empty("No props loaded. Tick Props and press Refresh.");
 if(!b.props.length)return empty(b.prop_rows+" prop rows loaded, but no player has both a pick'em line and a fresh sportsbook line."+(S.mode==="demo"?" The sandbox has one book per player. Run with --example to see this view filled.":""));
 const pick=el("select");pick.setAttribute("aria-label","Pick'em app");pick.add(new Option("All pick'em apps",""));
 for(const a of Object.keys(b.prop_apps).sort())pick.add(new Option(nice(a),a,false,a===app));
 const rows=b.props.filter(x=>!app||x.app===app),total=app?b.prop_apps[app]||0:Object.values(b.prop_apps).reduce((n,v)=>n+v,0);
 pick.onchange=()=>{app=pick.value;render()};
 return el("div",null,el("p",null,pick),b.props_cut?el("div","note","The API returned its maximum number of prop rows, so some are missing. Narrow with --prop-markets."):null,
  total>rows.length?el("p","sub","Showing "+rows.length+" of "+total+" comparisons"+(app?"":", up to the first "+PER_APP+" of each app")+"."):null,el("p","sub","Pick'em payouts depend on the entry you build, so compare the fair chance with your entry's break even. It is shown only when sportsbooks post both sides at the same line."),
  el("div","grid",...rows.map(x=>{let right;
   if(x.fair_over!=null){const over=x.fair_over>=.5;right=el("div",null,el("span","price",(over?"Over ":"Under ")+pct(over?x.fair_over:1-x.fair_over)),el("div","sub",x.books+" books at "+x.line))}
   else right=el("div",null,el("span","price",(x.gap>0?"+":"")+x.gap),el("div","sub","books at "+x.book_line));
   return el("div","card",el("h2",null,x.player),el("div","sub",nice(x.market)),el("div","row",el("div",null,nice(x.app)+" "+x.line+(x.kind?" ("+x.kind+")":""),el("div","sub",ageTag(x))),right))})))},
credits(){const u=S.budget;return el("div","card",el("h2",null,"Credits"),
 el("p",null,S.mode==="live"?u.spent+" of "+u.limit+" credits used by this screen this month."+(u.remaining!=null?" The API reports "+u.remaining+" left on your account.":""):"This mode spends nothing."),
 el("p",null,u.free_plan?"A free plan has "+u.free_plan+" credits a month. With markets "+u.markets+" and regions "+u.regions+" that is "+u.free_refreshes+" refreshes, or "+u.free_refreshes_props+" with props.":"Credit counts here assume markets times regions, and 3 for props. Check what your provider charges."),
 el("p","sub","One refresh is one sport. Fewer markets (--markets h2h) cost less. --budget sets the most this screen may use in a month; it stops before going over."))}
};
const NAMES={best:"Best prices",ev:"+EV",arbs:"Arbitrage",props:"Props",credits:"Credits"};
function render(){if(!S)return;const u=S.budget,b=S.board;
 const notes=[];
 if(S.error)notes.push(errorNote(S.error));
 if(S.mode==="demo"){const a=el("a",null,"free key");a.href=SIGNUP;a.rel="noreferrer";a.target="_blank";
  notes.push(el("div","note","DEMO: fictional sandbox prices. For real ones get a ",a," and run with --login."))}
 if(S.mode==="example")notes.push(el("div","note","EXAMPLE: invented teams, players, books and prices. Nothing here is a real market."));
 $("notes").replaceChildren(...notes);
 const sel=$("sport");if(!sel.options.length)for(const s of S.sports)sel.add(new Option(nice(s),s,false,s===S.sport));
 const cost=$("props").checked?u.cost_props:u.cost;
 $("go").textContent=busy?"Loading":cost?"Refresh ("+cost+" cr)":"Refresh";
 $("go").disabled=busy||u.spent+cost>u.limit&&cost>0;
 const m=$("meter");m.replaceChildren();
 if(S.mode==="live"){const p=el("progress");p.max=u.limit||1;p.value=u.spent;m.append(u.spent+" / "+u.limit+" credits this month"+(cost?", "+Math.max(0,Math.floor((u.limit-u.spent)/cost))+" refreshes left":""),p)}
 if(S.fetched_ago!=null)m.append(el("div",null,"Loaded "+span(S.fetched_ago+since())+" ago"));
 $("tabs").replaceChildren(...Object.keys(NAMES).map(k=>{const n=b&&Array.isArray(b[k])&&k!=="props"?" "+b[k].length:"";const t=el("button",null,NAMES[k]+n);t.role="tab";t.setAttribute("aria-selected",k===tab);t.onclick=()=>{tab=k;render()};return t}));
 const open=[...document.querySelectorAll("#view details")].map(d=>d.open);
 $("view").replaceChildren(tab==="credits"?VIEWS.credits():b?VIEWS[tab](b):empty("Nothing loaded yet. Press Refresh."));
 if(shown===tab)document.querySelectorAll("#view details").forEach((d,i)=>d.open=!!open[i]);
 shown=tab;
}
async function call(path,method){let r,j;
 try{r=await fetch(path,{method,headers:{"X-Screen-Token":TOKEN}});j=await r.json()}catch(e){throw new Error("Lost the local program. Is it still running?")}
 if(!r.ok)throw new Error(j.error||"The local program answered "+r.status);return j}
async function load(refresh){if(busy)return;busy=true;render();
 const sport=$("sport").value,q=sport?"?sport="+encodeURIComponent(sport):"?";
 try{S=await call(refresh?"/api/refresh"+q+"&props="+($("props").checked?1:0):"/api/state"+q,refresh?"POST":"GET");got=Date.now();
  if(refresh&&S.error){$("auto").value="0";schedule()}}
 catch(e){$("auto").value="0";schedule();
  if(S)S.error=e.message;else $("notes").replaceChildren(el("div","note",e.message))}
 busy=false;render()}
function schedule(){clearInterval(timer);const s=+$("auto").value;if(s)timer=setInterval(()=>load(true),s*1000)}
$("go").onclick=()=>load(true);$("auto").onchange=schedule;$("props").onchange=render;
$("sport").onchange=async()=>{await load(false);if(S.mode!=="live"&&!S.board)load(true)};
const want=new URLSearchParams(location.search).get("tab");if(NAMES[want])tab=want;
load(false).then(()=>{if(S&&S.mode!=="live"){$("props").checked=true;if(!S.board||!S.board.prop_rows)load(true)}});
setInterval(()=>{if(!document.querySelector("#view details[open]"))load(false)},15000);
</script></body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
