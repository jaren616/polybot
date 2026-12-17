"""The three strategies, plus position upkeep (marking prices, settling resolved markets)."""
import time

import ai
import arb_core
import config
import crypto
import weather
import data
import news_feeds
import sports
from matcher import Matcher


# =====================================================================
#  1. AI NEWS TRADING
# =====================================================================
def required_edge(buy_price):
    """Smaller edge allowed for high-probability buys (see config)."""
    return config.MIN_EDGE_HIGH if buy_price >= config.HIGH_PRICE_ZONE else config.MIN_EDGE


def decide(j, market):
    """LLM judgement -> (side, edge) or None.
    Buying YES costs best_ask, worth p.  Buying NO costs 1 - best_bid, worth 1 - p."""
    if not j or not j.relevant or j.already_priced_in or j.confidence < config.MIN_LLM_CONFIDENCE:
        return None
    best = None
    for side, price, edge in (("YES", market.best_ask, j.prob_yes - market.best_ask),
                              ("NO", 1 - market.best_bid, market.best_bid - j.prob_yes)):
        if price >= config.HIGH_PRICE_ZONE and j.confidence < config.HIGH_PRICE_MIN_CONFIDENCE:
            continue
        if edge >= required_edge(price) and (best is None or edge > best[1]):
            best = (side, edge)
    return best


class NewsStrategy:
    def __init__(self, db, broker):
        self.db, self.broker = db, broker
        self.matcher, self.loaded_at = None, 0.0
        self.ai_fails = {}   # story id -> times the AI failed to answer (retried up to NEWS_AI_TRIES)

    def refresh(self):
        if time.time() - self.loaded_at > config.MARKETS_REFRESH_EVERY or not self.matcher:
            markets = [m for m in data.load_active_markets() if m.is_yes_no]  # AI judges Yes/No questions
            self.matcher, self.loaded_at = Matcher(markets), time.time()
            self.db.set("markets_loaded", len(markets))

    def shortlist(self, text, now=None):
        """Keyword matches, re-ranked so markets ending soon come first (news moves those most)."""
        now = now or time.time()
        out = []
        for score, mk in self.matcher.candidates(text):
            days = ((mk.end_ts or now + 365 * 86400) - now) / 86400
            boost = 1.5 if days <= config.NEWS_PREFER_DAYS else 0.5 if days > 180 else 1.0
            out.append((score * boost, mk))
        out.sort(key=lambda x: -x[0])
        return out[:config.MAX_CANDIDATES_PER_ITEM]

    def run(self, items=None):
        self.refresh()
        items = news_feeds.fetch_all() if items is None else items
        now, n = time.time(), 0
        for item in items:
            if self.db.seen(item.id):
                continue
            age = (now - item.published_ts) / 60
            if age > config.MAX_NEWS_AGE_MINUTES:
                continue
            # Already holding a market = can't buy it again, so don't show it to the AI.
            cands = [c for c in self.shortlist(item.text, now) if not self.db.has_open(c[1].id)]
            if not cands:
                continue
            markets = [mk for _, mk in cands]
            # Prices saved around when the story came out (the 5-minute scan keeps ~2 hours of them).
            then_ts, then_prices = self.db.prices_at_or_before(item.published_ts)
            if then_ts is None or item.published_ts - then_ts > 15 * 60:
                then_prices = {}
            prices_then = {mk.id: then_prices[mk.id][0] for mk in markets if mk.id in then_prices}
            pick, j, over_budget = None, None, False
            if ai.provider_name():
                day_key = "ai_calls_" + time.strftime("%Y%m%d", time.gmtime())
                used, limit = self.db.get(day_key, 0), ai.daily_limit()
                if limit is not None and used >= limit:
                    over_budget = True
                else:
                    self.db.set(day_key, used + 1)
                    pick, j = ai.judge_story(item, markets, age, prices_then=prices_then)
                    tries = self.ai_fails.get(item.id, 0) + 1
                    if j is None and tries < config.NEWS_AI_TRIES:
                        # AI busy or down (e.g. Gemini "high demand"): try this story again next pass,
                        # and don't count the failed call against the daily allowance.
                        self.ai_fails[item.id] = tries
                        self.db.set(day_key, used)
                        self.db.x("DELETE FROM seen WHERE id=?", (item.id,))
                        continue
            payload = {"source": item.source, "news_url": item.url, "age_min": round(age),
                       "candidates": len(markets), "headline": item.text[:160]}
            if j:
                payload.update(conf=round(j.confidence, 2), relevant=j.relevant, priced_in=j.already_priced_in,
                               reason=j.reasoning, ai=ai.judged_by or ai.model_name())
            if pick is None:
                # No market picked: record it against the story (or the top keyword match if the AI is off).
                top = markets[0]
                if j:
                    action = "no trade: no market affected"
                elif over_budget:
                    action = "AI daily limit reached - judge it yourself"
                elif ai.provider_name():
                    action = f"AI didn't answer ({ai.last_error or 'check the key'}) - judge it yourself"
                else:
                    action = "no AI key - judge it yourself"
                title = top.question if not j else f"(no market) {item.text[:90]}"
                payload.update(yes=round(top.mid, 3), bid=top.best_bid, ask=top.best_ask)
                self.db.add_signal("news", title, item.text[:300], None if j else top.id,
                                   item.url if j else top.url, payload, action=action)
                n += 1
                continue
            fresh = data.get_market(markets[pick].id) or markets[pick]
            payload.update(yes=round(fresh.mid, 3), bid=fresh.best_bid, ask=fresh.best_ask,
                           p_yes=round(j.prob_yes, 3), match=round(cands[pick][0], 1))
            if fresh.id in prices_then:
                payload["yes_then"] = round(prices_then[fresh.id], 3)
            sid = self.db.add_signal("news", fresh.question, item.text[:300], fresh.id, fresh.url, payload, action="")
            n += 1
            d = decide(j, fresh)
            if d:
                # The AI takes a few seconds: re-read the price and make sure the edge is still there.
                latest = data.get_market(fresh.id) or fresh
                d = decide(j, latest)
                if d:
                    self.broker.buy(latest, d[0], j.prob_yes, "news", signal_id=sid)
                else:
                    self.db.set_signal_action(sid, "no trade: price moved while the AI was judging")
            else:
                self.db.set_signal_action(sid, "no trade: " + (
                    "already priced in" if j.already_priced_in else
                    "low confidence" if j.confidence < config.MIN_LLM_CONFIDENCE else "edge too small"))
        self.db.set("last_news", now)
        return n


# =====================================================================
#  2 + 3. ARBITRAGE + PRICE MOVERS (share one big load of events)
# =====================================================================
class SlowScan:
    def __init__(self, db):
        self.db = db
        self.events = []

    def run(self, events=None, book=None):
        book = book or arb_core.get_book
        events = arb_core.load_events() if events is None else events
        self.events = events
        all_legs, found, n_niche = [], [], 0
        for ev in events:
            raw = ev.get("markets", [])
            legs = [l for l in (arb_core.leg_from_market(m) for m in raw) if l]
            all_legs.extend(legs)
            if config.ENABLE_ARB and legs and arb_core.is_niche(legs):
                n_niche += 1
                found += arb_core.check_sum(ev, legs, book, complete=len(legs) == len(raw))
        if config.ENABLE_ARB:
            found += arb_core.check_ladders(all_legs, book)
            found = [a for a in found if a["profit"] * a["size"] >= arb_core.MIN_DOLLARS]
            before = {r["key"] for r in self.db.q("SELECT key FROM arbs WHERE open=1")}
            self.db.record_arbs(found)
            for a in found:
                if a["key"] not in before:  # only signal new gaps, not every scan
                    self.db.add_signal("arb", a["event"], a["detail"], None, a["url"],
                                       {"type": a["type"], "profit_c": round(a["profit"] * 100, 1),
                                        "size": round(a["size"]), "max_usd": round(a["profit"] * a["size"], 2),
                                        "days": round(a["days"]), "apr": round(a["apr"], 3),
                                        "legs": a["legs"][:12]},
                                       action="alert only - check rules before acting")
        movers = detect_movers(self.db, all_legs) if config.ENABLE_MOVERS else 0
        self.db.set("last_slow", time.time())
        self.db.set("slow_stats", {"events": len(events), "niche": n_niche,
                                   "arbs_open": len(found), "movers": movers})
        return found


def detect_movers(db, legs, now=None) -> int:
    now = now or time.time()
    good = {l["id"]: l for l in legs
            if l["liq"] >= config.MOVER_MIN_LIQUIDITY and 0 < l["bid"] < l["ask"] <= 1}
    ref_ts, ref = db.prices_at_or_before(now - config.MOVE_WINDOW_MINUTES * 60)
    db.add_prices([(i, (l["bid"] + l["ask"]) / 2, l["vol24"]) for i, l in good.items()], now)
    if ref_ts is None or now - ref_ts > config.MOVE_WINDOW_MINUTES * 60 * 1.5:
        return 0  # not enough history yet (needs an hour of running)
    n = 0
    cooldown = now - config.MOVER_COOLDOWN_HOURS * 3600
    for i, l in good.items():
        if i not in ref or l["ask"] - l["bid"] > config.MOVER_MAX_SPREAD:
            continue
        old_mid, old_vol = ref[i]
        mid = (l["bid"] + l["ask"]) / 2
        move, vol_jump = mid - old_mid, l["vol24"] - old_vol
        reasons = []
        if abs(move) >= config.MOVE_POINTS:
            reasons.append(f"price {'up' if move > 0 else 'down'} {abs(move) * 100:.0f} points "
                           f"({old_mid:.2f} -> {mid:.2f}) in ~{(now - ref_ts) / 60:.0f} min")
        if vol_jump >= config.VOL_SPIKE_USD:
            reasons.append(f"24h volume up ${vol_jump:,.0f}")
        if reasons and not db.recent_signal("mover", i, cooldown):
            db.add_signal("mover", l["question"], "; ".join(reasons), i,
                          f"https://polymarket.com/market/{l['slug']}",
                          {"from": round(old_mid, 3), "to": round(mid, 3), "move": round(move, 3),
                           "vol_jump": round(vol_jump)},
                          action="alert only - look for the news behind it")
            n += 1
    return n


# =====================================================================
#  4. SPORTS VALUE (Polymarket vs bookmakers)
# =====================================================================
class SportsStrategy:
    def __init__(self, db, broker):
        self.db, self.broker = db, broker

    def run(self, events, fetch=None, now=None):
        now = now or time.time()
        cache = sports.refresh_odds(self.db, **({"fetch": fetch} if fetch else {}), now=now)
        if now - cache.get("ts", 0) > config.ODDS_MAX_AGE_MINUTES * 60:
            return 0  # no odds, or too old to trust
        n = 0
        for o in sports.find_opportunities(events, cache.get("games", []), now):
            m = o["market"]
            if self.db.has_open(m.id):
                continue
            lbl = m.label(o["side"])
            sid = self.db.add_signal(
                "sports", m.question, f"{o['game']}: bookmakers {o['fair']:.0%} vs Polymarket {o['price']:.0%} "
                f"for {lbl} ({o['edge'] * 100:.1f} points cheap, {o['books']} books)", m.id, m.url,
                {"fair": round(o["fair"], 3), "price": o["price"], "edge": round(o["edge"], 3),
                 "sport": o["sport"], "books": o["books"]})
            p_yes = o["fair"] if o["side"] == "YES" else 1 - o["fair"]   # stored as the YES chance (Brier score)
            if self.broker.buy(m, o["side"], p_yes, "sports", signal_id=sid, stake=config.SPORTS_STAKE):
                n += 1
        self.db.set("last_sports", now)
        return n


# =====================================================================
#  4b. CRYPTO VALUE (Polymarket crypto price markets vs option maths)
# =====================================================================
class CryptoStrategy:
    def __init__(self, db, broker):
        self.db, self.broker = db, broker

    def run(self, events=None, feed=None, now=None):
        now = now or time.time()
        if config.CRYPTO_WEEKDAYS_ONLY and time.gmtime(now).tm_wday >= 5:
            self.db.set("last_crypto", now)
            return 0   # backtest: weekend trades lost money
        events = crypto.load_events() if events is None else events
        feed = feed or crypto.Feed(now)
        n = 0
        for o in crypto.find_opportunities(events, feed, now):
            if n >= config.CRYPTO_MAX_NEW_PER_SCAN:
                break
            m = o["market"]
            if self.db.has_open(m.id):
                continue
            lbl = m.label(o["side"])
            sid = self.db.add_signal(
                "crypto", m.question, f"{o['coin']} ${o['spot']:,.{0 if o['spot'] >= 100 else 4}f}, vol {o['vol']:.0%}: fair {o['fair']:.0%} "
                f"vs Polymarket {o['price']:.0%} for {lbl} ({o['edge'] * 100:.1f} points cheap)", m.id, m.url,
                {"fair": round(o["fair"], 3), "price": o["price"], "edge": round(o["edge"], 3), "coin": o["coin"],
                 "kind": o["kind"], "spot": o["spot"], "vol": round(o["vol"], 3)})
            p_yes = o["fair"] if o["side"] == "YES" else 1 - o["fair"]
            if self.broker.buy(m, o["side"], p_yes, "crypto", signal_id=sid, stake=config.CRYPTO_STAKE):
                n += 1
        self.db.set("last_crypto", now)
        return n


# =====================================================================
#  4c. WEATHER VALUE (city temperature markets vs forecast ensembles)
# =====================================================================
class WeatherStrategy:
    def __init__(self, db, broker):
        self.db, self.broker = db, broker

    def run(self, events=None, feed=None, now=None):
        now = now or time.time()
        events = weather.load_events() if events is None else events
        feed = feed or weather.Feed()
        n = 0
        for o in weather.find_opportunities(events, feed, now):
            if n >= config.WEATHER_MAX_NEW_PER_SCAN:
                break
            m = o["market"]
            if self.db.has_open(m.id):
                continue
            sid = self.db.add_signal(
                "weather", m.question, f"{o['station']} {o['day']}, {o['runs']} forecast runs: fair {o['fair']:.0%} "
                f"vs Polymarket {o['price']:.0%} for {m.label(o['side'])} ({o['edge'] * 100:.1f} points cheap)", m.id, m.url,
                {"fair": round(o["fair"], 3), "price": o["price"], "edge": round(o["edge"], 3),
                 "station": o["station"], "kind": o["kind"], "day": o["day"]})
            p_yes = o["fair"] if o["side"] == "YES" else 1 - o["fair"]
            if self.broker.buy(m, o["side"], p_yes, "weather", signal_id=sid, stake=config.WEATHER_STAKE):
                n += 1
        self.db.set("last_weather", now)
        return n


# =====================================================================
#  5 + 6. MOMENTUM and FAVOURITES (re-price the busiest markets every minute)
# =====================================================================
class FastScan:
    def __init__(self, db, broker):
        self.db, self.broker = db, broker

    def run(self, markets=None, now=None):
        now = now or time.time()
        markets = data.load_active_markets(config.FAST_MARKETS) if markets is None else markets
        ref_ts, ref = self.db.prices_at_or_before(now - config.MOMENTUM_WINDOW_MINUTES * 60)
        self.db.add_prices([(m.id, m.mid, m.vol24) for m in markets], now)
        n = 0
        if config.ENABLE_MOMENTUM and ref_ts and now - ref_ts <= config.MOMENTUM_WINDOW_MINUTES * 60 * 1.5:
            n += self.momentum(markets, ref, ref_ts, now)
        if config.ENABLE_FAVOURITES:
            n += self.favourites(markets, now)
        self.db.set("last_fast", now)
        return n

    def momentum(self, markets, ref, ref_ts, now):
        n = 0
        cooldown = now - config.MOMENTUM_COOLDOWN_HOURS * 3600
        for m in markets:
            if m.id not in ref or m.liquidity < config.MOMENTUM_MIN_LIQUIDITY or m.spread > config.MOMENTUM_MAX_SPREAD:
                continue
            move = m.mid - ref[m.id][0]
            if abs(move) < config.MOMENTUM_MIN_MOVE or not (0.10 < m.mid < 0.90):
                continue
            if self.db.recent_signal("momentum", m.id, cooldown) or self.db.has_open(m.id):
                continue
            side = "YES" if move > 0 else "NO"
            sid = self.db.add_signal(
                "momentum", m.question, f"{m.outcomes[0]} moved {move * 100:+.0f} points "
                f"({ref[m.id][0]:.2f} -> {m.mid:.2f}) in {(now - ref_ts) / 60:.0f} min: following it",
                m.id, m.url, {"move": round(move, 3), "from": round(ref[m.id][0], 3), "to": round(m.mid, 3)})
            if self.broker.buy(m, side, None, "momentum", signal_id=sid, stake=config.MOMENTUM_STAKE):
                n += 1
        return n

    def favourites(self, markets, now):
        n = 0
        for m in sorted(markets, key=lambda m: m.end_ts or 9e18):
            if n >= config.FAV_MAX_NEW_PER_SCAN:
                break
            end = m.end_ts
            if not end or not (0 < end - now <= config.FAV_MAX_HOURS * 3600):
                continue
            if m.liquidity < config.FAV_MIN_LIQUIDITY or m.spread > config.FAV_MAX_SPREAD or self.db.has_open(m.id):
                continue
            for side, price in (("YES", m.best_ask), ("NO", round(1 - m.best_bid, 4))):
                if config.FAV_MIN_PRICE <= price <= config.FAV_MAX_PRICE:
                    if self.db.recent_signal("favourite", m.id, now - 86400):
                        break
                    sid = self.db.add_signal(
                        "favourite", m.question, f"{m.label(side)} at {price:.2f}, resolves in "
                        f"{(end - now) / 3600:.0f}h", m.id, m.url, {"price": price, "hours": round((end - now) / 3600)})
                    if self.broker.buy(m, side, None, "favourites", signal_id=sid, stake=config.FAV_STAKE):
                        n += 1
                    break
        return n


# =====================================================================
#  POSITION UPKEEP
# =====================================================================
def mark_positions(db, get=None, now=None):
    """Update each open position's price, and sell any that hit an exit rule."""
    now = now or time.time()
    if get is None:
        batch = data.get_markets([p["market_id"] for p in db.open_positions()])
        get = batch.get
    for p in db.open_positions():
        m = get(p["market_id"])
        if not m:
            continue
        db.update_mark(p["id"], m.mid if p["side"] == "YES" else 1 - m.mid)
        rule = config.EXIT_RULES.get(p["strategy"])
        if not rule or m.closed or p["mode"] != "paper":
            continue
        sell = m.best_bid if p["side"] == "YES" else 1 - m.best_ask   # what we'd actually get
        reason = None
        if sell >= p["price"] + rule["take_profit"]:
            reason = "take profit"
        elif sell <= p["price"] - rule["stop_loss"]:
            reason = "stop loss"
        elif now - p["ts"] >= rule["max_hours"] * 3600:
            reason = "time limit"
        if reason:
            pnl = db.close_position_at(p["id"], sell, reason)
            db.log(f"EXIT ({reason}) {p['label'] or p['side']} {p['question'][:55]}: "
                   f"{'+' if pnl >= 0 else ''}${pnl:.2f}")
    return db.snapshot_equity()


def settle_positions(db, get=None):
    if get is None:
        batch = data.get_markets([p["market_id"] for p in db.open_positions()])
        get = batch.get
    n = 0
    for p in db.open_positions():
        m = get(p["market_id"])
        if m and m.closed and m.yes_final is not None:
            pnl = db.close_position(p["id"], m.yes_final)
            db.log(f"SETTLED {p['label'] or p['side']} {p['question'][:60]}: {'+' if pnl >= 0 else ''}${pnl:.2f}"
                   + (" (redeem winnings on polymarket.com)" if p["mode"] == "live" and pnl > 0 else ""))
            n += 1
    db.set("last_settle", time.time())
    return n
