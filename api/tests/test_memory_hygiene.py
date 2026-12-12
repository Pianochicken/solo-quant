import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

# Ensure project root is importable when invoked standalone
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from api.core.fetcher import DataFetcher, _wrap_load_markets_threadsafe  # noqa: E402


def test_fetcher_narrows_ccxt_markets_and_normalizes_orderbook_symbol():
    fetcher = DataFetcher()
    assert (fetcher.okx.options.get("fetchMarkets") or {}).get("types") == ["swap"]
    assert (fetcher.binance.options.get("fetchMarkets") or {}).get("types") == ["linear"]

    mock_exchange = MagicMock()
    mock_exchange.fetch_order_book.return_value = {"bids": [[100, 1]], "asks": [[101, 1]], "timestamp": 12345}
    fetcher.exchange = mock_exchange

    res_spot = fetcher.fetch_order_book_depth("BTC/USDT", limit=20)
    assert res_spot["bids"] == [[100, 1]]
    mock_exchange.fetch_order_book.assert_called_with("BTC/USDT:USDT", limit=20)

    fetcher.fetch_order_book_depth("ETH-USDT-SWAP", limit=15)
    mock_exchange.fetch_order_book.assert_called_with("ETH-USDT-SWAP", limit=15)

    fetcher.fetch_order_book_depth("SOL/USDT:USDT", limit=10)
    mock_exchange.fetch_order_book.assert_called_with("SOL/USDT:USDT", limit=10)


def test_load_markets_threadsafe_singleflight():
    mock_ex = MagicMock()
    mock_ex.markets = None
    call_count = 0

    def _orig_load(reload=False, params=None):
        nonlocal call_count
        time.sleep(0.03)
        call_count += 1
        mock_ex.markets = {"BTC/USDT:USDT": {"id": "BTC-USDT-SWAP"}}
        return mock_ex.markets

    mock_ex.load_markets = _orig_load
    lock = threading.Lock()
    _wrap_load_markets_threadsafe(mock_ex, lock)

    barrier = threading.Barrier(4)

    def _worker():
        barrier.wait(timeout=5)
        return mock_ex.load_markets()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _worker(), range(4)))

    assert call_count == 1
    assert all("BTC/USDT:USDT" in r for r in results)


def test_generate_candlestick_chart_closes_figures_on_success_and_error(tmp_path):
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.figure import Figure
    from api.core.utils.chart import generate_candlestick_chart

    plt.close("all")
    base_ts = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
    df = pd.DataFrame([
        {
            "Date": pd.to_datetime(base_ts + i * 3600, unit="s"),
            "Open": 50000.0 + i,
            "High": 50050.0 + i,
            "Low": 49950.0 + i,
            "Close": 50020.0 + i,
        }
        for i in range(60)
    ])
    signals = [{"time": df["Date"].iloc[20], "direction": "buy", "color": "#22c55e"}]
    out_file = tmp_path / "chart_ok.png"

    saved_path = generate_candlestick_chart("BTC/USDT", df, signals, str(out_file), timeframe="1h")
    assert Path(saved_path).exists()
    assert plt.get_fignums() == []

    # Exception during savefig must still close the figure cleanly
    with patch.object(Figure, "savefig", side_effect=RuntimeError("disk full")):
        with pytest.raises(RuntimeError, match="disk full"):
            generate_candlestick_chart("BTC/USDT", df, signals, str(tmp_path / "chart_err.png"), timeframe="1h")
    assert plt.get_fignums() == []


def test_reclaim_memory_safe_noop_or_trim():
    pytest.importorskip("fastapi")
    import api.main as api_main

    api_main._reclaim_memory()
