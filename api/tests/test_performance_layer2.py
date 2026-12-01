"""
Unit and integration tests for Layer 2 performance optimizations:
1. crud.get_market_data_stats() matches latest-N window & filters cleanly (and empty returns (0, None, None))
2. crud.get_market_data_columns() & get_funding_rate_columns() match full ORM query values & ordering
3. DataFetcher Layer 2 parity on SQLite across all 5 fetch methods + intra-window gap detection
4. FastAPI GZipMiddleware transparently compresses /market/{symbol} JSON responses with identical payload
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, desc
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.db.database import Base
from api.db.models import MarketDataPoint, FundingRate
from api.db import crud
from api.core.fetcher import DataFetcher
import api.main as api_main


def _make_sqlite_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine)


def test_crud_get_market_data_stats_matches_latest_limit_window():
    engine, TestSession = _make_sqlite_session()
    try:
        base_ts = 1_760_000_000
        with TestSession() as db:
            # Older gap rows (indices 0..14 with a 5-hour jump before the latest 10)
            for i in range(15):
                t = datetime.fromtimestamp(base_ts + i * 3600, tz=timezone.utc)
                db.add(MarketDataPoint(
                    exchange="okx",
                    symbol="BTC/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open=100.0 + i, high=101.0 + i, low=99.0 + i, close=100.5 + i, volume=10.0,
                    open_interest=5e9 + i * 1e6,
                    long_short_ratio=1.2 + i * 0.01,
                ))
            # Latest 10 contiguous rows starting after an older gap
            latest_start = base_ts + 25 * 3600
            for j in range(10):
                t = datetime.fromtimestamp(latest_start + j * 3600, tz=timezone.utc)
                db.add(MarketDataPoint(
                    exchange="okx",
                    symbol="BTC/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open=200.0 + j, high=202.0 + j, low=199.0 + j, close=201.0 + j, volume=20.0,
                    open_interest=(6e9 + j * 1e6) if j < 8 else None,  # last 2 null OI
                    long_short_ratio=1.5 + j * 0.02,
                ))
            db.commit()

            # Latest 10 OHLCV rows via uppercase timeframe normalization ("1H" -> "1h")
            orm_10 = crud.get_market_data(db, symbol="BTC/USDT", timeframe="1H", exchange="okx", limit=10, require_ohlcv=True)
            cnt, min_dt, max_dt = crud.get_market_data_stats(
                db, symbol="BTC/USDT", timeframe="1H", exchange="okx", limit=10, require_ohlcv=True
            )
            assert cnt == len(orm_10) == 10
            assert min_dt.replace(tzinfo=None) == orm_10[0].timestamp.replace(tzinfo=None)
            assert max_dt.replace(tzinfo=None) == orm_10[-1].timestamp.replace(tzinfo=None)

            # require_column="open_interest" skips the 2 null rows and stays inside latest 10 non-null
            orm_oi = crud.get_market_data(
                db, symbol="BTC/USDT", timeframe="1h", exchange="okx", limit=10, require_column="open_interest"
            )
            cnt_oi, min_oi, max_oi = crud.get_market_data_stats(
                db, symbol="BTC/USDT", timeframe="1h", exchange="okx", limit=10, require_column="open_interest"
            )
            assert cnt_oi == len(orm_oi) == 10
            assert min_oi.replace(tzinfo=None) == orm_oi[0].timestamp.replace(tzinfo=None)
            assert max_oi.replace(tzinfo=None) == orm_oi[-1].timestamp.replace(tzinfo=None)

            # Missing symbol returns (0, None, None)
            empty_stats = crud.get_market_data_stats(
                db, symbol="NONEXISTENT/USDT", timeframe="1h", exchange="okx", limit=10, require_ohlcv=True
            )
            assert empty_stats == (0, None, None)
    finally:
        engine.dispose()


def test_crud_column_projections_match_full_orm_queries():
    engine, TestSession = _make_sqlite_session()
    try:
        base_ts = 1_760_100_000
        with TestSession() as db:
            for i in range(15):
                t = datetime.fromtimestamp(base_ts + i * 3600, tz=timezone.utc)
                db.add(MarketDataPoint(
                    exchange="okx",
                    symbol="ETH/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open=3000.0 + i, high=3010.0 + i, low=2990.0 + i, close=3005.0 + i, volume=500.0 + i,
                    open_interest=2e9 + i * 1e5,
                    long_short_ratio=1.35 + i * 0.01,
                ))
                db.add(MarketDataPoint(
                    exchange="binance",
                    symbol="ETH/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open_interest=2.5e9 + i * 1e5,
                    long_short_ratio=1.40 + i * 0.01,
                    taker_buy_vol=1200.0 + i,
                    taker_sell_vol=1100.0 + i,
                    top_ls_position_ratio=1.75 + i * 0.01,
                ))
                if i % 3 == 0:
                    db.add(FundingRate(
                        exchange="okx",
                        symbol="ETH-USDT-SWAP",
                        timestamp=t,
                        funding_rate=0.0001 * (i + 1),
                    ))
            db.commit()

            orm_ohlcv = crud.get_market_data(db, symbol="ETH/USDT", timeframe="1H", exchange="okx", limit=10, require_ohlcv=True)
            col_ohlcv = crud.get_market_data_columns(
                db,
                symbol="ETH/USDT",
                timeframe="1H",
                columns=("timestamp", "open", "high", "low", "close", "volume"),
                exchange="okx",
                limit=10,
                require_ohlcv=True,
            )
            assert [(r.timestamp, r.open, r.high, r.low, r.close, r.volume) for r in orm_ohlcv] == col_ohlcv

            orm_taker = crud.get_market_data(
                db, symbol="ETH/USDT", timeframe="1h", exchange="binance", limit=10, require_column="taker_buy_vol"
            )
            col_taker = crud.get_market_data_columns(
                db,
                symbol="ETH/USDT",
                timeframe="1h",
                columns=("timestamp", "taker_sell_vol", "taker_buy_vol"),
                exchange="binance",
                limit=10,
                require_column="taker_buy_vol",
            )
            assert [(r.timestamp, r.taker_sell_vol, r.taker_buy_vol) for r in orm_taker] == col_taker

            orm_top = crud.get_market_data(
                db, symbol="ETH/USDT", timeframe="1h", exchange="binance", limit=10, require_column="top_ls_position_ratio"
            )
            col_top = crud.get_market_data_columns(
                db,
                symbol="ETH/USDT",
                timeframe="1h",
                columns=("timestamp", "top_ls_position_ratio"),
                exchange="binance",
                limit=10,
                require_column="top_ls_position_ratio",
            )
            assert [(r.timestamp, r.top_ls_position_ratio) for r in orm_top] == col_top

            orm_fr = db.query(FundingRate).filter(
                FundingRate.symbol == "ETH-USDT-SWAP",
                FundingRate.exchange == "okx",
            ).order_by(desc(FundingRate.timestamp)).limit(3).all()
            col_fr = crud.get_funding_rate_columns(db, symbol="ETH-USDT-SWAP", exchange="okx", limit=3)
            assert [(r.timestamp, r.funding_rate) for r in orm_fr] == col_fr
    finally:
        engine.dispose()


def test_fetcher_layer2_parity_on_sqlite():
    engine, TestSession = _make_sqlite_session()
    try:
        @contextmanager
        def fake_session():
            s = TestSession()
            try:
                yield s
            finally:
                s.close()

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        base_ts = int(now_utc.timestamp()) - 15 * 3600
        with TestSession() as db:
            for i in range(12):
                t = datetime.fromtimestamp(base_ts + i * 3600, tz=timezone.utc)
                db.add(MarketDataPoint(
                    exchange="okx",
                    symbol="SOL/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open=150.0 + i, high=152.0 + i, low=149.0 + i, close=151.0 + i, volume=800.0 + i,
                    open_interest=1e9 + i * 1e6,
                    long_short_ratio=1.25 + i * 0.01,
                ))
                db.add(MarketDataPoint(
                    exchange="binance",
                    symbol="SOL/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open_interest=1.5e9 + i * 1e6,
                    long_short_ratio=1.35 + i * 0.01,
                    taker_buy_vol=500.0 + i * 10,
                    taker_sell_vol=450.0 + i * 5,
                    top_ls_position_ratio=1.80 + i * 0.01,
                ))
                if i % 4 == 0:
                    db.add(FundingRate(
                        exchange="okx",
                        symbol="SOL-USDT-SWAP",
                        timestamp=t,
                        funding_rate=0.00015,
                    ))
            # Introduce a 2-hour gap ([0, 1, 2, 5]) so span (5h) > expected_span (3h) + tf_sec (1h)
            for idx in [0, 1, 2, 5]:
                db.add(MarketDataPoint(
                    exchange="okx",
                    symbol="LINK/USDT",
                    timeframe="1h",
                    timestamp=datetime.fromtimestamp(base_ts + idx * 3600, tz=timezone.utc),
                    open=15.0 + idx, high=16.0, low=14.0, close=15.5, volume=100.0,
                ))
            db.commit()

        with patch("api.core.fetcher.SessionLocal", fake_session):
            fetcher = DataFetcher()
            fetcher.exchange.markets = {"SOL/USDT:USDT": {}, "LINK/USDT:USDT": {}}
            ohlcv_limits = []

            def fake_ohlcv(sym, timeframe="1h", limit=100, params=None):
                ohlcv_limits.append((sym, limit))
                return []

            fetcher.exchange.fetch_ohlcv = fake_ohlcv
            fetcher.exchange.fetch_funding_rate_history = MagicMock(return_value=[])
            fetcher.okx.fetch_open_interest_history = MagicMock(return_value=[])
            fetcher.binance.fetch_open_interest_history = MagicMock(return_value=[])
            fetcher.okx.publicGetRubikStatContractsLongShortAccountRatio = MagicMock(return_value={"code": "0", "data": []})
            fetcher.binance.fapidataGetGloballongshortaccountratio = MagicMock(return_value=[])
            fetcher.binance.fapidataGetTakerlongshortratio = MagicMock(return_value=[])
            fetcher.binance.fapidataGetToplongshortpositionratio = MagicMock(return_value=[])

            mkt = fetcher.fetch_market_data("SOL/USDT", timeframe="1h", limit=12)
            assert len(mkt["price"]) == 12
            assert mkt["price"][0]["open"] == 150.0
            assert mkt["price"][-1]["close"] == 162.0
            assert len(mkt["funding_settlements"]) == 3
            assert len(mkt["funding"]) == 12
            assert abs(mkt["funding"][0]["value"] - 0.015) < 1e-9

            oi = fetcher.fetch_open_interest("SOL/USDT", timeframe="1h", limit=12)
            assert len(oi) == 12
            assert abs(oi[0]["value"] - (1e9 + 1.5e9)) < 1.0

            lsur = fetcher.fetch_long_short_ratio("SOL/USDT", period="1h", limit=12)
            assert len(lsur) == 12
            assert abs(lsur[0]["value"] - 1.30) < 1e-6

            taker = fetcher.fetch_taker_volume("SOL/USDT", period="1h", limit=12)
            assert len(taker) == 12
            assert taker[0]["buy_vol"] == 500.0
            assert taker[0]["sell_vol"] == 450.0

            top_ls = fetcher.fetch_top_trader_position_ratio("SOL/USDT", period="1h", limit=12)
            assert len(top_ls) == 12
            assert abs(top_ls[0]["value"] - 1.80) < 1e-6

            # Timeline gap in LINK/USDT (count=4 across 5h span > expected 3h + 1h) triggers full fetch (limit=300)
            fetcher.fetch_market_data("LINK/USDT", timeframe="1h", limit=4)
            assert ohlcv_limits[-1] == ("LINK/USDT:USDT", 300)
    finally:
        engine.dispose()


def test_fastapi_gzip_middleware_compresses_market_response():
    candles = []
    start_ts = 1_700_000_000
    for i in range(300):
        t = start_ts + i * 86400
        base = 50000.0 + (i % 25) * 100.0
        candles.append({
            "time": t, "open": base, "high": base + 120.0, "low": base - 120.0, "close": base + 40.0, "volume": 1000.0 + i
        })

    mock_fetcher = MagicMock()
    mock_fetcher.fetch_market_data.return_value = {
        "price": candles,
        "funding": [{"time": c["time"], "value": 0.01} for c in candles],
        "funding_settlements": [{"time": c["time"], "funding_rate": 0.0001} for c in candles[::3]],
    }
    mock_fetcher.fetch_open_interest.return_value = [{"time": c["time"], "value": 1e9 + i * 1e5} for i, c in enumerate(candles)]
    mock_fetcher.fetch_long_short_ratio.return_value = [{"time": c["time"], "value": 1.3} for c in candles]
    mock_fetcher.fetch_top_trader_position_ratio.return_value = [{"time": c["time"], "value": 1.8} for c in candles]
    mock_fetcher.fetch_taker_volume.return_value = [{"time": c["time"], "buy_vol": 600.0, "sell_vol": 500.0} for c in candles]
    mock_fetcher.get_exchange_breakdown.return_value = {"binance": 5e9, "okx": 3e9, "total": 8e9}

    client = TestClient(api_main.app)
    with patch("api.main.get_fetcher", return_value=mock_fetcher):
        resp_plain = client.get(
            "/market/BTC-USDT?timeframe=1d&limit=300&strategy_mode=macro_cycle",
            headers={"Accept-Encoding": "identity"},
        )
        resp_gzip = client.get(
            "/market/BTC-USDT?timeframe=1d&limit=300&strategy_mode=macro_cycle",
            headers={"Accept-Encoding": "gzip"},
        )

    assert resp_plain.status_code == 200
    assert resp_gzip.status_code == 200
    assert resp_gzip.headers.get("content-encoding") == "gzip"
    assert resp_plain.json() == resp_gzip.json()

    plain_len = len(resp_plain.content)
    gzip_wire_len = int(resp_gzip.headers["content-length"])
    assert plain_len > 10000
    assert gzip_wire_len < plain_len * 0.35
