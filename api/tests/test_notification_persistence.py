"""
Unit & contract tests for Stage 2/3 (v0.8.6):
  1. NotificationSetting persistence & startup hydration across restarts
  2. NotifiedSignal dedup persistence across restarts (v8 & Macro Cycle, retry on failed send)
  3. Zero-look-ahead causal forward-test ledger evaluation (24h/72h/7d/MFE/MAE + exit events)
  4. FastAPI /notifications/config & /notifications/ledger API contracts
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.core import signal_scanner
from api.db import crud
from api.db.database import Base
from api.db.models import MarketDataPoint, NotificationSetting, NotifiedSignal


def _make_sqlite_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def _factory():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    return _factory


@pytest.fixture(autouse=True)
def _restore_scanner_globals():
    snapshot = (
        signal_scanner._notifications_enabled,
        list(signal_scanner._monitored_symbols),
        signal_scanner._enable_mtf_filter,
        signal_scanner._enable_protection,
        signal_scanner._allow_intraday_prealert,
        signal_scanner._enable_v8_alerts,
        signal_scanner._enable_macro_cycle_alerts,
        signal_scanner._db_persistence_enabled,
        {k: set(v) for k, v in signal_scanner._notified_signal_keys.items()},
        {k: set(v) for k, v in signal_scanner._notified_macro_cycle_keys.items()},
        dict(signal_scanner._last_notified),
        list(signal_scanner._recent_directional_signals),
    )
    try:
        yield
    finally:
        (
            signal_scanner._notifications_enabled,
            signal_scanner._monitored_symbols,
            signal_scanner._enable_mtf_filter,
            signal_scanner._enable_protection,
            signal_scanner._allow_intraday_prealert,
            signal_scanner._enable_v8_alerts,
            signal_scanner._enable_macro_cycle_alerts,
            signal_scanner._db_persistence_enabled,
            signal_scanner._notified_signal_keys,
            signal_scanner._notified_macro_cycle_keys,
            signal_scanner._last_notified,
            signal_scanner._recent_directional_signals,
        ) = snapshot


def test_notification_config_persists_across_restart():
    factory = _make_sqlite_factory()

    signal_scanner._notifications_enabled = True
    signal_scanner._monitored_symbols = list(signal_scanner.DEFAULT_SYMBOLS)
    signal_scanner._enable_mtf_filter = True
    signal_scanner._enable_protection = True
    signal_scanner._allow_intraday_prealert = False
    signal_scanner._enable_v8_alerts = True
    signal_scanner._enable_macro_cycle_alerts = True

    # 1. Initial boot seeds singleton NotificationSetting row
    seeded = signal_scanner.init_scanner_state_from_db(session_factory=factory)
    assert seeded["persisted"] is True
    assert seeded["enabled"] is True
    assert seeded["enable_v8_alerts"] is True

    # 2. User toggles several flags and narrows monitored symbols
    updated = signal_scanner.update_notification_config(
        enabled=False,
        monitored_symbols=["BTC/USDT", "SOL/USDT"],
        enable_mtf_filter=False,
        enable_protection=False,
        allow_intraday_prealert=True,
        enable_v8_alerts=False,
        enable_macro_cycle_alerts=False,
        persist=True,
        session_factory=factory,
    )
    assert updated["enabled"] is False
    assert updated["enable_v8_alerts"] is False
    assert updated["monitored_symbols"] == ["BTC/USDT", "SOL/USDT"]

    # 3. Simulate container restart by resetting in-memory globals
    signal_scanner._notifications_enabled = True
    signal_scanner._monitored_symbols = ["HYPE/USDT"]
    signal_scanner._enable_mtf_filter = True
    signal_scanner._enable_protection = True
    signal_scanner._allow_intraday_prealert = False
    signal_scanner._enable_v8_alerts = True
    signal_scanner._enable_macro_cycle_alerts = True
    signal_scanner._db_persistence_enabled = False

    # 4. Re-hydrate from DB -> must match persisted settings
    restored = signal_scanner.init_scanner_state_from_db(session_factory=factory)
    assert restored["persisted"] is True
    assert restored["enabled"] is False
    assert restored["monitored_symbols"] == ["BTC/USDT", "SOL/USDT"]
    assert restored["enable_mtf_filter"] is False
    assert restored["enable_protection"] is False
    assert restored["allow_intraday_prealert"] is True
    assert restored["enable_v8_alerts"] is False
    assert restored["enable_macro_cycle_alerts"] is False


def test_v8_signal_dedup_persists_across_restart_and_skips_failed_send():
    factory = _make_sqlite_factory()

    now_sec = 1_790_000_025
    closed_bar_t = 1_790_000_000 - 3600
    unclosed_bar_t = 1_790_000_000

    price_bars = [
        {"time": closed_bar_t - 3600, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
        {"time": closed_bar_t, "open": 100.0, "high": 101.0, "low": 99.0, "close": 102.5},
        {"time": unclosed_bar_t, "open": 102.5, "high": 103.0, "low": 102.0, "close": 102.8},
    ]

    def fake_market_data(symbol, timeframe="1h", **kwargs):
        return {
            "data": {"price": price_bars},
            "indicators": {
                "lsur_markers": [
                    {
                        "time": closed_bar_t,
                        "direction": "bullish",
                        "score": 5.5,
                        "strategy_type": "breakout",
                        "archetype": "Breakout",
                        "text": "⚡(3G) 5.5/10 [B] Z+CVD↑",
                    }
                ]
            },
        }

    signal_scanner._notifications_enabled = True
    signal_scanner._monitored_symbols = ["BTC/USDT"]
    signal_scanner._allow_intraday_prealert = False
    signal_scanner.init_scanner_state_from_db(session_factory=factory)

    sent_calls = []
    send_should_succeed = False

    async def fake_send_chart(text, **kwargs):
        sent_calls.append(text)
        return send_should_succeed

    with patch("api.core.signal_scanner.send_signal_with_chart", side_effect=fake_send_chart), \
         patch("api.core.signal_scanner.time.time", return_value=float(now_sec)), \
         patch("api.core.signal_scanner.asyncio.sleep", return_value=None):
        # 1. Failed send -> 0 rows persisted, retry remains allowed
        asyncio.run(
            signal_scanner.scan_and_notify(
                timeframes=["1h"],
                market_data_fn=fake_market_data,
                persist_to_db=True,
                session_factory=factory,
            )
        )
        with factory() as db:
            assert db.query(NotifiedSignal).count() == 0

        # 2. Retry succeeds -> persisted to notified_signals
        send_should_succeed = True
        asyncio.run(
            signal_scanner.scan_and_notify(
                timeframes=["1h"],
                market_data_fn=fake_market_data,
                persist_to_db=True,
                session_factory=factory,
            )
        )
        with factory() as db:
            rows = db.query(NotifiedSignal).all()
            assert len(rows) == 1
            assert rows[0].dedup_key == f"v8:BTC/USDT:1h:{closed_bar_t}:breakout"
            assert rows[0].entry_price == pytest.approx(102.5)
            assert rows[0].archetype == "Breakout"

        # 3. Simulate container restart: wipe memory state, reload from DB, scan again
        signal_scanner._notified_signal_keys.clear()
        signal_scanner._last_notified.clear()
        signal_scanner._recent_directional_signals.clear()
        signal_scanner.init_scanner_state_from_db(session_factory=factory)

        sent_before_restart_scan = len(sent_calls)
        asyncio.run(
            signal_scanner.scan_and_notify(
                timeframes=["1h"],
                market_data_fn=fake_market_data,
                persist_to_db=True,
                session_factory=factory,
            )
        )
        assert len(sent_calls) == sent_before_restart_scan


def test_macro_cycle_dedup_persists_across_restart_with_exit_metadata():
    factory = _make_sqlite_factory()

    closed_bar = 1_760_000_000
    unclosed_bar = closed_bar + 86400
    now_sec = unclosed_bar + 3600

    price_bars = [
        {"time": closed_bar - 86400, "open": 95.0, "high": 100.0, "low": 94.0, "close": 98.0, "volume": 100.0},
        {"time": closed_bar, "open": 98.0, "high": 220.0, "low": 97.0, "close": 215.0, "volume": 200.0},
        {"time": unclosed_bar, "open": 215.0, "high": 225.0, "low": 210.0, "close": 220.0, "volume": 150.0},
    ]

    def fake_macro_data(symbol, timeframe="1d", **kwargs):
        if "BTC" in symbol:
            markers = [
                {
                    "time": closed_bar,
                    "direction": "bullish",
                    "cycle_event": "BEAR_BOTTOM_V16",
                    "archetype": "MacroEntry",
                    "price": 104.0,
                    "base_stop": 91.5,
                    "mayer": 0.92,
                    "text": "Phase 1.6 熊市大底",
                }
            ]
        else:
            markers = [
                {
                    "time": closed_bar,
                    "direction": "bearish",
                    "cycle_event": "EUPHORIA_TOP_V16",
                    "archetype": "MacroExit",
                    "price": 215.0,
                    "mayer": 1.98,
                    "realized_pnl_pct": 106.73,
                    "text": "Phase 1.6 過熱逃頂",
                }
            ]
        return {
            "data": {"price": price_bars},
            "indicators": {
                "lsur_markers": markers,
                "macro_cycle_state": {"mayer_multiple": 1.98, "dd_180_pct": 5.0},
            },
        }

    signal_scanner._notifications_enabled = True
    signal_scanner._enable_macro_cycle_alerts = True
    signal_scanner._monitored_symbols = ["BTC/USDT", "ETH/USDT"]
    signal_scanner.init_scanner_state_from_db(session_factory=factory)

    sent = []

    async def fake_send_chart(text, **kwargs):
        sent.append(text)
        return True

    with patch("api.core.signal_scanner.send_signal_with_chart", side_effect=fake_send_chart), \
         patch("api.core.signal_scanner.time.time", return_value=float(now_sec)), \
         patch("api.core.signal_scanner.asyncio.sleep", return_value=None):
        asyncio.run(
            signal_scanner.scan_macro_cycle_and_notify(
                market_data_fn=fake_macro_data,
                persist_to_db=True,
                session_factory=factory,
            )
        )
        assert len(sent) == 2

        with factory() as db:
            rows = crud.get_notified_signals(db, strategy_mode="macro_cycle")
            assert len(rows) == 2
            by_type = {r.signal_type: r for r in rows}
            assert by_type["BEAR_BOTTOM_V16"].symbol == "BTC/USDT"
            assert by_type["BEAR_BOTTOM_V16"].base_stop == pytest.approx(91.5)
            assert by_type["EUPHORIA_TOP_V16"].symbol == "ETH/USDT"
            assert by_type["EUPHORIA_TOP_V16"].realized_pnl_pct == pytest.approx(106.73)

        # Restart wipe -> hydrate -> second scan sends 0 duplicates
        signal_scanner._notified_macro_cycle_keys.clear()
        signal_scanner.init_scanner_state_from_db(session_factory=factory)
        asyncio.run(
            signal_scanner.scan_macro_cycle_and_notify(
                market_data_fn=fake_macro_data,
                persist_to_db=True,
                session_factory=factory,
            )
        )
        assert len(sent) == 2


def test_evaluate_signal_ledger_causal_metrics_and_exit_events():
    factory = _make_sqlite_factory()
    base_ts = 1_760_000_000  # arbitrary aligned UTC epoch

    with factory() as db:
        # Build 1h candles for BTC/USDT over 8 days (192 bars)
        # Bar 0 (trigger candle for bullish v8): extreme intrabar spike high=999, low=1 -> MUST BE IGNORED (zero look-ahead)
        # Forward bars 1..24: price rallies from 100 -> high 120, closes bar 24 at 110 (+10%)
        # Forward bars 25..72: drops to low 95, closes bar 72 at 105 (+5%)
        # Forward bars 73..168 (7d): closes bar 168 at 115 (+15%)
        candles = []
        for idx in range(192):
            ts = base_ts + idx * 3600
            if idx == 0:
                o, h, l, c = 100.0, 999.0, 1.0, 100.0
            elif 1 <= idx <= 24:
                c = 110.0 if idx == 24 else 104.0
                h = 120.0 if idx == 12 else 106.0
                l = 98.0
                o = 100.0
            elif 25 <= idx <= 72:
                c = 105.0 if idx == 72 else 102.0
                h = 106.0
                l = 95.0 if idx == 40 else 99.0
                o = 103.0
            else:
                c = 115.0 if idx == 168 else 112.0
                h = 116.0
                l = 104.0
                o = 111.0
            candles.append(
                MarketDataPoint(
                    timestamp=datetime.fromtimestamp(ts, tz=timezone.utc),
                    exchange="okx",
                    symbol="BTC/USDT",
                    timeframe="1h",
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=1000.0,
                )
            )

        # Also seed 1d candles for macro exit event starting at base_ts + 86400
        for d_idx in range(10):
            ts_d = base_ts + (d_idx + 1) * 86400
            c_d = 190.0 if d_idx == 1 else (180.0 if d_idx >= 3 else 195.0)
            candles.append(
                MarketDataPoint(
                    timestamp=datetime.fromtimestamp(ts_d, tz=timezone.utc),
                    exchange="okx",
                    symbol="BTC/USDT",
                    timeframe="1d",
                    open=200.0,
                    high=202.0,
                    low=c_d - 2.0,
                    close=c_d,
                    volume=5000.0,
                )
            )
        db.add_all(candles)

        # Entry 1: v8 bullish at bar 0 (entry_price=100)
        crud.record_notified_signal(
            db,
            dedup_key=f"v8:BTC/USDT:1h:{base_ts}:breakout",
            strategy_mode="legacy_v8",
            symbol="BTC/USDT",
            timeframe="1h",
            signal_time=datetime.fromtimestamp(base_ts, tz=timezone.utc),
            sent_at=datetime.fromtimestamp(base_ts + 3625, tz=timezone.utc),
            direction="bullish",
            signal_type="breakout",
            archetype="Breakout",
            score=6.0,
            entry_price=100.0,
            is_prealert=False,
        )
        # Entry 2: v8 bearish at bar 0 (entry_price=100) -> inverted PnL signs
        crud.record_notified_signal(
            db,
            dedup_key=f"v8:BTC/USDT:1h:{base_ts}:reversion",
            strategy_mode="legacy_v8",
            symbol="BTC/USDT",
            timeframe="1h",
            signal_time=datetime.fromtimestamp(base_ts, tz=timezone.utc),
            sent_at=datetime.fromtimestamp(base_ts + 3625, tz=timezone.utc),
            direction="bearish",
            signal_type="reversion",
            archetype="Reversion",
            score=4.0,
            entry_price=100.0,
            is_prealert=False,
        )
        # Exit event: macro_cycle bearish EUPHORIA_TOP_V16 at bar base_ts + 86400 (entry=200)
        exit_ts = base_ts + 86400
        crud.record_notified_signal(
            db,
            dedup_key=f"macro:BTC/USDT:1d:{exit_ts}:EUPHORIA_TOP_V16",
            strategy_mode="macro_cycle",
            symbol="BTC/USDT",
            timeframe="1d",
            signal_time=datetime.fromtimestamp(exit_ts, tz=timezone.utc),
            sent_at=datetime.fromtimestamp(exit_ts + 86700, tz=timezone.utc),
            direction="bearish",
            signal_type="EUPHORIA_TOP_V16",
            archetype="MacroExit",
            entry_price=200.0,
            realized_pnl_pct=95.5,
            is_prealert=False,
        )

        rows = crud.get_notified_signals(db, limit=20)
        now_eval = float(base_ts + 10 * 86400)
        res = crud.evaluate_signal_ledger(db, rows, live_prices={"BTC/USDT": 115.0}, now_ts=now_eval)

    by_key = {item["dedup_key"]: item for item in res["items"]}

    bull = by_key[f"v8:BTC/USDT:1h:{base_ts}:breakout"]
    assert bull["status"] == "matured"
    assert bull["pnl_24h_pct"] == pytest.approx(10.0)
    assert bull["pnl_72h_pct"] == pytest.approx(5.0)
    assert bull["pnl_7d_pct"] == pytest.approx(15.0)
    assert bull["mark_to_market_pct"] == pytest.approx(15.0)
    # Trigger bar had high=999, low=1, which MUST NOT leak into causal forward MFE/MAE:
    assert bull["mfe_pct"] == pytest.approx(20.0)
    assert bull["mae_pct"] == pytest.approx(-5.0)

    bear = by_key[f"v8:BTC/USDT:1h:{base_ts}:reversion"]
    assert bear["pnl_24h_pct"] == pytest.approx(-10.0)
    assert bear["pnl_72h_pct"] == pytest.approx(-5.0)
    assert bear["pnl_7d_pct"] == pytest.approx(-15.0)
    assert bear["mark_to_market_pct"] == pytest.approx(-15.0)
    # Short MFE=(100-95)/100=+5%, MAE=(100-120)/100=-20%
    assert bear["mfe_pct"] == pytest.approx(5.0)
    assert bear["mae_pct"] == pytest.approx(-20.0)

    exit_evt = by_key[f"macro:BTC/USDT:1d:{exit_ts}:EUPHORIA_TOP_V16"]
    assert exit_evt["is_exit_event"] is True
    assert exit_evt["status"] == "exit_event"
    assert exit_evt["realized_pnl_pct"] == pytest.approx(95.5)
    assert exit_evt["mfe_pct"] is None
    assert exit_evt["mae_pct"] is None
    # Price moved from 200 -> 115 (-42.5% raw)
    assert exit_evt["mark_to_market_pct"] == pytest.approx(-42.5)

    # Summary aggregates only directional entry signals (excludes macro exit event)
    summary = res["summary"]
    assert summary["total_signals"] == 3
    assert summary["entry_signals"] == 2
    assert summary["exit_events"] == 1
    assert summary["count_24h"] == 2
    assert summary["win_rate_24h_pct"] == pytest.approx(50.0)
    assert summary["avg_return_24h_pct"] == pytest.approx(0.0)


def test_notifications_ledger_and_config_api_contract(monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import api.main as api_main

    factory = _make_sqlite_factory()
    monkeypatch.setattr(api_main, "SessionLocal", factory)
    monkeypatch.setattr(signal_scanner, "SessionLocal", factory)

    signal_scanner.init_scanner_state_from_db(session_factory=factory)
    client = TestClient(api_main.app)

    # 1. Update & retrieve persisted config
    post_resp = client.post(
        "/notifications/config",
        json={
            "enabled": False,
            "monitored_symbols": ["BTC/USDT", "ETH/USDT"],
            "enable_mtf_filter": True,
            "enable_protection": False,
            "allow_intraday_prealert": True,
            "enable_v8_alerts": False,
            "enable_macro_cycle_alerts": False,
        },
    )
    assert post_resp.status_code == 200
    cfg_body = post_resp.json()
    assert cfg_body["persisted"] is True
    assert cfg_body["enabled"] is False
    assert cfg_body["enable_v8_alerts"] is False
    assert cfg_body["monitored_symbols"] == ["BTC/USDT", "ETH/USDT"]
    assert cfg_body["enable_protection"] is False

    get_resp = client.get("/notifications/config")
    assert get_resp.status_code == 200
    assert get_resp.json()["allow_intraday_prealert"] is True
    assert get_resp.json()["enable_v8_alerts"] is False

    # Verify DB row directly
    with factory() as db:
        row = db.query(NotificationSetting).filter(NotificationSetting.id == 1).first()
        assert row is not None
        assert row.enabled is False
        assert row.enable_v8_alerts is False
        assert row.monitored_symbols == ["BTC/USDT", "ETH/USDT"]

        crud.record_notified_signal(
            db,
            dedup_key="v8:BTC/USDT:4h:1760000000:structure",
            strategy_mode="legacy_v8",
            symbol="BTC/USDT",
            timeframe="4h",
            signal_time=datetime.fromtimestamp(1_760_000_000, tz=timezone.utc),
            sent_at=datetime.fromtimestamp(1_760_014_425, tz=timezone.utc),
            direction="bullish",
            signal_type="structure",
            entry_price=95000.0,
        )

    # 2. Valid ledger query with dash-normalized symbol
    ledger_resp = client.get("/notifications/ledger?strategy_mode=legacy_v8&symbol=BTC-USDT")
    assert ledger_resp.status_code == 200
    ledger_data = ledger_resp.json()
    assert ledger_data["summary"]["total_signals"] == 1
    assert ledger_data["items"][0]["symbol"] == "BTC/USDT"
    assert ledger_data["items"][0]["timeframe"] == "4h"

    # 3. Invalid strategy_mode returns 400
    bad_resp = client.get("/notifications/ledger?strategy_mode=bogus")
    assert bad_resp.status_code == 400


def test_v8_toggle_disables_v8_scan_without_blocking_macro_cycle_scan():
    """
    When enable_v8_alerts=False and enable_macro_cycle_alerts=True (quiet macro-only mode),
    scan_and_notify() must skip dispatching any 1h/4h v8 alerts while scan_macro_cycle_and_notify()
    continues sending 1D Macro Cycle / Spot Overheat alerts normally.
    """
    closed_bar_1h = 1_790_000_000 - 3600
    unclosed_bar_1h = 1_790_000_000
    now_1h = unclosed_bar_1h + 25

    def fake_v8_data(symbol, timeframe="1h", **kwargs):
        return {
            "data": {
                "price": [
                    {"time": closed_bar_1h, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5},
                    {"time": unclosed_bar_1h, "open": 100.5, "high": 101.5, "low": 100.0, "close": 101.0},
                ]
            },
            "indicators": {
                "lsur_markers": [
                    {
                        "time": closed_bar_1h,
                        "direction": "bearish",
                        "score": 5.0,
                        "strategy_type": "reversion",
                        "text": "⚡ 5/10 [R]",
                    }
                ]
            },
        }

    closed_bar_1d = 1_789_900_800
    unclosed_bar_1d = closed_bar_1d + 86400
    now_1d = unclosed_bar_1d + 300

    def fake_macro_data(symbol, timeframe="1d", **kwargs):
        return {
            "data": {
                "price": [
                    {"time": closed_bar_1d, "open": 100.0, "high": 115.0, "low": 99.0, "close": 112.0},
                    {"time": unclosed_bar_1d, "open": 112.0, "high": 114.0, "low": 110.0, "close": 113.0},
                ]
            },
            "indicators": {
                "lsur_markers": [
                    {
                        "time": closed_bar_1d,
                        "direction": "bullish",
                        "cycle_event": "BEAR_BOTTOM_V16",
                        "price": 112.0,
                        "base_stop": 95.0,
                        "mayer": 0.92,
                    }
                ],
                "macro_cycle_state": {"mayer_multiple": 0.92, "dd_180_pct": 38.0},
            },
        }

    sent_payloads = []

    async def fake_send_chart(text, **kwargs):
        sent_payloads.append((kwargs.get("timeframe"), text))
        return True

    signal_scanner._notifications_enabled = True
    signal_scanner._enable_v8_alerts = False
    signal_scanner._enable_macro_cycle_alerts = True
    signal_scanner._monitored_symbols = ["BTC/USDT"]
    signal_scanner._notified_signal_keys.clear()
    signal_scanner._notified_macro_cycle_keys.clear()

    with patch("api.core.signal_scanner.send_signal_with_chart", side_effect=fake_send_chart), \
         patch("api.core.signal_scanner.asyncio.sleep", return_value=None):
        with patch("api.core.signal_scanner.time.time", return_value=float(now_1h)):
            asyncio.run(signal_scanner.scan_and_notify(timeframes=["1h", "4h"], market_data_fn=fake_v8_data))
        assert sent_payloads == []

        with patch("api.core.signal_scanner.time.time", return_value=float(now_1d)):
            asyncio.run(signal_scanner.scan_macro_cycle_and_notify(market_data_fn=fake_macro_data))

    assert len(sent_payloads) == 1
    assert sent_payloads[0][0] == "1d"
    assert "BEAR_BOTTOM_V16" in sent_payloads[0][1]
