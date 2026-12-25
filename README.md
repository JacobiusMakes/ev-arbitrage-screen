# Open source positive EV and arbitrage screen you run yourself

One Python file, no dependencies, MIT licence. It runs on your computer, opens a page in your browser and uses your own odds API key.

![+EV list on a desktop](docs/ev-desktop.png)

<img src="docs/arbitrage-phone-dark.png" alt="Arbitrage list on a phone, dark" width="300"> <img src="docs/props-phone.png" alt="Player props next to pick'em lines" width="300">

(The screenshots show the built in example board: invented teams, players, books and prices.)

## Run it

With [uv](https://docs.astral.sh/uv/):

    uvx --from git+https://github.com/JacobiusMakes/ev-arbitrage-screen odds-screen

Or download the one file and run it with Python 3.9 or newer:

    curl -O https://raw.githubusercontent.com/JacobiusMakes/ev-arbitrage-screen/main/odds_screen.py
    python3 odds_screen.py

On Windows, type `curl.exe` and `py` instead of `curl` and `python3`.

With no key it starts in **demo mode** on the keyless [ParlayAPI](https://parlay-api.com) sandbox. Sandbox prices are fictional and cost nothing. The sandbox has one book per player, so for a filled props view use `--example`, which needs no network at all.

## Use your own key

Get a free key at https://parlay-api.com/signup (1,000 credits a month, no card), then:

    python3 odds_screen.py --login      # paste the key, input is hidden
    python3 odds_screen.py

With uvx, add `--login` to the end of the uvx command.

It opens on NBA. Pick another sport in the page, or start on one with `--sport americanfootball_nfl`. A sport with no upcoming games shows an empty list. `--help` lists all options.

## What it shows

- **Best prices** per outcome for moneyline, spread and total, with every book's price one click away.
- **Fair value without the margin**: each book's two or three prices are scaled to add up to 100 percent, then averaged over the fresh books.
- **+EV**: prices that beat the consensus of at least three *other* fresh books (`--min-books`).
- **Arbitrage** across books, with the stake split per 100.
- **Props next to pick'em lines** (PrizePicks, Underdog and others when the API returns them): the sportsbooks' fair chance at the same line, or how far their main line is from the app's (one line per book, so a ladder of alternate lines does not outvote the others). Up to 150 comparisons per app are listed. Pick'em payouts depend on the entry, so no EV number is made up for them.
- NBA loads player points by default, because one reply holds at most 10,000 rows. A full NFL week of passing, rushing and receiving yards can pass that too. Pick other markets with `--prop-markets`; the page says so when a reply was cut.
- **Two ages on a price:** how long ago it was read and, when that is more than a minute longer, how long it has been unchanged. A price read more than 180 seconds ago (`--stale`) is marked stale. Where the API says it sent a last price again (`topped_up`), or that one side is older (`oldest_price_ms`), the age of the price itself counts. A game line unchanged for more than 900 seconds (`--max-unchanged`) is labelled "left out". Neither counts in fair value, EV or arbitrage. The unchanged limit applies to game lines only; props show it but are judged by when they were read. A price the API gives no change time for has no unchanged age.
- Dark and light, readable on a narrow screen.

Games that have started are not scored for EV or arbitrage.

## Credits and budget

Nothing is fetched with your key until you press Refresh (or turn auto refresh on). The button shows the price. A reply less than 10 seconds old is not bought again, also when you retry after the props request failed.

| One refresh of one sport | Credits | Refreshes in 1,000 free credits |
|---|---|---|
| Moneyline only (`--markets h2h`), one region | 1 | 1,000 |
| Moneyline, spread, total, one region (default) | 3 | 333 |
| The same plus props | 6 | 166 |

ParlayAPI does not charge for live odds or props of a sport with no upcoming or running games, from a day after its last game.

`--budget` (default 1,000) is the most this program may use in a calendar month (UTC). It writes down each charge before the request is sent and will not send one that would pass the budget. The count is per computer and does not see what your other programs spend. At one refresh every 15 minutes, 3 credits each, 1,000 credits last about 83 hours of open screen.

## Your key and your data

- The key is stored only on your computer, in `~/.config/odds-screen/` in a file with mode 600 (on Windows: in `%APPDATA%\odds-screen`, protected by your user account). `PARLAY_API_KEY` (or `PARLAYAPI_KEY`) in the environment works too and is sent only to parlay-api.com. Generic names such as `ODDS_API_KEY` are not read, because they often hold another provider's key. `--logout` deletes the file.
- No telemetry. The program talks to the odds API and to nothing else. The page loads no outside files.
- The page is served on 127.0.0.1 only. Prices are kept in memory, not written to disk.
- The API's terms apply to the data you fetch. This is a tool for your own private use, not for republishing prices.

## Another API

The screen reads the common `/sports/{sport}/odds` shape (games, `bookmakers`, `markets`, `outcomes`). For another API with that shape:

    python3 odds_screen.py --api-base https://example.com/v4 --login
    python3 odds_screen.py --api-base https://example.com/v4

If that API takes the key in the address instead of a header, add `--key-query apiKey` (or its parameter name) to the second command. A key saved for one host is never sent to another. The props view expects ParlayAPI's flat `/props` rows. Credit counts assume markets times regions; check what your provider charges.

## Read before you act on anything here

Not betting advice. For adults, where betting is legal. A positive EV number is an estimate from other books' prices, not a promise. Arbitrage can fail: prices move, bets get limited or voided, and exchange fees are not included. Check every price at the source. If gambling is a problem for you, in the US call 1-800-MY-RESET.

Not affiliated with any sportsbook or pick'em app.

## Develop

    python3 -m venv .venv
    .venv/bin/python -m pip install pytest
    .venv/bin/python -m pytest tests

On Windows, use `py` for `python3` and `.venv\Scripts\python` for `.venv/bin/python`.

MIT licence, see [LICENSE](LICENSE).
