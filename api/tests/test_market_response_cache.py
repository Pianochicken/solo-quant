import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root is importable when invoked standalone
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
import api.main as api_main  # noqa: E402


def _make_mock_fetcher(step_sec: int = 14400, count: int = 300, base_price: float = 50000.0) -> MagicMock:
    base_ts = 1_700_000_000
    candles = []
    for i in range(count):
        c = base_price + i * 10.0 + (20.0 if i % 5 == 0 else -5.0)
        candles.append({
            "time": base_ts + i * step_sec,
            "open": c - 8.0,
            "high": c + 25.0,
            "low": c - 25.0,
            "close": c,
            "volume": 1000.0 + i,
        })
    funding = [{"time": c["time"], "value": 0.01} for c in candles]
    settlements = [{"time": c["time"], "funding_rate": 0.0001} for c in candles[::2]]
    oi = [{"time": c["time"], "value": 1e9 + i * 1e5} for i, c in enumerate(candles)]
    lsur = [{"time": c["time"], "value": 1.3 + (i % 4) * 0.05} for i, c in enumerate(candles)]
    top_ls = [{"time": c["time"], "value": 1.8 + (i % 3) * 0.05} for i, c in enumerate(candles)]
    taker = [{"time": c["time"], "buy_vol": 600.0 + i, "sell_vol": 500.0 + i} for i, c in enumerate(candles)]

    mock_fetcher = MagicMock()
    mock_fetcher.fetch_market_data.return_value = {
        "price": candles,
        "funding": funding,
        "funding_settlements": settlements,
    }
    mock_fetcher.fetch_open_interest.return_value = oi
    mock_fetcher.fetch_long_short_ratio.return_value = lsur
    mock_fetcher.fetch_top_trader_position_ratio.return_value = top_ls
    mock_fetcher.fetch_taker_volume.return_value = taker
    mock_fetcher.fetch_order_book_depth.return_value = {"bids": [], "asks": [], "timestamp": 0}
    mock_fetcher.get_exchange_breakdown.return_value = {"binance": 5e9, "okx": 3e9, "total": 8e9}
    return mock_fetcher


def test_market_data_cache_hit_miss_ttl_and_clear_cache():
    api_main.clear_cache()
    mock_fetcher = _make_mock_fetcher(step_sec=14400, count=300)

    try:
        with patch("api.main.get_fetcher", return_value=mock_fetcher):
            res1 = api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="4h",
                limit=300,
                strategy_mode="legacy_v8",
            )
            assert mock_fetcher.fetch_market_data.call_count == 1
            assert len(api_main._market_data_cache) == 1

            # 2nd identical call hits _market_data_cache without calling fetcher again
            res2 = api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="4h",
                limit=300,
                strategy_mode="legacy_v8",
            )
            assert mock_fetcher.fetch_market_data.call_count == 1
            assert res2 == res1

            # Different parameter misses cache
            api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="4h",
                limit=300,
                min_score=4.0,
                strategy_mode="legacy_v8",
            )
            assert mock_fetcher.fetch_market_data.call_count == 2
            assert len(api_main._market_data_cache) == 2

            # Expire all cached entries -> recomputes cleanly
            with api_main._market_data_cache_guard:
                for entry in api_main._market_data_cache.values():
                    entry["ts"] = 0.0

            api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="4h",
                limit=300,
                strategy_mode="legacy_v8",
            )
            assert mock_fetcher.fetch_market_data.call_count == 3

        api_main.clear_cache()
        assert len(api_main._market_data_cache) == 0
        assert len(api_main._market_data_locks) == 0
    finally:
        api_main.clear_cache()


def test_market_data_cache_strict_isolation_bypasses():
    api_main.clear_cache()
    mock_fetcher = _make_mock_fetcher(step_sec=14400, count=300)

    try:
        with patch("api.main.get_fetcher", return_value=mock_fetcher):
            # Backtest/scanner path (allow_live_btc_cache=False) neither writes nor reads response cache
            api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="4h",
                limit=300,
                allow_live_btc_cache=False,
                strategy_mode="legacy_v8",
            )
            assert len(api_main._market_data_cache) == 0
            assert mock_fetcher.fetch_market_data.call_count == 1

            # Explicit orderbook request also bypasses response cache
            api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="4h",
                limit=300,
                include_orderbook=True,
                strategy_mode="legacy_v8",
            )
            assert len(api_main._market_data_cache) == 0
            assert mock_fetcher.fetch_market_data.call_count == 2
            assert mock_fetcher.fetch_order_book_depth.call_count == 1

            # Empty price history must never pollute response cache
            empty_fetcher = _make_mock_fetcher(step_sec=14400, count=0)
            empty_fetcher.fetch_market_data.return_value = {"price": [], "funding": [], "funding_settlements": []}
            with patch("api.main.get_fetcher", return_value=empty_fetcher):
                res_empty = api_main._get_market_data_impl(
                    "BTC-USDT",
                    timeframe="4h",
                    limit=300,
                    strategy_mode="legacy_v8",
                )
                assert res_empty["data"]["price"] == []
                assert len(api_main._market_data_cache) == 0
    finally:
        api_main.clear_cache()


def test_market_http_route_preserialized_cache_and_gzip():
    api_main.clear_cache()
    mock_fetcher = _make_mock_fetcher(step_sec=86400, count=300)
    client = TestClient(api_main.app)

    try:
        with patch("api.main.get_fetcher", return_value=mock_fetcher):
            resp1 = client.get(
                "/market/BTC-USDT?timeframe=1d&limit=300&strategy_mode=macro_cycle",
                headers={"Accept-Encoding": "identity"},
            )
            assert resp1.status_code == 200
            assert resp1.headers.get("x-cache") == "MISS"
            assert mock_fetcher.fetch_market_data.call_count == 1

            # Verify pre-serialized JSON bytes were stored alongside cache entry
            with api_main._market_data_cache_guard:
                assert len(api_main._market_data_cache) == 1
                cached_entry = next(iter(api_main._market_data_cache.values()))
                assert isinstance(cached_entry.get("json_bytes"), (bytes, bytearray))

            resp2 = client.get(
                "/market/BTC-USDT?timeframe=1d&limit=300&strategy_mode=macro_cycle",
                headers={"Accept-Encoding": "gzip"},
            )
            assert resp2.status_code == 200
            assert resp2.headers.get("x-cache") == "HIT"
            assert resp2.headers.get("content-encoding") == "gzip"
            assert resp2.json() == resp1.json()
            assert mock_fetcher.fetch_market_data.call_count == 1

            resp3 = client.get(
                "/market/BTC-USDT?timeframe=1d&limit=300&strategy_mode=macro_cycle&allow_live_btc_cache=false",
                headers={"Accept-Encoding": "identity"},
            )
            assert resp3.status_code == 200
            assert resp3.headers.get("x-cache") == "BYPASS"
            assert mock_fetcher.fetch_market_data.call_count == 2
    finally:
        api_main.clear_cache()


def test_market_data_cache_lru_eviction_and_singleflight(monkeypatch):
    api_main.clear_cache()
    monkeypatch.setattr(api_main, "MARKET_DATA_CACHE_MAX_ENTRIES", 2)
    mock_fetcher = _make_mock_fetcher(step_sec=86400, count=300)

    try:
        with patch("api.main.get_fetcher", return_value=mock_fetcher):
            api_main._get_market_data_impl("BTC-USDT", timeframe="1d", limit=300, strategy_mode="macro_cycle")
            api_main._get_market_data_impl("ETH-USDT", timeframe="1d", limit=300, strategy_mode="macro_cycle")
            # Touch BTC again so ETH becomes least-recently-used
            api_main._get_market_data_impl("BTC-USDT", timeframe="1d", limit=300, strategy_mode="macro_cycle")
            assert mock_fetcher.fetch_market_data.call_count == 2

            # Inserting SOL evicts ETH while retaining BTC & SOL
            api_main._get_market_data_impl("SOL-USDT", timeframe="1d", limit=300, strategy_mode="macro_cycle")
            assert len(api_main._market_data_cache) == 2
            cached_symbols = {k[1] for k in api_main._market_data_cache.keys()}
            assert cached_symbols == {"BTC/USDT", "SOL/USDT"}

        # Singleflight check: 4 concurrent misses on the same key only trigger 1 fetch
        api_main.clear_cache()
        slow_fetcher = _make_mock_fetcher(step_sec=86400, count=300)
        original_return = slow_fetcher.fetch_market_data.return_value
        barrier = threading.Barrier(4)

        def _slow_fetch(sym, tf, limit=100):
            time.sleep(0.05)
            return original_return

        slow_fetcher.fetch_market_data.side_effect = _slow_fetch

        def _worker():
            barrier.wait(timeout=5)
            return api_main._get_market_data_impl(
                "BTC-USDT",
                timeframe="1d",
                limit=300,
                strategy_mode="macro_cycle",
            )

        with patch("api.main.get_fetcher", return_value=slow_fetcher):
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: _worker(), range(4)))

        assert slow_fetcher.fetch_market_data.call_count == 1
        assert len(results) == 4
        assert all(r == results[0] for r in results)
    finally:
        api_main.clear_cache()
