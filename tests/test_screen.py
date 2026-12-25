import io
import json
import os
import shutil
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import odds_screen as s

NOW = 1_800_000_000.0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def book(key, a, b, age=5, market="h2h", points=(None, None), names=("Home", "Away")):
    outcomes = []
    for name, price, point in zip(names, (a, b), points):
        o = {"name": name, "price": price}
        if point is not None:
            o["point"] = point
        outcomes.append(o)
    return {"key": key, "title": key, "last_update": iso(NOW - age),
            "markets": [{"key": market, "outcomes": outcomes}]}


def event(*books, start=NOW + 3600):
    return {"id": "e", "home_team": "Home", "away_team": "Away",
            "commence_time": iso(start), "bookmakers": list(books)}


def test_prices_and_margin_removal():
    assert s.to_decimal(150) == 2.5
    assert s.to_decimal(-200) == 1.5
    assert s.to_decimal(0) is None and s.to_decimal(50) is None and s.to_decimal(True) is None
    assert s.devig([1.909090909, 1.909090909]) == pytest.approx([0.5, 0.5])


def test_arbitrage_needs_fresh_prices():
    fresh = event(book("a", 110, -130), book("b", -130, 110))
    _, _, arbs = s.analyse_game(fresh, NOW)
    assert arbs[0]["profit"] == pytest.approx(0.05)
    assert sum(leg["stake"] for leg in arbs[0]["legs"]) == pytest.approx(100)
    old = event(book("a", 110, -130), book("b", -130, 110, age=900))
    assert s.analyse_game(old, NOW)[2] == []


def test_no_edge_on_started_games_or_pickem_prices():
    started = event(book("a", 110, -130), book("b", -130, 110), start=NOW - 1)
    assert s.analyse_game(started, NOW)[2] == []
    pickem = event(book("a", -110, -110), book("prizepicks", 100, 100))
    assert s.analyse_game(pickem, NOW)[2] == []


def test_ev_leaves_the_book_itself_out():
    books = [book(k, -110, -110) for k in "abc"] + [book("d", 120, -150)]
    _, ev, _ = s.analyse_game(event(*books), NOW)
    top = [r for r in ev if r["quote"]["book"] == "d"][0]
    assert top["fair"] == pytest.approx(0.5) and top["books"] == 3
    assert top["ev"] == pytest.approx(0.10)
    assert s.analyse_game(event(*books[1:]), NOW)[1] == []  # only two others


def test_two_and_three_way_and_different_points_never_mix():
    three = book("a", 150, 200)
    three["markets"][0]["outcomes"].append({"name": "Draw", "price": 230})
    game, _, arbs = s.analyse_game(event(three, book("b", 180, 180)), NOW)
    assert sorted(m["ways"] for m in game["markets"]) == [2, 3]
    spread = event(book("a", 110, -130, market="spreads", points=(-3.5, 3.5)),
                   book("b", -130, 110, market="spreads", points=(-4.5, 4.5)))
    assert s.analyse_game(spread, NOW)[2] == []


def prop(book_key, line, over=None, under=None, age=5, **extra):
    return dict({"player": "P", "market_key": "player_points", "bookmaker": book_key, "line": line,
                 "over_price": over, "under_price": under, "age_seconds": age}, **extra)


def test_props_compare_same_line_only_and_mark_age():
    rows = [prop("a", 20.5, -150, 120), prop("b", 21.5, -110, -110),
            prop("prizepicks", 20.5, 100, 100), prop("underdog", 19.5, age=500)]
    out = {r["app"]: r for r in s.analyse_props(rows, NOW)}
    assert out["prizepicks"]["books"] == 1 and out["prizepicks"]["fair_over"] > 0.55
    assert out["underdog"]["fair_over"] is None and out["underdog"]["stale"]
    assert out["underdog"]["gap"] == pytest.approx(1.5)
    later = s.analyse_props(rows, NOW, waited=600)
    assert later == []  # no sportsbook line is fresh any more


def test_budget_stops_before_going_over_and_survives_restart(tmp_path):
    path = tmp_path / "spent.json"
    budget = s.Budget(7, path)
    budget.reserve(3)
    budget.reserve(3)
    with pytest.raises(s.BudgetError):
        budget.reserve(3)
    assert s.Budget(7, path).spent() == 6
    path.write_text("broken")
    with pytest.raises(s.BudgetError):
        budget.reserve(1)


def test_refresh_counts_and_cost():
    assert s.request_cost("odds", "h2h,spreads,totals", "us") == 3
    assert s.request_cost("odds", "h2h", "us,us2") == 2
    assert s.refreshes(1000, 3) == 333 and s.refreshes(1000, 6) == 166


class FakeApi:
    def __init__(self, error=False, headers=None):
        self.calls, self.error, self.headers = [], error, headers or {}

    def get(self, path, params):
        self.calls.append((path, params))
        if self.error is not False:
            raise s.ApiError(self.error, "no")
        return ([] if path.endswith("odds") else {"props": []}), self.headers


def screen(tmp_path, limit=100, **kw):
    api = FakeApi(**{k: kw.pop(k) for k in ("error", "headers") if k in kw})
    return s.Screen(api, s.Budget(limit, tmp_path / "spent.json"), **kw), api


def test_spending(tmp_path):
    scr, api = screen(tmp_path, limit=5)
    with pytest.raises(s.BudgetError):
        scr.refresh("basketball_nba", props=True)  # odds 3 fit, props 3 do not
    assert len(api.calls) == 1 and scr.budget.spent() == 3
    scr.refresh("basketball_nba")  # a double click is not billed again
    assert len(api.calls) == 1


@pytest.mark.parametrize("status,spent", [(401, 0), (429, 0), (402, 0), (500, 3), (None, 3)])
def test_failed_calls(tmp_path, status, spent):
    scr, _ = screen(tmp_path, error=status)
    with pytest.raises(s.ApiError):
        scr.refresh("basketball_nba")
    assert scr.budget.spent() == spent


def test_server_charge_wins_and_demo_is_free(tmp_path):
    scr, _ = screen(tmp_path, headers={"x-requests-last": "9"})
    scr.refresh("basketball_nba")
    assert scr.budget.spent() == 9
    scr, api = screen(tmp_path / "demo", demo=True)
    scr.refresh("basketball_nba", props=True)
    assert scr.budget.spent() == 0
    assert [c[0] for c in api.calls] == ["/sandbox/sports/basketball_nba/odds",
                                         "/sandbox/sports/basketball_nba/props"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_key_file_is_private_and_per_host(tmp_path, monkeypatch):
    monkeypatch.setenv("ODDS_SCREEN_HOME", str(tmp_path))
    monkeypatch.delenv("PARLAY_API_KEY", raising=False)
    monkeypatch.delenv("PARLAYAPI_KEY", raising=False)
    monkeypatch.setattr(s.getpass, "getpass", lambda prompt: "test-key")
    assert s.main(["--login"]) == 0
    path = s.key_path(s.DEFAULT_BASE)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert s.load_key(s.DEFAULT_BASE) == "test-key"
    assert s.load_key("https://other.example/v1") is None


def test_https_only_off_this_machine():
    with pytest.raises(ValueError):
        s.Api("http://odds.example/v1", "k")
    s.Api("http://127.0.0.1:1/v1", "k")


def test_local_server_guards(tmp_path, monkeypatch):
    monkeypatch.setenv("ODDS_SCREEN_HOME", str(tmp_path))
    scr = s.Screen(None, s.Budget(10), example=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), s.make_handler(scr, "basketball_nba", "tok"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]

    def call(path, method="GET", **headers):
        req = urllib.request.Request(base + path, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        assert call("/")[0] == 200
        assert call("/api/refresh", "POST")[0] == 403
        assert call("/", Host="evil.example")[0] == 403
        status, body = call("/api/refresh?props=1", "POST", **{"X-Screen-Token": "tok"})
        board = json.loads(body)["board"]
        assert status == 200 and board["arbs"] and board["ev"] and board["props"]
    finally:
        server.shutdown()
        server.server_close()


# ---- regressions found in review

def test_every_pickem_app_stays_listed_however_many_rows_another_has():
    rows = []
    for i in range(400):
        base = {"player": "P%d" % i}
        rows += [prop("a", 20.5, -150, 120, **base), prop("pick6", 20.5, **base)]
    rows += [prop("a", 7.5, -110, -110, player="Z"), prop("prizepicks", 7.5, player="Z")]
    out = s.analyse([], rows, NOW)
    assert "prizepicks" in {r["app"] for r in out["props"]}
    assert out["prop_apps"] == {"pick6": 400, "prizepicks": 1}
    assert sum(r["app"] == "pick6" for r in out["props"]) == s.PROPS_PER_APP


def test_another_providers_key_is_never_sent(tmp_path, monkeypatch):
    monkeypatch.setenv("ODDS_SCREEN_HOME", str(tmp_path))
    monkeypatch.delenv("PARLAYAPI_KEY", raising=False)
    monkeypatch.delenv("PARLAY_API_KEY", raising=False)
    monkeypatch.setenv("ODDS_API_KEY", "someone-elses")
    assert s.load_key(s.DEFAULT_BASE) is None
    monkeypatch.setenv("PARLAY_API_KEY", "ours")
    assert s.load_key(s.DEFAULT_BASE) == "ours"
    assert s.load_key("https://other.example/v1") is None


def test_a_long_unchanged_price_is_not_scored():
    def game(unchanged):
        quiet = book("b", -130, 110)
        quiet["markets"][0]["last_update"] = iso(NOW - unchanged)
        return s.analyse_game(event(book("a", 110, -130), quiet), NOW)
    board, _, arbs = game(1160)
    assert arbs == []
    assert [o["best"]["book"] for o in board["markets"][0]["outcomes"]] == ["a", "a"]
    _, _, arbs = game(340)
    leg = [x["quote"] for x in arbs[0]["legs"] if x["quote"]["book"] == "b"][0]
    assert leg["age"] == 5 and leg["unchanged"] == 340  # both ages reach the page


def test_a_re_served_price_is_dated_by_its_own_stamp():
    def game(unchanged, **extra):
        again = book("b", -130, 110, age=1)
        again["topped_up"] = True
        again["markets"][0].update(last_update=iso(NOW - unchanged), **extra)
        return s.analyse_game(event(book("a", 110, -130), again), NOW)
    board, _, arbs = game(840)
    assert arbs == []
    assert [o["best"]["book"] for o in board["markets"][0]["outcomes"]] == ["a", "a"]
    old = [q for o in board["markets"][0]["outcomes"] for q in o["quotes"] if q["book"] == "b"][0]
    assert old["reserved"] and old["age"] == 840 and not old["fresh"]
    assert game(30)[2]  # sent again but recent: still counts


def test_an_older_side_dates_the_market():
    one = book("b", -130, 110, age=2)
    one["markets"][0].update(last_update=iso(NOW - 5), oldest_price_ms=int((NOW - 600) * 1000))
    assert s.analyse_game(event(book("a", 110, -130), one), NOW)[2] == []


def test_alternate_ladder_counts_as_one_book():
    rows = [prop("a", 20.5, -110, -110), prop("b", 20.5, -110, -110), prop("prizepicks", 21.5)]
    rows += [prop("ladder", line, price) for line, price in
             [(24.5, 105), (25.5, 150), (26.5, 210), (27.5, 280), (28.5, 360), (29.5, 450), (30.5, 600)]]
    row = s.analyse_props(rows, NOW)[0]
    assert row["book_line"] == 20.5 and row["gap"] == pytest.approx(-1)


def test_error_stays_until_a_refresh_succeeds(tmp_path):
    scr, api = screen(tmp_path, error=401)
    with pytest.raises(s.ApiError):
        scr.refresh("basketball_nba")
    assert scr.state("basketball_nba")["error"] == "no"
    assert scr.state("basketball_nba")["error"] == "no"  # the page asks every 15 s
    api.error = False
    scr.refresh("basketball_nba")
    assert scr.state("basketball_nba")["error"] is None


def test_retry_after_failed_props_does_not_buy_odds_again(tmp_path):
    scr, api = screen(tmp_path)

    def get(path, params, real=api.get):
        if path.endswith("props"):
            api.calls.append((path, params))
            raise s.ApiError(500, "no")
        return real(path, params)
    api.get = get
    for _ in range(2):
        with pytest.raises(s.ApiError):
            scr.refresh("basketball_nba", props=True)
    assert [c[0].rsplit("/", 1)[1] for c in api.calls] == ["odds", "props", "props"]


def test_nba_default_fits_one_reply_and_a_cut_reply_is_said(tmp_path):
    scr, api = screen(tmp_path, headers={"x-result-has-more": "true"})
    scr.refresh("basketball_nba", props=True)
    assert api.calls[1][1]["markets"] == "player_points"
    assert scr.state("basketball_nba")["board"]["props_cut"]


def test_demo_offers_only_what_the_sandbox_serves(tmp_path):
    scr, api = screen(tmp_path, demo=True)
    games = [event(book("kalshi", 110, -130), book("fanduel", -130, 110))]
    api.get = lambda path, params: ((games if path.endswith("odds") else
                                     [prop("kalshi", 1.5), prop("fanduel", 1.5)]), {})
    scr.refresh("basketball_nba", props=True)
    entry = scr._cache["basketball_nba"]
    assert [b["key"] for b in entry["odds"][0]["bookmakers"]] == ["fanduel"]
    assert [r["bookmaker"] for r in entry["props"]] == ["fanduel"]
    assert "mma_mixed_martial_arts" not in scr.state("basketball_nba")["sports"]


def test_free_plan_is_only_stated_for_the_default_api(tmp_path):
    other = s.Screen(s.Api("https://other.example/v1", "k"), s.Budget(10, tmp_path / "spent.json"))
    assert other.state("basketball_nba")["budget"]["free_plan"] is None


def run_page(tmp_path, status, reply, check):
    """Run the page's own script in node with a stub DOM and one fixed state reply."""
    script = s.PAGE.split("<script>")[1].split("</script>")[0].replace("__PER_APP__", "150")
    stub = """
const seen={},node=()=>({dataset:{},options:[],value:"0",children:[],
 append(...k){this.children.push(...k)},replaceChildren(...k){this.children=k},setAttribute(){},add(o){this.options.push(o)}});
const document={documentElement:node(),getElementById:i=>seen[i]||(seen[i]=node()),createElement:node,
 querySelectorAll:()=>[],querySelector:()=>null};
function Option(t,v){return{text:t,value:v}}
const localStorage={getItem:()=>null,setItem(){}},location={search:""},matchMedia=()=>({matches:false});
globalThis.setInterval=()=>0;
globalThis.fetch=async()=>({ok:%s,status:%d,json:async()=>(%s)});
const text=n=>typeof n==="string"?n:(n.children||[]).concat(n.options||[]).map(o=>o.text||text(o)).join(" ");
""" % ("true" if status == 200 else "false", status, json.dumps(reply))
    path = tmp_path / "page.js"
    path.write_text(stub + script + "\nsetTimeout(()=>{%s},50);" % check)
    out = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return out.stdout


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the page script")


@needs_node
def test_page_shows_why_the_local_program_failed(tmp_path):
    out = run_page(tmp_path, 500, {"error": "Cannot read spent.json."}, "console.log(text(seen.notes))")
    assert "Cannot read spent.json." in out


@needs_node
def test_page_draws_every_view_of_a_loaded_board(tmp_path):
    scr = s.Screen(None, s.Budget(10, tmp_path / "spent.json"), example=True)
    scr.refresh("basketball_nba", props=True)
    check = ('for(const k of ["best","ev","arbs","props","credits"]){tab=k;render();'
             'console.log(k+": "+text(seen.view))}console.log(text(seen.meter)+" "+text(seen.tabs))')
    out = run_page(tmp_path, 200, scr.state("basketball_nba"), check)
    for wanted in ("Loaded ", "Arbitrage", "prizepicks", "underdog", "read ", "unchanged "):
        assert wanted in out


@pytest.mark.parametrize("status,body,shown", [
    (403, {"detail": {"message": "Monthly credit limit reached (1,000 for free tier). Credits reset at X."}},
     "Credits reset at X."),
    (402, {"detail": {"message": "A payment is overdue."}}, "A payment is overdue."),
    (400, {"detail": "Unknown market k3y"}, "Unknown market ***"),
    (403, "not json", "no credits left"),
])
def test_a_refusal_shows_the_apis_own_reason_without_the_key(status, body, shown):
    api = s.Api("https://parlay-api.com/v1", "k3y")

    def refuse(request, timeout):
        raw = body if isinstance(body, str) else json.dumps(body)
        raise urllib.error.HTTPError("u", status, "no", {}, io.BytesIO(raw.encode()))
    api.opener.open = refuse
    with pytest.raises(s.ApiError) as err:
        api.get("/sports/basketball_nba/odds", {})
    assert shown in str(err.value) and "k3y" not in str(err.value)


def test_a_long_refusal_keeps_the_whole_payment_link():
    link = "https://invoice.stripe.com/i/acct_x/live_" + "a1" * 150 + "?s=ap"
    message = "API access is suspended: an invoice is unpaid. " * 6 + "Pay here: " + link
    assert len(message) > 400
    api = s.Api("https://parlay-api.com/v1", "k3y")

    def refuse(request, timeout):
        body = json.dumps({"detail": {"message": message}}).encode()
        raise urllib.error.HTTPError("u", 402, "no", {}, io.BytesIO(body))
    api.opener.open = refuse
    with pytest.raises(s.ApiError) as err:
        api.get("/sports/basketball_nba/odds", {})
    assert str(err.value).endswith(link)


@needs_node
def test_page_links_only_the_apis_own_pricing_and_invoice_addresses(tmp_path):
    error = ("HTTP 403. Prices: https://parlay-api.com/pricing. Pay: https://invoice.stripe.com/i/x?s=ap "
             "not https://parlay-api.com.evil.example/x or https://other.example/y")
    check = ('const n=seen.notes.children[0];console.log(JSON.stringify(n.children.filter(c=>c.href)'
             '.map(c=>c.href)));console.log(text(n).replace(/ +/g," "))')
    scr = s.Screen(None, s.Budget(10, tmp_path / "spent.json"), example=True)
    scr.errors["basketball_nba"] = error
    out = run_page(tmp_path, 200, scr.state("basketball_nba"), check).splitlines()
    assert json.loads(out[0]) == ["https://parlay-api.com/pricing", "https://invoice.stripe.com/i/x?s=ap"]
    assert "other.example/y" in out[1]
