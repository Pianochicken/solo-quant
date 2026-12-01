"""
Unit and regression tests for Layer 1 performance optimizations:
1. 1D market data derivative fetch deduplication + unused orderbook skip
2. Explicit include_orderbook opt-in behavior
3. Derivative sync TTL caching, limit widening bypass, and history exhaustion guards
4. Causal BTC macro history cache for live altcoins + backtest isolation + /clear-cache reset
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.db.database import Base
from api.db.models import MarketDataPoint
from api.core.fetcher import DataFetcher
import api.main as api_main


def _build_synthetic_bars(count: int = 300, step_sec: int = 14400, start_ts: int = 1_700_000_000):
    candles = []
    oi = []
    lsur = []
    top_ls = []
    taker = []
    for i in range(count):
        t = start_ts + i * step_sec
        base = 50000.0 + (i % 20) * 50.0
        candles.append({
            "time": t,
            "open": base,
            "high": base + 80.0,
            "low": base - 80.0,
            "close": base + 20.0,
            "volume": 1000.0 + i,
        })
        oi.append({"time": t, "value": 1e9 + i * 1e5})
        lsur.append({"time": t, "value": 1.3 + (i % 5) * 0.05})
        top_ls.append({"time": t, "value": 1.7 + (i % 4) * 0.04})
        taker.append({"time": t, "buy_vol": 600.0 + i, "sell_vol": 500.0 + i})
    return candles, oi, lsur, top_ls, taker


def _make_mock_fetcher(step_sec: int = 86400, count: int = 300):
    candles, oi, lsur, top_ls, taker = _build_synthetic_bars(count=count, step_sec=step_sec)
    mock_fetcher = MagicMock()
    mock_fetcher.fetch_market_data.return_value = {
        "price": candles,
        "funding": [{"time": c["time"], "value": 0.01} for c in candles],
        "funding_settlements": [{"time": c["time"], "funding_rate": 0.0001} for c in candles[::3]],
    }
    mock_fetcher.fetch_open_interest.return_value = oi
    mock_fetcher.fetch_long_short_ratio.return_value = lsur
    mock_fetcher.fetch_top_trader_position_ratio.return_value = top_ls
    mock_fetcher.fetch_taker_volume.return_value = taker
    mock_fetcher.fetch_order_book_depth.return_value = {"bids": [], "asks": [], "timestamp": 0}
    mock_fetcher.get_exchange_breakdown.return_value = {"binance": 5e9, "okx": 3e9, "total": 8e9}
    return mock_fetcher


def test_1d_market_data_deduplicates_derivative_fetches():
    mock_fetcher = _make_mock_fetcher(step_sec=86400, count=300)

    with patch("api.main.get_fetcher", return_value=mock_fetcher):
        res = api_main._get_market_data_impl(
            "BTC-USDT",
            timeframe="1d",
            limit=1800,
            strategy_mode="macro_cycle",
        )

    assert res["symbol"] == "BTC/USDT"
    assert res["indicators"]["strategy_mode"] == "macro_cycle"
    assert mock_fetcher.fetch_order_book_depth.call_count == 0
    assert mock_fetcher.fetch_long_short_ratio.call_count == 1
    assert mock_fetcher.fetch_top_trader_position_ratio.call_count == 1
    assert mock_fetcher.fetch_taker_volume.call_count == 1
    assert mock_fetcher.fetch_open_interest.call_count == 1


def test_orderbook_only_fetched_when_explicitly_requested():
    mock_fetcher = _make_mock_fetcher(step_sec=14400, count=300)

    with patch("api.main.get_fetcher", return_value=mock_fetcher):
        api_main._get_market_data_impl(
            "BTC-USDT",
            timeframe="4h",
            limit=300,
            strategy_mode="macro_cycle",
        )
        assert mock_fetcher.fetch_order_book_depth.call_count == 0

        api_main._get_market_data_impl(
            "BTC-USDT",
            timeframe="4h",
            limit=300,
            strategy_mode="macro_cycle",
            include_orderbook=True,
        )
        assert mock_fetcher.fetch_order_book_depth.call_count == 1


def test_derivative_sync_ttl_and_exhaustion_guards():
    engine = create_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(bind=engine)
        TestSession = sessionmaker(bind=engine)

        @contextmanager
        def fake_session():
            s = TestSession()
            try:
                yield s
            finally:
                s.close()

        # Seed 10 rows (< requested limit=100) for each derivative endpoint so is_full_fetch triggers first time
        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        base_ms = int(now_utc.timestamp() * 1000) - 12 * 3600 * 1000
        with TestSession() as db:
            for i in range(10):
                ts_dt = datetime.fromtimestamp((base_ms + i * 3600 * 1000) / 1000.0, tz=timezone.utc)
                db.add(MarketDataPoint(
                    exchange="okx",
                    symbol="BTC/USDT",
                    timeframe="1h",
                    timestamp=ts_dt,
                    open_interest=5e9 + i * 1e6,
                    long_short_ratio=1.5 + i * 0.01,
                ))
                db.add(MarketDataPoint(
                    exchange="binance",
                    symbol="BTC/USDT",
                    timeframe="1h",
                    timestamp=ts_dt,
                    open_interest=6e9 + i * 1e6,
                    long_short_ratio=1.6 + i * 0.01,
                    taker_buy_vol=1000.0 + i,
                    taker_sell_vol=900.0 + i,
                    top_ls_position_ratio=1.8 + i * 0.01,
                ))
            db.commit()

        sample_ts_ms = base_ms + 10 * 3600 * 1000
        oi_calls = []
        ls_okx_calls = []
        taker_calls = []
        top_ls_calls = []

        def fake_okx_oi(sym, tf, limit=100, params=None):
            oi_calls.append(limit)
            return [{"timestamp": sample_ts_ms, "openInterestValue": 5.1e9}]

        def fake_bin_oi(sym, tf, limit=500, params=None):
            return [{"timestamp": sample_ts_ms, "openInterestValue": 6.1e9}]

        def fake_okx_ls(params):
            ls_okx_calls.append(params["limit"])
            return {"code": "0", "data": [[str(sample_ts_ms), "1.55"]]}

        def fake_bin_ls(params):
            return [{"timestamp": sample_ts_ms, "longShortRatio": "1.65"}]

        def fake_bin_taker(params):
            taker_calls.append(params["limit"])
            return [{"timestamp": sample_ts_ms, "buyVol": "1100", "sellVol": "950"}]

        def fake_bin_top_ls(params):
            top_ls_calls.append(params["limit"])
            return [{"timestamp": sample_ts_ms, "longShortRatio": "1.88"}]

        with patch("api.core.fetcher.SessionLocal", fake_session):
            fetcher = DataFetcher()
            fetcher.okx.fetch_open_interest_history = fake_okx_oi
            fetcher.binance.fetch_open_interest_history = fake_bin_oi
            fetcher.okx.publicGetRubikStatContractsLongShortAccountRatio = fake_okx_ls
            fetcher.binance.fapidataGetGloballongshortaccountratio = fake_bin_ls
            fetcher.binance.fapidataGetTakerlongshortratio = fake_bin_taker
            fetcher.binance.fapidataGetToplongshortpositionratio = fake_bin_top_ls

            # 1st call: hits exchange with full backfill limit
            oi_1 = fetcher.fetch_open_interest("BTC/USDT", limit=100, timeframe="1h")
            ls_1 = fetcher.fetch_long_short_ratio("BTC/USDT", period="1h", limit=100)
            tk_1 = fetcher.fetch_taker_volume("BTC/USDT", period="1h", limit=100)
            tl_1 = fetcher.fetch_top_trader_position_ratio("BTC/USDT", period="1h", limit=100)

            assert len(oi_calls) == 1 and oi_calls[0] == 100
            assert len(ls_okx_calls) == 1 and ls_okx_calls[0] == 100
            assert len(taker_calls) == 1 and taker_calls[0] == 100
            assert len(top_ls_calls) == 1 and top_ls_calls[0] == 500

            # 2nd immediate call within TTL: skips exchange completely & returns identical data
            oi_2 = fetcher.fetch_open_interest("BTC/USDT", limit=100, timeframe="1h")
            ls_2 = fetcher.fetch_long_short_ratio("BTC/USDT", period="1h", limit=100)
            tk_2 = fetcher.fetch_taker_volume("BTC/USDT", period="1h", limit=100)
            tl_2 = fetcher.fetch_top_trader_position_ratio("BTC/USDT", period="1h", limit=100)

            assert len(oi_calls) == 1
            assert len(ls_okx_calls) == 1
            assert len(taker_calls) == 1
            assert len(top_ls_calls) == 1
            assert oi_2 == oi_1
            assert ls_2 == ls_1
            assert tk_2 == tk_1
            assert tl_2 == tl_1

            # Requesting a strictly larger limit bypasses TTL skip
            fetcher.fetch_taker_volume("BTC/USDT", period="1h", limit=150)
            assert len(taker_calls) == 2

            # Expire _last_sync (keeping _history_exhausted) -> falls back to incremental limit=20
            fetcher._last_sync.clear()
            fetcher.fetch_open_interest("BTC/USDT", limit=100, timeframe="1h")
            fetcher.fetch_long_short_ratio("BTC/USDT", period="1h", limit=100)
            fetcher.fetch_taker_volume("BTC/USDT", period="1h", limit=100)
            fetcher.fetch_top_trader_position_ratio("BTC/USDT", period="1h", limit=100)

            assert oi_calls[-1] == 20
            assert ls_okx_calls[-1] == 20
            assert taker_calls[-1] == 20
            assert top_ls_calls[-1] == 20
    finally:
        engine.dispose()


def test_altcoin_btc_macro_history_cache_and_isolation():
    api_main.clear_cache()
    mock_fetcher = _make_mock_fetcher(step_sec=14400, count=300)

    def _btc_fetch_count():
        return sum(1 for c in mock_fetcher.fetch_market_data.call_args_list if c.args and "BTC" in str(c.args[0]))

    with patch("api.main.get_fetcher", return_value=mock_fetcher):
        # 1st live ETH call populates _btc_history_cache for this fetcher/tf/limit
        res1 = api_main._get_market_data_impl(
            "ETH-USDT",
            timeframe="4h",
            limit=300,
            allow_live_btc_cache=True,
            strategy_mode="legacy_v8",
        )
        assert _btc_fetch_count() == 1

        # 2nd live ETH call hits _btc_history_cache -> BTC fetch count remains 1 & output matches
        res2 = api_main._get_market_data_impl(
            "ETH-USDT",
            timeframe="4h",
            limit=300,
            allow_live_btc_cache=True,
            strategy_mode="legacy_v8",
        )
        assert _btc_fetch_count() == 1
        assert res2["indicators"]["lsur_markers"] == res1["indicators"]["lsur_markers"]

        # Backtest/scanner path with allow_live_btc_cache=False bypasses cache & stays isolated
        api_main._get_market_data_impl(
            "ETH-USDT",
            timeframe="4h",
            limit=300,
            allow_live_btc_cache=False,
            strategy_mode="legacy_v8",
        )
        assert _btc_fetch_count() == 2

        # clear_cache() clears _btc_history_cache
        assert len(api_main._btc_history_cache) >= 1
        api_main.clear_cache()
        assert api_main._btc_history_cache == {}
