"""AGENT 4 · EXECUTOR — sizes and opens. NEVER places an order on FOMO.
PAPER: simulated fill with fees.py. LIVE: push [Buy on FOMO] + [Bought]; the position waits
[confirm_min] for the tap, else it expires. confirm_min=0 means no confirm wait: PAPER fills
immediately (as always); a LIVE signal stays pending until [Bought] and never auto-expires.
Size = stack × [stack_pct]%, bumped to (or skipped
under) [min_ticket_usd], capped at [max_liq_pct]% of pool liquidity ($40,000 → $800); a cap under the min ticket skips.
The risk settings (stop/trail start/trail/timeout/runner trail, plus tp_pct / tp_sell_frac) are snapshotted onto the position at open;
volatile coins (|5-min price change| >= risk.volatile_m5_pct) get them × risk.volatile_factor. PAPER fills pay
constant-product price impact (size / (liquidity/2)) on top of the FOMO fee.
Entry price (2026-11-13): the pool's on-chain price is read once just before the buy (onchain.read_price). Zincir more
than [entry_max_gap_pct] under DexScreener -> skip; zincir more than [entry_max_premium_pct] ABOVE DexScreener -> skip
(2026-11-18: entries 3%+ over Dex lost -$81 on 73 trades, the rest made +$22 on 27); otherwise the fill (and stop / trail / take-profit) uses the
on-chain price; unsupported pool / RPC failure -> DexScreener price as before."""
import fees
import fields
import links
from agents.base import Agent
from notifier import buy_button
from sources import FetchError


def size_ticket(stack, c, liq=None):
    t = round(stack * c["stack_pct"] / 100.0, 2)
    note = f"{c['stack_pct']:g}% of ${stack:.2f}"
    if t < c["min_ticket_usd"]:
        if c.get("below_min") == "bump" and stack >= c["min_ticket_usd"]:
            t, note = float(c["min_ticket_usd"]), f"{c['stack_pct']:g}% = ${t:.2f} → bumped to ${c['min_ticket_usd']:.2f}"
        else:
            return None, f"${t:.2f} under ${c['min_ticket_usd']:.2f} min ticket"
    if liq:
        cap = round(liq * c["max_liq_pct"] / 100.0, 2)
        if t > cap:
            t, note = cap, note + f" · capped at {c['max_liq_pct']:g}% of liquidity (${cap:.2f})"
            if t < c["min_ticket_usd"]:
                return None, f"pool too thin: {c['max_liq_pct']:g}% of ${liq:,.0f} liquidity = ${cap:.2f}, under ${c['min_ticket_usd']:.2f} min ticket"
    return t, note


SNAPSHOT = ("stop_pct", "trail_start_pct", "trail_pct", "timeout_h", "runner_trail_pct")
SNAPSHOT_PLAIN = ("tp_pct", "tp_sell_frac")  # frozen at open, not scaled by volatile_factor


def in_quiet_hours(now_ts, start_h, end_h, tz="Europe/Istanbul"):
    """True when now (desk time zone) is inside [start_h, end_h). Wraps past midnight (22 -> 6).
    start == end = never quiet."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    start_h, end_h = float(start_h) % 24, float(end_h) % 24
    if start_h == end_h:
        return False
    t = datetime.fromtimestamp(now_ts, ZoneInfo(tz or "Europe/Istanbul"))
    h = t.hour + t.minute / 60 + t.second / 3600
    return start_h <= h < end_h if start_h < end_h else (h >= start_h or h < end_h)


def quiet_reason(db, now_ts):
    """Quiet-hours entry filter (2026-11-20): no new positions 00-06 Europe/Istanbul by default. Since the
    f86c7b7 install, night 5 trades / 0 wins / -$4.31 vs day 13 / +$5.32; all-time night -$1.13/trade vs day
    -$0.83. Open positions are still managed. -> Turkish reason or None."""
    if not db.get("executor.quiet_hours_enabled", True):
        return None
    s, e = db.get("executor.quiet_start_h", 0), db.get("executor.quiet_end_h", 6)
    if in_quiet_hours(now_ts, s, e, db.get("desk.tz", "Europe/Istanbul")):
        return f"gece saati: giriş yok ({int(float(s)):02d}:00–{int(float(e)):02d}:00)"
    return None


def falling_knife_reason(m5, floor):
    """Skip a buy whose fresh 5-min change is under [executor.entry_min_m5_pct] (2026-11-19: all PAPER buys at
    m5 -15..-30%: 28 trades, 2 wins, -$54.60; zincir fills only: 20 trades, 1 win, -$20.42). None/0 = off."""
    if m5 is None or floor is None or float(floor) >= 0:
        return None
    m5, floor = float(m5), float(floor)
    return f"düşen bıçak: 5dk %{m5:.0f} < %{floor:g} → girmedim" if m5 < floor else None


def risk_snapshot(rc, volatile):
    """Risk lines frozen onto the position at open (later setting changes never move them).
    Volatile coins get × risk.volatile_factor here, once. Take-profit is snapshotted as-is."""
    f = float(rc.get("volatile_factor", 1)) if volatile else 1.0
    out = {k: round(float(rc[k]) * f, 4) for k in SNAPSHOT}
    out.update({k: float(rc[k]) for k in SNAPSHOT_PLAIN if k in rc})
    return out


def skip_warning(db):
    """PAPER start with below_min=skip and a stack under min_stack: every coin will be skipped."""
    c = db.section("executor")
    stack = stack_now(db)
    if c["below_min"] == "skip" and stack * c["stack_pct"] / 100 < c["min_ticket_usd"]:
        need = round(c["min_ticket_usd"] / (c["stack_pct"] / 100), 2)
        return (f"every coin will be skipped: {c['stack_pct']:g}% of ${stack:.2f} is under the "
                f"${c['min_ticket_usd']:.2f} min ticket (needs ${need:.2f})")
    return None


def stack_now(db):
    return float(db.get("desk.live_stack") or 0) if db.get("desk.mode") == "LIVE" else db.cash()


def open_count(db, source=None):
    """Open/pending/exiting positions. source='copy' counts only copy trades;
    any other value (or None) counts the scanner/executor book, not copy."""
    rows = db.open_positions()
    if source == "copy":
        return sum(1 for p in rows if p.get("source") == "copy")
    return sum(1 for p in rows if p.get("source") != "copy")


def _norm_sym(value):
    return (value or "").strip().casefold()


def coin_symbol(db, mint):
    row = db.one("SELECT symbol FROM coins WHERE mint=?", (mint,)) or {}
    return _norm_sym(row.get("symbol"))


def reentry_skip_reason(db, mint, now, cooldown_min):
    """Skip a buy on a mint/symbol that is already open, or that closed at a loss inside the cooldown.
    Same symbol is compared case-insensitively and trimmed (copycats reuse names).
    cooldown_min <= 0 turns only the loss-window off; an already-open mint/symbol is still skipped.
    Applies in PAPER and LIVE."""
    row = db.one("SELECT symbol FROM coins WHERE mint=?", (mint,)) or {}
    label = (row.get("symbol") or db.coin_name(mint) or "coin").strip() or "coin"
    sym = _norm_sym(row.get("symbol"))
    for p in db.open_positions():
        if p["mint"] == mint:
            return "already holding"
        if sym and coin_symbol(db, p["mint"]) == sym:
            return f"tekrar giriş beklemesi: {label} zaten açık"
    mins = float(cooldown_min or 0)
    if mins <= 0:
        return None
    recent = db.q(
        "SELECT p.mint, p.closed_at, c.symbol FROM positions p "
        "LEFT JOIN coins c ON c.mint = p.mint "
        "WHERE p.status='closed' AND p.pnl_usd < 0 AND p.closed_at IS NOT NULL AND p.closed_at > ? "
        "ORDER BY p.closed_at DESC",
        (now - mins * 60,),
    )
    for r in recent:
        if r["mint"] == mint or (sym and _norm_sym(r.get("symbol")) == sym):
            ago = max(0, int((now - float(r["closed_at"])) // 60))
            return f"tekrar giriş beklemesi: {label} {ago} dk önce zararla kapandı"
    return None


RUG_EXITS = ("pulled", "rug_early")


def rug_ban_reason(db, mint, now, mint_h=168, symbol_h=12):
    """Rug ban (2026-11-26): after a 'pulled' exit (any PnL) or a LOSING 'rug_early' exit, no new entry
    (Executor and copy) on the same mint or the same creator wallet for [executor.rug_ban_h] hours, and on the
    same symbol (case-insensitive, trimmed; copycat relaunches like JENSEN were new mints from new creators)
    for [executor.rug_ban_symbol_h] hours. Each 0 = off. A profitable rug_early (left early on a SOL drain while
    in profit) does not ban. Read from the positions table, so it survives restarts. 389 PAPER trades:
    same-symbol re-entries inside 12 h after such an exit: 4 trades, 1 win, -$11.89 (JENSEN x2, FOMO,
    GTA 6 Coin); 36 h+ windows turned positive, so the symbol ban is short. -> Turkish reason or None."""
    mint_h, symbol_h = float(mint_h or 0), float(symbol_h or 0)
    longest = max(mint_h, symbol_h)
    if longest <= 0:
        return None
    me = db.one("SELECT symbol, creator FROM coins WHERE mint=?", (mint,)) or {}
    sym = _norm_sym(me.get("symbol"))
    creator = (me.get("creator") or "").strip()
    if creator.lower() in ("", "unknown", "none"):
        creator = None
    rows = db.q(
        "SELECT p.mint, p.closed_at, p.exit_reason, p.pnl_usd, c.symbol, c.creator FROM positions p "
        "LEFT JOIN coins c ON c.mint = p.mint "
        "WHERE p.status='closed' AND p.closed_at IS NOT NULL AND p.closed_at > ? "
        "AND (p.exit_reason='pulled' OR (p.exit_reason='rug_early' AND p.pnl_usd < 0)) "
        "ORDER BY p.closed_at DESC",
        (now - longest * 3600,),
    )
    label = (me.get("symbol") or db.coin_name(mint) or "coin").strip() or "coin"
    for r in rows:
        age_h = (now - float(r["closed_at"])) / 3600
        how = "çekildi" if r["exit_reason"] == "pulled" else "rug erken çıkışıyla zararla kapandı"
        ago = f"{age_h:.0f} sa önce" if age_h >= 1 else f"{int(age_h * 60)} dk önce"
        if mint_h > 0 and age_h < mint_h:
            if r["mint"] == mint:
                return f"rug yasağı: bu coin {ago} {how} → girmedim"
            if creator and (r.get("creator") or "").strip() == creator:
                return f"rug yasağı: aynı yaratıcının coini {ago} {how} → girmedim"
        if symbol_h > 0 and age_h < symbol_h and sym and _norm_sym(r.get("symbol")) == sym:
            return f"rug yasağı: {label} adlı coin {ago} {how} → girmedim"
    return None


class Executor(Agent):
    name = "executor"

    async def fresh(self, mint):
        try:
            return fields.best_pair(await self.src.dex_pairs([mint]))
        except FetchError as e:
            if e.status == 429:
                await self.backoff_429()
            return None
        except Exception:
            return None

    @staticmethod
    def recheck(ref, now_pair, c):
        if not now_pair or not now_pair.get("price_usd"):
            return False, "recheck: no fresh price"
        l0, l1 = ref.get("liq_usd") or 0, now_pair.get("liq_usd") or 0
        if l0 and (l0 - l1) / l0 * 100 > c["recheck_liq_drop_pct"]:
            return False, f"liquidity -{(l0 - l1) / l0 * 100:.0f}% since Scanner"
        p0, p1 = ref.get("price_usd") or 0, now_pair["price_usd"]
        if p0 and abs(p1 - p0) / p0 * 100 > c["recheck_price_move_pct"]:
            return False, f"price {(p1 - p0) / p0 * 100:+.0f}% since Scanner"
        return True, "ok"

    async def process(self, ev):
        mint = ev["mint"]
        c = self.cfg()
        mode = self.db.get("desk.mode", "PAPER")
        now = self.clock()
        name = self.db.coin_name(mint)
        quiet = quiet_reason(self.db, now)
        if quiet:
            return self._skip(mint, quiet)
        if open_count(self.db) >= c["max_open"]:
            return self._skip(mint, f"{c['max_open']} positions already open")
        blocked = reentry_skip_reason(self.db, mint, now, c.get("reentry_cooldown_min", 60))
        if blocked:
            return self._skip(mint, blocked)
        banned = rug_ban_reason(self.db, mint, now, c.get("rug_ban_h", 168), c.get("rug_ban_symbol_h", 12))
        if banned:
            return self._skip(mint, banned)
        ref = ev.get("pair") or {}
        p1 = await self.fresh(mint)
        ok, why = self.recheck(ref, p1, c)
        if not ok:
            return self._skip(mint, why)
        from agents.analyst import m5_cap_reason      # same cap on the fresh pair just before the buy
        capped = m5_cap_reason(p1.get("chg_m5"), self.db.get("analyst.max_m5_change_pct", 100))
        if capped:
            return self._skip(mint, capped)
        falling = falling_knife_reason(p1.get("chg_m5"), c.get("entry_min_m5_pct", -15))
        if falling:
            return self._skip(mint, falling)
        size, note = size_ticket(stack_now(self.db), c, p1.get("liq_usd"))
        if size is None:
            return self._skip(mint, note)
        dex_market = p1["price_usd"]
        liq = p1.get("liq_usd")
        chain = await self.entry_chain_price(mint, p1, c)
        if chain.get("skip"):
            return self._skip(mint, chain["skip"])
        market = chain.get("usd") or dex_market
        fee = fees.side_fee(size, float(self.db.get("desk.fees_ref_discount", 0.10)))
        rc = self.db.section("risk")
        m5 = p1.get("chg_m5")
        volatile = m5 is not None and abs(float(m5)) >= float(rc.get("volatile_m5_pct", 15))
        snap = risk_snapshot(rc, volatile)
        stop_pct = snap["stop_pct"]
        risk_note = (f"volatil (5dk {float(m5):+.0f}%) · stop {stop_pct:g}%" if volatile else f"stop {stop_pct:g}%")
        price, impact = (fees.buy_impact(size - fee, market, liq) if mode == "PAPER" else (market, 0.0))
        note = f"{note} · {risk_note}" + (f" · impact {impact:.2f}%" if impact else "") + f" · fiyat: {chain['note']}"
        link = links.coin_url(mint, "solana")
        sid = self.db.insert("signals", {"mint": mint, "ts": now, "price": price, "size_usd": size, "stack_pct": c["stack_pct"],
                                         "link": link, "mode": mode, "status": "filled" if mode == "PAPER" else "pending",
                                         "side": "buy", "reason": note})
        pos = {"mint": mint, "opened_at": now, "entry_price": price, "size_usd": size, "peak_price": price,
               **snap, "stop_price": price * (1 - stop_pct / 100), "trail_active": 0, "mode": mode,
               "entry_fee": fee, "fees_usd": fee, "last_price": price, "signal_id": sid,
               "volatile": int(volatile), "m5_change_pct": None if m5 is None else float(m5),
               "entry_liq_usd": liq, "last_liq_usd": liq, "market_entry_price": market, "entry_impact_pct": impact,
               "price_source": "zincir" if chain.get("usd") else "DexScreener", "dex_entry_price": dex_market,
               "entry_native": chain.get("native"), "entry_quote_usd": chain.get("quote_usd"), "entry_gap_pct": chain.get("gap")}
        if mode == "PAPER":
            pid = self.db.insert("positions", {**pos, "status": "open", "qty": (size - fee) / price})
            self.db.move_cash(-size, f"paper buy {name} #{pid}", "PAPER")
            self.bus.activity("bought", mint, "executor", f"Bought {name}", f"Executor · {note}", f"${size:.2f}")
            await self.notifier.push("bought", f"Bought {name} · ${size:.2f} · {risk_note}", mint=mint, buttons=[buy_button(mint)])
        else:
            pid = self.db.insert("positions", {**pos, "status": "pending", "qty": 0})
            await self.notifier.push("buy", f"Buy {name} · ${size:.2f} · {risk_note}", mint=mint,
                                     buttons=[buy_button(mint), {"label": "Bought", "action": "bought", "mint": mint}])
        self.decide(mint, "open" if mode == "PAPER" else "signal", f"{mode} ${size:.2f} @ {price:.8g} · {note}")
        self.log.info("%s %s size=%.2f price=%s fee=%.4f %s", mode, mint, size, price, fee, note)
        return pid

    async def entry_chain_price(self, mint, p1, c):
        """On-chain price of the pool once, right before the buy (onchain.read_price).
        -> {"skip": text} when zincir is more than [entry_max_gap_pct] under DexScreener, or more than
        [entry_max_premium_pct] above it (each 0 = off);
        {"usd", "native", "quote_usd", "gap", "kind", "note"} to fill at the on-chain price;
        {"note"} only (DexScreener fill) when the pool is unsupported or the RPC fails."""
        from onchain import read_price
        rpc = getattr(self.src, "rpc", None)
        if self.db.get("risk.price_source", "auto") != "auto" or rpc is None:
            return {"note": "DexScreener"}
        pool = p1.get("pair_address") or (self.db.one("SELECT pool FROM coins WHERE mint=?", (mint,)) or {}).get("pool")
        dex_usd, dex_native = p1.get("price_usd"), p1.get("price_native")
        if not pool or not dex_usd or not dex_native:
            return self._chain_fallback(mint, "DexScreener priceNative / pool missing")
        try:
            got, why = await read_price(rpc, pool, mint, sleep=self.sleep)
        except Exception as e:                   # never let the entry read kill a buy
            got, why = None, type(e).__name__
        if not got:
            return self._chain_fallback(mint, why)
        gap = (got["price_native"] / float(dex_native) - 1) * 100
        lim = float(c.get("entry_max_gap_pct", 15) or 0)
        name = self.db.coin_name(mint)
        if lim > 0 and gap < -lim:
            return {"skip": f"fiyat uyuşmazlığı: zincir %{-gap:.0f} düşük → girmedim"}
        prem = float(c.get("entry_max_premium_pct", 3) or 0)
        if prem > 0 and gap > prem:
            return {"skip": f"pahalı giriş: zincir Dex'ten %{gap:.1f} yüksek (> %{prem:g}) → girmedim"}
        quote_usd = float(dex_usd) / float(dex_native)
        usd = got["price_native"] * quote_usd
        self.decide(mint, "entry_price", f"{name}: zincir fiyatı DexScreener'a göre {gap:+.1f}% ({got['kind']}) · zincir fiyatından girildi",
                    {"kind": got["kind"], "chainNative": got["price_native"], "dexNative": float(dex_native), "gapPct": round(gap, 2)})
        return {"usd": usd, "native": got["price_native"], "quote_usd": quote_usd, "gap": round(gap, 2), "kind": got["kind"],
                "note": f"zincir ({got['kind']}, Dex'e göre {gap:+.1f}%)"}

    def _chain_fallback(self, mint, why):
        self.log.info("%s entry on-chain price unavailable (%s) -> DexScreener", mint, why)
        self.decide(mint, "entry_price", f"{self.db.coin_name(mint)}: zincir fiyatı okunamadı ({why}) · DexScreener fiyatından girildi",
                    {"reason": why})
        return {"note": "DexScreener (zincir okunamadı)"}

    async def open_copy(self, ev):
        """Open a PAPER position for the copy agent. Uses ticket sizing, on-chain entry
        price (entry_max_gap_pct) and the risk snapshot. Does not count against
        executor.max_open (copy.max_open is checked by the copy agent). LIVE is refused.
        Activity / push are left to the copy agent (Turkish texts)."""
        mint = ev["mint"]
        c = self.cfg()
        mode = self.db.get("desk.mode", "PAPER")
        now = self.clock()
        if mode != "PAPER":
            return self._skip(mint, "kopya sadece PAPER'da açılır")
        quiet = quiet_reason(self.db, now)
        if quiet:
            return self._skip(mint, quiet)
        cap = int(self.db.get("copy.max_open", 3) or 0)
        if open_count(self.db, "copy") >= cap:
            return self._skip(mint, f"kopya limiti doldu ({cap})")
        blocked = reentry_skip_reason(self.db, mint, now, c.get("reentry_cooldown_min", 60))
        if blocked:
            return self._skip(mint, blocked)
        banned = rug_ban_reason(self.db, mint, now, c.get("rug_ban_h", 168), c.get("rug_ban_symbol_h", 12))
        if banned:
            return self._skip(mint, banned)
        p1 = ev.get("pair") or await self.fresh(mint)
        if not p1 or not p1.get("price_usd"):
            return self._skip(mint, "recheck: no fresh price")
        size, note = size_ticket(stack_now(self.db), c, p1.get("liq_usd"))
        if size is None:
            return self._skip(mint, note)
        dex_market = p1["price_usd"]
        liq = p1.get("liq_usd")
        chain = await self.entry_chain_price(mint, p1, c)
        if chain.get("skip"):
            return self._skip(mint, chain["skip"])
        market = chain.get("usd") or dex_market
        fee = fees.side_fee(size, float(self.db.get("desk.fees_ref_discount", 0.10)))
        rc = self.db.section("risk")
        m5 = p1.get("chg_m5")
        volatile = m5 is not None and abs(float(m5)) >= float(rc.get("volatile_m5_pct", 15))
        snap = risk_snapshot(rc, volatile)
        stop_pct = snap["stop_pct"]
        risk_note = (f"volatil (5dk {float(m5):+.0f}%) · stop {stop_pct:g}%" if volatile else f"stop {stop_pct:g}%")
        price, impact = fees.buy_impact(size - fee, market, liq)
        extra = ev.get("note") or "kopya"
        note = f"{note} · {risk_note}" + (f" · impact {impact:.2f}%" if impact else "") + f" · fiyat: {chain['note']} · {extra}"
        link = links.coin_url(mint, "solana")
        sid = self.db.insert("signals", {"mint": mint, "ts": now, "price": price, "size_usd": size, "stack_pct": c["stack_pct"],
                                         "link": link, "mode": "PAPER", "status": "filled",
                                         "side": "buy", "reason": note})
        pos = {"mint": mint, "opened_at": now, "entry_price": price, "size_usd": size, "peak_price": price,
               **snap, "stop_price": price * (1 - stop_pct / 100), "trail_active": 0, "mode": "PAPER",
               "entry_fee": fee, "fees_usd": fee, "last_price": price, "signal_id": sid,
               "volatile": int(volatile), "m5_change_pct": None if m5 is None else float(m5),
               "entry_liq_usd": liq, "last_liq_usd": liq, "market_entry_price": market, "entry_impact_pct": impact,
               "price_source": "zincir" if chain.get("usd") else "DexScreener", "dex_entry_price": dex_market,
               "entry_native": chain.get("native"), "entry_quote_usd": chain.get("quote_usd"), "entry_gap_pct": chain.get("gap"),
               "source": "copy", "copy_handle": ev.get("handle"), "copy_wallet": ev.get("wallet"),
               "copy_sig": ev.get("sig"), "copy_start_qty": ev.get("start_qty"),
               "status": "open", "qty": (size - fee) / price}
        pid = self.db.insert("positions", pos)
        name = self.db.coin_name(mint)
        self.db.move_cash(-size, f"paper buy {name} #{pid} copy", "PAPER")
        self.decide(mint, "open", f"PAPER copy ${size:.2f} @ {price:.8g} · {note}")
        self.log.info("PAPER copy %s size=%.2f price=%s fee=%.4f %s", mint, size, price, fee, note)
        return pid

    async def expire_pending(self):
        """LIVE: no [Bought] tap within [confirm_min] → the signal expires (nothing was bought).
        confirm_min<=0: no window, so nothing expires (and there is no sleep/division on 0)."""
        mins = float(self.db.get("executor.confirm_min", 5))
        if mins <= 0:
            return
        lim = mins * 60
        for p in self.db.q("SELECT * FROM positions WHERE status='pending' AND opened_at<?", (self.clock() - lim,)):
            self.db.update("positions", "id=?", (p["id"],), {"status": "expired", "closed_at": self.clock()})
            self.db.update("signals", "id=?", (p["signal_id"],), {"status": "expired"})
            self.decide(p["mint"], "expired", "no [Bought] tap in time")

    def _skip(self, mint, reason):
        self.db.update("coins", "mint=?", (mint,), {"status": "skipped", "status_reason": reason})
        self.db.skip(mint, self.name, reason)
        self.decide(mint, "skip", reason)
        self.log.info("skip %s %s", mint, reason)
        return None

    async def run(self):
        import asyncio
        await asyncio.gather(self.queue_loop("executor", self.process), self.loop("executor.tick_s", self.expire_pending))
