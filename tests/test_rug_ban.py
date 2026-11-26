"""Rug ban (2026-11-26): after a 'pulled' exit or a losing 'rug_early' exit, no new entry on the same mint /
creator (executor.rug_ban_h) or the same symbol (executor.rug_ban_symbol_h). Profitable rug_early does not ban."""
import asyncio

import commands
import config
from agents.executor import Executor, rug_ban_reason
from bus import Bus
from conftest import FakeSrc, no_sleep
from notifier import Notifier

NOW = 1_800_000_000.0


def _coin(db, mint, symbol, creator=None):
    db.x("INSERT OR REPLACE INTO coins(mint, symbol, creator) VALUES(?,?,?)", (mint, symbol, creator))


def _closed(db, mint, symbol, hours_ago, reason, pnl, creator=None):
    _coin(db, mint, symbol, creator)
    t = NOW - hours_ago * 3600
    db.insert("positions", {"mint": mint, "opened_at": t - 300, "entry_price": 1.0, "size_usd": 10, "status": "closed",
                            "closed_at": t, "exit_reason": reason, "pnl_usd": pnl, "mode": "PAPER", "qty": 0,
                            "stop_pct": 10, "peak_price": 1.0})


def _ex(db):
    return Executor(db, Bus(db), FakeSrc(price=1.0, liq=50000), Notifier(db, Bus(db)), clock=lambda: NOW, sleep=no_sleep)


def _buy(db, mint):
    return asyncio.run(_ex(db).process({"mint": mint, "pair": {"price_usd": 1.0, "liq_usd": 50000}}))


def test_defaults_ranges_and_seed_keeps_live_value(db):
    assert config.DEFAULTS["executor"]["rug_ban_h"] == 168 and config.DEFAULTS["executor"]["rug_ban_symbol_h"] == 12
    assert config.RANGES["executor.rug_ban_h"] == (0, 720, 1) and config.RANGES["executor.rug_ban_symbol_h"] == (0, 168, 1)
    assert db.get("executor.rug_ban_h") == 168 and db.get("executor.rug_ban_symbol_h") == 12
    commands.set_setting(db, "executor.rug_ban_symbol_h", "24", "test")
    db.seed_settings()                                   # install / restart: INSERT OR IGNORE keeps the live value
    assert db.get("executor.rug_ban_symbol_h") == 24


def test_pulled_same_mint_banned_even_after_symbol_window(db):
    _closed(db, "M1", "JENSEN", 100, "pulled", -7.26)
    assert rug_ban_reason(db, "M1", NOW, 168, 12) == "rug yasağı: bu coin 100 sa önce çekildi → girmedim"
    assert _buy(db, "M1") is None
    assert "rug yasağı" in db.one("SELECT status_reason FROM coins WHERE mint='M1'")["status_reason"]
    assert db.one("SELECT decision FROM decisions WHERE agent='executor' AND mint='M1' ORDER BY id DESC")["decision"] == "skip"
    assert rug_ban_reason(db, "M1", NOW, 99, 12) is None   # window over


def test_symbol_copycat_banned_inside_window_only(db):
    _closed(db, "OLD", "jensen ", 1.0, "pulled", -7.26)
    _coin(db, "NEW", "JENSEN")
    why = rug_ban_reason(db, "NEW", NOW, 168, 12)
    assert why == "rug yasağı: JENSEN adlı coin 1 sa önce çekildi → girmedim"
    assert _buy(db, "NEW") is None and not db.open_positions()
    assert rug_ban_reason(db, "NEW", NOW + 10.5 * 3600, 168, 12)          # 11.5 h after the pull: still banned
    assert rug_ban_reason(db, "NEW", NOW + 11.5 * 3600, 168, 12) is None  # 12.5 h: past the window


def test_losing_rug_early_bans_profitable_rug_early_does_not(db):
    _closed(db, "L", "LOSER", 2, "rug_early", -4.87)
    _closed(db, "W", "WINNER", 2, "rug_early", 10.19)       # DCTY-style: early exit in profit
    _coin(db, "L2", "loser"); _coin(db, "W2", "winner")
    assert "rug erken çıkışıyla zararla kapandı" in rug_ban_reason(db, "L2", NOW, 168, 12)
    assert rug_ban_reason(db, "W2", NOW, 168, 12) is None
    assert rug_ban_reason(db, "W", NOW, 168, 12) is None


def test_pulled_in_profit_still_bans(db):
    _closed(db, "P", "ROCK", 3, "pulled", 6.63)
    _coin(db, "P2", "ROCK")
    assert rug_ban_reason(db, "P2", NOW, 168, 12)


def test_stop_loss_does_not_ban(db):
    _closed(db, "S", "STOPPY", 2, "stop", -3.0)
    _coin(db, "S2", "STOPPY")
    assert rug_ban_reason(db, "S2", NOW, 168, 12) is None


def test_same_creator_banned(db):
    _closed(db, "C1", "AAA", 30, "pulled", -6.92, creator="DevWallet111")
    _coin(db, "C2", "BBB", creator="DevWallet111")
    assert rug_ban_reason(db, "C2", NOW, 168, 12) == "rug yasağı: aynı yaratıcının coini 30 sa önce çekildi → girmedim"
    _coin(db, "C3", "CCC", creator="unknown")
    _closed(db, "C4", "DDD", 30, "pulled", -6.0, creator="unknown")     # 'unknown' creators never match each other
    assert rug_ban_reason(db, "C3", NOW, 168, 12) is None


def test_zero_disables(db):
    _closed(db, "M1", "Z", 1, "pulled", -7.0, creator="Dev")
    _coin(db, "M2", "Z", creator="Dev")
    assert rug_ban_reason(db, "M1", NOW, 0, 0) is None
    assert rug_ban_reason(db, "M2", NOW, 0, 12)                       # symbol still on
    assert rug_ban_reason(db, "M1", NOW, 0, 12)                       # same mint matches its own symbol
    assert rug_ban_reason(db, "M2", NOW, 168, 0)                      # creator still on
    db.set("executor.rug_ban_h", 0); db.set("executor.rug_ban_symbol_h", 0)
    db.set("executor.reentry_cooldown_min", 0)
    assert _buy(db, "M2") is not None


def test_survives_restart(db, tmp_path):
    from db import DB
    _closed(db, "M1", "JENSEN", 2, "pulled", -7.0)
    again = DB(db.path)                                              # fresh process on the same file
    _coin(again, "M9", "Jensen")
    assert rug_ban_reason(again, "M9", NOW, again.get("executor.rug_ban_h"), again.get("executor.rug_ban_symbol_h"))


def test_open_copy_also_banned(db):
    _closed(db, "OLD", "JENSEN", 1, "pulled", -7.0)
    _coin(db, "NEWC", "JENSEN")
    pid = asyncio.run(_ex(db).open_copy({"mint": "NEWC", "pair": {"price_usd": 1.0, "liq_usd": 50000}}))
    assert pid is None and not db.open_positions()
    assert "rug yasağı" in db.one("SELECT reason FROM decisions WHERE agent='executor' AND mint='NEWC' ORDER BY id DESC")["reason"]
