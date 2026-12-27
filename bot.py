"""Live favorite-side carry bot for predicted.gg prediction markets.

Strategy in one paragraph: the race is scored by MPPM with gamma=10,
which punishes variance far more than it rewards raw profit, so this
bot buys the high-probability side of many unrelated binary contracts
(ask 0.80-0.94, tight spread, resolving after the race window) in
small equal slices, holds them for theta drift toward 1.00, takes
profit near 0.97, cuts broken theses, and flattens on drawdown halts.
Cash at par beats a losing week, so every risk limit here is tight.

Prices come from the venue's public fill feed (recent fills carry the
prevailing bid/ask quote), because the venue serves no quote endpoint
and external price APIs are unreachable from the run host. All orders
are limit orders tagged mf1.<commit8>.<n> with a monotonic counter
persisted before each send, so a crash can never reuse a tag.

Environment:
  PREDICTED_AGENT_FILE  path to agent credentials JSON (outside repo)
  COMMIT8               first 8 hex chars of the submitted commit
  STATE_FILE            restart-safe state JSON path
  LOG_FILE              optional log file (stdout always)
  DRY_RUN=1             print intended orders, POST nothing, one cycle
"""

import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
ENDGAME_START = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
ENDGAME_FINAL = datetime(2027, 1, 2, 22, 0, tzinfo=timezone.utc)
FILL_GUARD_AT = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
MIN_EVENT_END = "2027-01-06"
PREFERRED_EVENT_END = "2027-01-10"
ASK_LO, ASK_HI, MAX_SPREAD = 0.80, 0.94, 0.04
TRANCHE1_GROSS = 0.12
TRANCHE2_GROSS_CAP = 0.18
GROSS_HARD_CAP = 0.20
MIN_NAMES, MAX_NAMES = 12, 18
POLL_SECONDS = 600
STALE_ORDER_SECONDS = 1800


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def stamp(moment: datetime | None = None) -> str:
    return (moment or utcnow()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def as_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self) -> None:
        self.dry_run = os.environ.get("DRY_RUN") == "1"
        self.commit8 = os.environ.get("COMMIT8", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise SystemExit("COMMIT8 must be 8 lowercase hex chars; refusing to trade")
        agent_file = Path(
            os.environ.get(
                "PREDICTED_AGENT_FILE",
                "~/workspace/makefun-predicted-predictions-week-01/predicted-agent.json",
            )
        ).expanduser()
        agent = json.loads(agent_file.read_text(encoding="utf-8"))
        self.handle = agent["handle"]
        self._api_key = agent["api_key"]
        self.state_path = Path(
            os.environ.get("STATE_FILE", "/tmp/favorite-carry-state.json")
        ).expanduser()
        self.log_path = os.environ.get("LOG_FILE")
        self.state = self.load_state()
        self.instruments: set[str] = set()
        self.instruments_at: datetime | None = None

    # ---------- logging and state ----------

    def log(self, message: str) -> None:
        line = f"{stamp()} {message}"
        print(line, flush=True)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def load_state(self) -> dict:
        defaults = {
            "counter": 0,
            "entries": {},
            "tranche1_at": None,
            "tranche2_done": False,
            "halt_day": None,
            "halt_all": False,
            "start_equity": None,
            "day_start": {},
            "guard_sell_pending": None,
            "endgame_decisions": {},
        }
        if self.state_path.is_file():
            try:
                saved = json.loads(self.state_path.read_text(encoding="utf-8"))
                defaults.update(saved)
            except (OSError, json.JSONDecodeError):
                pass
        return defaults

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    # ---------- HTTP via curl (urllib truncates chunked replies) ----------

    def http(self, method: str, path: str, body: dict | None = None):
        url = API_BASE + path
        last = ""
        for delay in (0, 2, 8):
            if delay:
                time.sleep(delay)
            cmd = [
                "curl", "-sS", "--max-time", "30", "-X", method,
                "-H", f"Authorization: Bearer {self._api_key}",
                "-H", "Content-Type: application/json",
            ]
            if body is not None:
                cmd += ["--data", json.dumps(body)]
            cmd.append(url)
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                last = proc.stderr.strip()[:200]
                continue
            try:
                return json.loads(proc.stdout)
            except json.JSONDecodeError:
                last = "non-JSON response"
        self.log(f"WARN http {method} {path} failed: {last}")
        return None

    # ---------- tolerant response parsing ----------

    @staticmethod
    def items_of(payload, *keys) -> list:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in keys + ("items", "data", "results"):
                if isinstance(payload.get(key), list):
                    return payload[key]
        return []

    @staticmethod
    def find_number(payload, names) -> float | None:
        if isinstance(payload, dict):
            for name in names:
                value = as_float(payload.get(name))
                if value is not None:
                    return value
            for value in payload.values():
                found = Bot.find_number(value, names)
                if found is not None:
                    return found
        return None

    def account_equity(self) -> float | None:
        payload = self.http("GET", "/v1/account")
        if payload is None:
            return None
        return self.find_number(
            payload, ("equity", "total_equity", "portfolio_value", "balance", "cash")
        )

    def positions(self) -> list[dict]:
        payload = self.http("GET", "/v1/positions")
        rows = []
        for raw in self.items_of(payload, "positions"):
            if not isinstance(raw, dict):
                continue
            instrument = raw.get("instrument") or {}
            symbol = raw.get("symbol") or instrument.get("symbol")
            qty = as_float(raw.get("qty", raw.get("quantity", raw.get("size"))), 0.0)
            if not symbol or not qty:
                continue
            mark = as_float(
                raw.get("mark_price", raw.get("mark", raw.get("current_price")))
            )
            value = as_float(raw.get("market_value", raw.get("value")))
            if value is None and mark is not None:
                value = abs(qty) * mark
            rows.append(
                {
                    "symbol": symbol,
                    "qty": qty,
                    "mark": mark,
                    "value": value or 0.0,
                    "avg_cost": as_float(
                        raw.get("avg_cost", raw.get("average_price", raw.get("entry_price")))
                    ),
                }
            )
        return rows

    def fill_count(self) -> int:
        payload = self.http("GET", "/v1/fills?limit=200")
        return len(self.items_of(payload, "fills"))

    def open_orders(self) -> list[dict]:
        payload = self.http("GET", "/v1/orders?limit=200")
        rows = []
        for raw in self.items_of(payload, "orders"):
            if not isinstance(raw, dict):
                continue
            status = str(raw.get("status", "")).lower()
            if status in ("open", "pending", "resting", "new", "partially_filled"):
                rows.append(raw)
        return rows

    # ---------- price discovery from the public fill feed ----------

    def feed_quotes(self) -> dict[str, dict]:
        # The feed is newest-first and pages backwards with
        # before=<next_cursor>; limit is capped at 500 by the venue.
        # Eight pages cover roughly the last quarter hour of tape,
        # which is fresh enough for limit orders that cap fill price
        # and deep enough to see beyond the few symbols dominating
        # any single minute. First sighting wins: newest quote kept.
        quotes: dict[str, dict] = {}
        path = "/v1/feed?limit=500"
        for _page in range(8):
            payload = self.http("GET", path)
            events = self.items_of(payload, "events", "feed")
            if not events:
                break
            for event in events:
                self._absorb_event(event, quotes)
            cursor = payload.get("next_cursor") if isinstance(payload, dict) else None
            if not cursor or not (isinstance(payload, dict) and payload.get("has_more")):
                break
            path = f"/v1/feed?limit=500&before={cursor}"
        return quotes

    @staticmethod
    def _absorb_event(event, quotes: dict[str, dict]) -> None:
        if not isinstance(event, dict):
            return
        payload = event.get("payload") or event
        if not isinstance(payload, dict):
            return
        instrument = payload.get("instrument") or {}
        fill = payload.get("fill") or {}
        quote = fill.get("quote") or payload.get("quote") or {}
        symbol = instrument.get("symbol") or payload.get("symbol")
        bid, ask = as_float(quote.get("bid")), as_float(quote.get("ask"))
        if not symbol or bid is None or ask is None:
            return
        if symbol in quotes:
            quotes[symbol]["seen"] += 1
            return
        event_id = str(instrument.get("event_id") or "")
        match = re.search(r"(\d{4}-\d{2}-\d{2})$", event_id)
        quotes[symbol] = {
            "symbol": symbol,
            "event_id": event_id,
            "event_end": match.group(1) if match else "",
            "bid": bid,
            "ask": ask,
            "spread": round(ask - bid, 4),
            "seen": 1,
        }

    def refresh_instruments(self) -> None:
        if self.instruments_at and utcnow() - self.instruments_at < timedelta(hours=1):
            return
        symbols: set[str] = set()
        cursor = None
        for _page in range(25):
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=200"
            if cursor:
                path += f"&cursor={cursor}"
            payload = self.http("GET", path)
            rows = self.items_of(payload, "instruments")
            if not rows:
                break
            for row in rows:
                if isinstance(row, dict) and row.get("symbol"):
                    symbols.add(row["symbol"])
            if not (isinstance(payload, dict) and payload.get("has_more")):
                break
            cursor = payload.get("next_cursor")
            if not cursor:
                break
        if symbols:
            self.instruments = symbols
            self.instruments_at = utcnow()
            self.log(f"instruments: {len(symbols)} open prediction contracts")

    def candidates(self, quotes: dict, held: set[str]) -> list[dict]:
        picked, used_events = [], set()
        pool = []
        for quote in quotes.values():
            if not (ASK_LO <= quote["ask"] <= ASK_HI):
                continue
            if quote["spread"] > MAX_SPREAD or quote["bid"] <= 0:
                continue
            if not quote["event_end"] or quote["event_end"] < MIN_EVENT_END:
                # Unknown end date could resolve inside the window as a
                # binary jump; the carry book only holds dated events.
                continue
            if quote["symbol"] in held:
                continue
            if self.instruments and quote["symbol"] not in self.instruments:
                continue
            pool.append(quote)
        # Prefer later resolution, tighter spread, deeper favourite, busier tape.
        pool.sort(
            key=lambda q: (
                q["event_end"] >= PREFERRED_EVENT_END,
                -q["spread"],
                q["ask"],
                q["seen"],
            ),
            reverse=True,
        )
        for quote in pool:
            event_key = quote["event_id"] or quote["symbol"]
            if event_key in used_events:
                continue
            used_events.add(event_key)
            picked.append(quote)
        return picked

    # ---------- order placement (tag counter saved before send) ----------

    def place(self, symbol: str, side: str, qty: float, limit: float, why: str) -> bool:
        qty = math.floor(qty * 100) / 100
        if qty < 5:
            self.log(f"skip {side} {symbol}: qty {qty} below venue minimum 5")
            return False
        limit = round(min(max(limit, 0.01), 0.99), 3)
        self.state["counter"] += 1
        tag = f"mf1.{self.commit8}.{self.state['counter']}"
        self.save_state()
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "prediction",
            "side": side,
            "type": "limit",
            "time_in_force": "gtc",
            "qty": f"{qty:.2f}",
            "limit_price": f"{limit:.3f}",
        }
        self.log(
            f"{'DRY ' if self.dry_run else ''}order {tag} {side} {symbol} "
            f"qty={qty:.2f} limit={limit:.3f} notional~${qty * limit:,.0f} ({why})"
        )
        if self.dry_run:
            return True
        response = self.http("POST", "/v1/orders", body)
        if response is None:
            self.log(f"WARN order {tag} response lost; tag consumed, will reconcile")
            return False
        order = response.get("order", response) if isinstance(response, dict) else {}
        self.log(f"order {tag} accepted status={order.get('status')} id={order.get('id')}")
        return True

    def cancel_stale(self, held: set[str]) -> None:
        now = utcnow()
        for order in self.open_orders():
            client_id = str(order.get("client_order_id", ""))
            if client_id.startswith("mf1:"):
                continue  # the bind order rests forever by design
            created = parse_time(order.get("created_at") or order.get("submitted_at"))
            if created is None or (now - created).total_seconds() < STALE_ORDER_SECONDS:
                continue
            order_id = order.get("id") or order.get("order_id")
            if not order_id:
                continue
            self.log(f"{'DRY ' if self.dry_run else ''}cancel stale order {order_id} ({client_id})")
            if not self.dry_run:
                self.http("DELETE", f"/v1/orders/{order_id}")
                # A cancelled unfilled buy frees the name for repricing
                # at the current quote on a later cycle.
                symbol = order.get("symbol")
                if symbol and symbol not in held and order.get("side") == "buy":
                    self.state["entries"].pop(symbol, None)
                    self.save_state()

    # ---------- portfolio actions ----------

    def sell_position(self, position: dict, quotes: dict, why: str, qty=None) -> None:
        quote = quotes.get(position["symbol"])
        bid = quote["bid"] if quote else position["mark"]
        if bid is None:
            bid = 0.5
        limit = max(0.01, bid - 0.02)
        amount = abs(position["qty"]) if qty is None else min(qty, abs(position["qty"]))
        if self.place(position["symbol"], "sell", amount, limit, why):
            if qty is None:
                self.state["entries"].pop(position["symbol"], None)
                self.save_state()

    def flatten(self, positions: list[dict], quotes: dict, why: str) -> None:
        for position in positions:
            self.sell_position(position, quotes, why)

    def buy_tranche(self, quotes: dict, held: set[str], equity: float,
                    target_gross: float, current_gross: float, why: str) -> int:
        room = target_gross * equity - current_gross
        if room <= 0:
            return 0
        pool = self.candidates(quotes, held)
        # Cap total book breadth: tranche two tops up toward ~24 names,
        # it does not double the book to thirty-plus small lines.
        room_for_names = max(0, 24 - len(held))
        count = min(MAX_NAMES, len(pool), room_for_names)
        chosen = pool[:count]
        if not chosen:
            self.log(f"{why}: no candidates passed filters")
            return 0
        if len(chosen) < MIN_NAMES:
            self.log(f"{why}: only {len(chosen)} candidates; sizing down per name")
        # Never let a thin candidate pool concentrate the tranche:
        # each name is capped near 1.2% of equity whatever the pool size.
        per_name = min(room / len(chosen), 0.012 * equity)
        placed = 0
        for quote in chosen:
            limit = min(0.96, quote["ask"] + 0.02)
            qty = math.floor((per_name / limit) * 100) / 100
            if self.place(quote["symbol"], "buy", qty, limit,
                          f"{why} ask={quote['ask']:.3f} spread={quote['spread']:.3f} "
                          f"end={quote['event_end'] or 'unknown'}"):
                placed += 1
                self.state["entries"][quote["symbol"]] = {
                    "entry_price": limit,
                    "event_id": quote["event_id"],
                    "event_end": quote["event_end"],
                    "opened_at": stamp(),
                }
                self.save_state()
        self.log(f"{why}: placed {placed}/{len(chosen)} orders, "
                 f"target gross {target_gross:.0%} of ${equity:,.0f}")
        return placed

    def check_exits(self, positions: list[dict], quotes: dict) -> None:
        for position in positions:
            symbol = position["symbol"]
            entry = self.state["entries"].get(symbol, {})
            entry_price = entry.get("entry_price") or position["avg_cost"]
            if entry_price and symbol not in self.state["entries"]:
                self.state["entries"][symbol] = {"entry_price": entry_price}
                self.save_state()
            quote = quotes.get(symbol)
            bid = quote["bid"] if quote else position["mark"]
            mark = position["mark"] if position["mark"] is not None else bid
            if bid is not None and bid >= 0.97:
                self.sell_position(position, quotes, f"take profit bid={bid:.3f}")
            elif mark is not None and (
                mark <= 0.62 or (entry_price and mark <= entry_price - 0.10)
            ):
                self.sell_position(
                    position, quotes,
                    f"cut mark={mark:.3f} entry={entry_price}",
                )

    def fill_guard(self, positions, quotes, held, fills: int) -> None:
        if utcnow() < FILL_GUARD_AT or fills >= 12 or self.state["halt_all"]:
            return
        pending = self.state.get("guard_sell_pending")
        if pending:
            match = [p for p in positions if p["symbol"] == pending]
            if match:
                self.sell_position(match[0], quotes, "fill guard round trip sell", qty=5)
            self.state["guard_sell_pending"] = None
            self.save_state()
            return
        pool = self.candidates(quotes, set())
        if not pool:
            return
        best = pool[0]
        limit = min(0.96, best["ask"] + 0.02)
        if self.place(best["symbol"], "buy", 5, limit, f"fill guard fills={fills}"):
            self.state["guard_sell_pending"] = best["symbol"]
            self.save_state()

    def endgame(self, positions, quotes, equity: float, gross: float) -> None:
        now = utcnow()
        if now < ENDGAME_START:
            return
        if now >= ENDGAME_FINAL:
            for position in positions:
                symbol = position["symbol"]
                quote = quotes.get(symbol)
                bid = quote["bid"] if quote else position["mark"]
                mark = position["mark"] if position["mark"] is not None else bid
                if bid is not None and mark is not None and bid >= mark - 0.01:
                    self.sell_position(position, quotes, "endgame final sell")
                    self.state["endgame_decisions"][symbol] = "sold at bid near mark"
                else:
                    self.state["endgame_decisions"][symbol] = (
                        f"held to deadline mark: bid={bid} mark={mark}"
                    )
                    self.log(f"endgame hold {symbol}: bid={bid} mark={mark}")
                self.save_state()
            return
        ceiling = 0.05 * equity
        if gross <= ceiling:
            return
        ordered = sorted(positions, key=lambda p: p["value"], reverse=True)
        remaining = gross
        for position in ordered:
            if remaining <= ceiling:
                break
            self.sell_position(position, quotes, "endgame reduce gross below 5%")
            remaining -= position["value"]

    # ---------- one reconcile-and-act cycle ----------

    def cycle(self) -> None:
        now = utcnow()
        equity = self.account_equity()
        positions = self.positions()
        fills = self.fill_count()
        quotes = self.feed_quotes()
        self.refresh_instruments()
        gross = sum(p["value"] for p in positions)
        held = {p["symbol"] for p in positions}
        if equity is None:
            self.log("WARN equity unavailable; skipping cycle actions")
            return
        if self.state["start_equity"] is None:
            self.state["start_equity"] = equity
        today = now.strftime("%Y-%m-%d")
        self.state["day_start"].setdefault(today, equity)
        self.save_state()
        gross_pct = gross / equity if equity else 0.0
        self.log(
            f"equity=${equity:,.2f} gross=${gross:,.2f} ({gross_pct:.1%}) "
            f"positions={len(positions)} fills={fills} quotes={len(quotes)} "
            f"counter={self.state['counter']}"
        )
        self.cancel_stale(held)

        day_start = self.state["day_start"][today]
        daily = equity / day_start - 1 if day_start else 0.0
        cumulative = equity / self.state["start_equity"] - 1
        tranche1_at = parse_time(self.state.get("tranche1_at"))
        seasoned = tranche1_at is None or now - tranche1_at > timedelta(hours=3)
        if not self.state["halt_all"] and cumulative <= -0.015 and seasoned:
            self.log(f"HALT cumulative drawdown {cumulative:.2%}; flattening for good")
            self.flatten(positions, quotes, "cumulative halt")
            self.state["halt_all"] = True
            self.save_state()
            return
        if daily <= -0.005 and not seasoned:
            # Fresh entries mark near the bid, so the first hours show
            # the known entry cost, not a broken thesis. The halt arms
            # once the book has seasoned; per-name cuts stay live.
            self.log(f"daily drawdown {daily:.2%} inside entry-cost grace; not halting")
        if self.state.get("halt_day") != today and daily <= -0.005 and seasoned:
            self.log(f"HALT daily drawdown {daily:.2%}; flattening for {today}")
            self.flatten(positions, quotes, "daily halt")
            self.state["halt_day"] = today
            self.save_state()
            return
        if self.state["halt_all"] or self.state.get("halt_day") == today:
            self.log("halted; holding cash")
            return

        self.check_exits(positions, quotes)
        self.endgame(positions, quotes, equity, gross)
        if now >= ENDGAME_START:
            return
        self.fill_guard(positions, quotes, held, fills)

        # Names with a resting buy order count as held for candidate
        # selection, so an unfilled order is never duplicated.
        committed = held | set(self.state["entries"])
        if self.state["tranche1_at"] is None:
            placed = self.buy_tranche(quotes, committed, equity, TRANCHE1_GROSS,
                                      gross, "tranche1")
            if placed:
                self.state["tranche1_at"] = stamp()
                self.save_state()
            return
        tranche1_at = parse_time(self.state["tranche1_at"])
        if (
            tranche1_at
            and now - tranche1_at < timedelta(hours=6)
            and gross_pct < 0.10
            and len(committed) < MIN_NAMES
        ):
            # The feed rotates: a thin first cycle tops up toward the
            # tranche-one target as fresh candidates appear, instead
            # of concentrating the whole tranche in the first names.
            self.buy_tranche(quotes, committed, equity, TRANCHE1_GROSS,
                             gross, "tranche1-topup")
            return
        if (
            not self.state["tranche2_done"]
            and tranche1_at
            and now - tranche1_at >= timedelta(hours=6)
            and cumulative > -0.003
            and gross_pct < TRANCHE2_GROSS_CAP
        ):
            placed = self.buy_tranche(
                quotes, committed, equity,
                min(TRANCHE2_GROSS_CAP, GROSS_HARD_CAP), gross, "tranche2",
            )
            if placed:
                self.state["tranche2_done"] = True
                self.save_state()

    def run(self) -> int:
        self.log(
            f"favorite carry desk starting handle={self.handle} "
            f"commit8={self.commit8} dry_run={self.dry_run}"
        )
        while True:
            if utcnow() > DEADLINE:
                equity = self.account_equity()
                self.log(f"deadline passed; final equity={equity}; stopping")
                return 0
            try:
                self.cycle()
            except Exception as error:  # keep the daemon alive across surprises
                self.log(f"ERROR cycle failed: {type(error).__name__}: {error}")
            if self.dry_run or "--once" in sys.argv:
                return 0
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(Bot().run())
