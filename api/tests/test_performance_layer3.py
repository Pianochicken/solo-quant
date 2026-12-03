"""
Unit, AST guard, and numerical parity tests for Layer 3 performance optimizations:
1. Zero .iterrows() and zero inplace=True across production API modules
2. Exact numerical parity of vectorized IndicatorEngine & calculate_market_regime_history vs scalar reference + zero Pandas4Warning
3. precomputed_regime_history eliminates duplicate calculate_market_regime_history computation with identical output
4. _build_macro_cycle_zones matches row-by-row _classify_zone across all 5 zone priorities, NaNs, warmup, and start_idx
5. Vectorized DataFetcher OI and LSUR causal overlap scaling preserves exact math with zero Pandas4Warning
"""

import ast
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.db.database import Base
from api.db.models import MarketDataPoint
from api.core.fetcher import DataFetcher
from api.core.indicators import IndicatorEngine
from api.core.macro_cycle import _build_macro_cycle_zones, _classify_zone


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_no_iterrows_or_inplace_in_production_api():
    targets = [
        "api/core/fetcher.py",
        "api/core/indicators.py",
        "api/core/macro_cycle.py",
        "api/quant/macro_cycle_backtester.py",
        "api/core/utils/chart.py",
        "api/main.py",
    ]
    for rel in targets:
        src = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Attribute) and node.func.attr == "iterrows":
                    raise AssertionError(f"Forbidden .iterrows() in {rel}:{node.lineno}")
                for kw in node.keywords:
                    if kw.arg == "inplace" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        raise AssertionError(f"Forbidden inplace=True in {rel}:{node.lineno}")


def _build_multi_regime_data(n: int = 300, start_ts: int = 1_700_000_000):
    price_data = []
    cvd_aligned = []
    lsur_aligned = []
    rsi_base = 100.0
    cvd_cum = 0.0
    for i in range(n):
        t = start_ts + i * 3600
        if i < 100:
            # Uptrend leg
            close = rsi_base * (1.003 ** i)
            high = close * 1.008
            low = close * 0.995
            cvd_cum += 500.0 if (i % 7 != 0) else -100.0
        elif i < 200:
            # Ranging & tie candles
            close = 135.0 + ((i % 6) - 2.5) * 0.8
            high = close + 1.2
            low = close - 1.1
            cvd_cum += 0.0 if (i % 2 == 0) else 20.0
        else:
            # Downtrend leg
            close = 135.0 * (0.996 ** (i - 200))
            high = close * 1.005
            low = close * 0.991
            cvd_cum -= 450.0 if (i % 6 != 0) else -80.0
        open_p = close * 0.999 if i % 2 == 0 else close * 1.001
        price_data.append({
            "time": t,
            "open": round(open_p, 4),
            "high": round(high, 4),
            "low": round(low, 4),
            "close": round(close, 4),
            "volume": 1000.0 + (i % 20) * 50.0,
        })
        cvd_aligned.append({"time": t, "value": cvd_cum})
        lsur_aligned.append({"time": t, "value": 1.2 + ((i % 15) - 7) * 0.08})
    return price_data, cvd_aligned, lsur_aligned


def _scalar_regime_reference(price_data, cvd_aligned, adx_period=14, bb_period=20, cvd_lookback=10):
    df = pd.DataFrame(price_data)
    df["time"] = df["time"].astype(int)
    df = df.sort_values("time").reset_index(drop=True)
    high = df["high"].values
    low = df["low"].values
    close = df["close"].values

    tr = np.zeros(len(close))
    tr[0] = high[0] - low[0]
    for j in range(1, len(close)):
        tr[j] = max(high[j] - low[j], abs(high[j] - close[j - 1]), abs(low[j] - close[j - 1]))

    plus_dm = np.zeros(len(close))
    minus_dm = np.zeros(len(close))
    for j in range(1, len(close)):
        up_move = high[j] - high[j - 1]
        down_move = low[j - 1] - low[j]
        plus_dm[j] = up_move if (up_move > down_move and up_move > 0) else 0
        minus_dm[j] = down_move if (down_move > up_move and down_move > 0) else 0

    def wilder_sum(data, period):
        out = np.zeros(len(data))
        if len(data) < period + 1:
            return out
        out[period] = np.sum(data[1 : period + 1])
        for j in range(period + 1, len(data)):
            out[j] = out[j - 1] - (out[j - 1] / period) + data[j]
        return out

    atr = wilder_sum(tr, adx_period)
    plus_di_raw = wilder_sum(plus_dm, adx_period)
    minus_di_raw = wilder_sum(minus_dm, adx_period)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = np.where(atr > 0, 100 * plus_di_raw / atr, 0)
        minus_di = np.where(atr > 0, 100 * minus_di_raw / atr, 0)
    di_sum = plus_di + minus_di
    with np.errstate(divide="ignore", invalid="ignore"):
        dx = np.where(di_sum > 0, 100 * np.abs(plus_di - minus_di) / di_sum, 0)
    adx = np.zeros(len(dx))
    start_idx = adx_period * 2 - 1
    if len(dx) >= adx_period * 2:
        adx[start_idx] = np.mean(dx[adx_period : start_idx + 1])
        for j in range(start_idx + 1, len(dx)):
            adx[j] = (adx[j - 1] * (adx_period - 1) + dx[j]) / adx_period

    adx_trending = adx > 25
    adx_direction = np.where(plus_di > minus_di, "up", "down")

    sma = df["close"].rolling(window=bb_period).mean()
    std = df["close"].rolling(window=bb_period).std()
    bb_width = (2 * std / sma).fillna(0)
    avg_width = bb_width.rolling(window=20, min_periods=1).mean()
    avg_width_shifted = avg_width.shift(1).fillna(0)
    bb_trending = (bb_width > avg_width_shifted * 1.5).values

    cvd_trending = np.zeros(len(close), dtype=bool)
    cvd_slopes = np.zeros(len(close), dtype=float)
    cvd_consistencies = np.zeros(len(close), dtype=float)
    cvd_direction = np.full(len(close), "neutral", dtype=object)

    cvd_df = pd.DataFrame(cvd_aligned)
    cvd_df["timestamp"] = cvd_df["time"]
    merged_cvd = pd.merge_asof(df[["time"]], cvd_df[["timestamp", "value"]], left_on="time", right_on="timestamp", direction="backward")
    cvd_vals = merged_cvd["value"].fillna(0).values
    for i in range(cvd_lookback + 1, len(cvd_vals)):
        w = cvd_vals[i - cvd_lookback : i + 1]
        slope = w[-1] - w[0]
        pos = sum(1 for k in range(1, len(w)) if w[k] > w[k - 1])
        neg = len(w) - 1 - pos
        cons = max(pos, neg) / (len(w) - 1)
        cvd_slopes[i] = slope
        cvd_consistencies[i] = cons
        if cons >= 0.7:
            cvd_trending[i] = True
            cvd_direction[i] = "up" if slope > 0 else "down"

    ema50 = df["close"].ewm(span=50, adjust=False).mean().values
    ema200 = df["close"].ewm(span=200, adjust=False).mean().values
    ema_trending = np.zeros(len(close), dtype=bool)
    ema_direction = np.full(len(close), "neutral", dtype=object)
    for j in range(len(close)):
        if ema200[j] > 0:
            if close[j] > ema50[j] > ema200[j] and (ema50[j] - ema200[j]) / ema200[j] > 0.01:
                ema_trending[j] = True
                ema_direction[j] = "up"
            elif close[j] < ema50[j] < ema200[j] and (ema200[j] - ema50[j]) / ema200[j] > 0.01:
                ema_trending[j] = True
                ema_direction[j] = "down"

    out = []
    for i in range(len(close)):
        votes = sum([adx_trending[i], bb_trending[i], cvd_trending[i], ema_trending[i]])
        regime, direction, no_short, no_long = "ranging", "neutral", False, False
        if votes >= 2:
            regime = "trending"
            dir_votes = [
                d for d, t in [(adx_direction[i], adx_trending[i]), (cvd_direction[i], cvd_trending[i]), (ema_direction[i], ema_trending[i])]
                if t and d in ("up", "down")
            ]
            if dir_votes.count("up") > dir_votes.count("down"):
                direction = "up"
            elif dir_votes.count("down") > dir_votes.count("up"):
                direction = "down"
            else:
                direction = ema_direction[i] if ema_trending[i] else adx_direction[i]
            no_short = direction == "up"
            no_long = direction == "down"
        if ema_trending[i] and ema_direction[i] == "up":
            no_short = True
        elif ema_trending[i] and ema_direction[i] == "down":
            no_long = True
        out.append({
            "time": int(df["time"].iloc[i]),
            "regime": regime,
            "direction": direction,
            "adx": round(float(adx[i]), 1),
            "bb_width_ratio": round(float(bb_width.iloc[i] / avg_width_shifted.iloc[i]) if avg_width_shifted.iloc[i] > 0 else 0, 2),
            "cvd_slope": round(float(cvd_slopes[i]), 2),
            "cvd_consistency": round(float(cvd_consistencies[i]), 2),
            "no_short": no_short,
            "no_long": no_long,
        })
    return out


def test_vectorized_indicators_and_regime_exact_parity():
    price_data, cvd_aligned, lsur_aligned = _build_multi_regime_data(300)
    expected_regime = _scalar_regime_reference(price_data, cvd_aligned)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        actual_regime = IndicatorEngine.calculate_market_regime_history(price_data, cvd_aligned)
        ema_res = IndicatorEngine.calculate_ema_trend(price_data, symbol="BTC/USDT")
        rsi_res = IndicatorEngine.calculate_rsi(price_data)
        bb_res = IndicatorEngine.calculate_bollinger_bands(price_data)
        dc_res = IndicatorEngine.calculate_donchian_channel(price_data, period=20)
        macd_res = IndicatorEngine.calculate_macd(price_data)
        lsur_z_res = IndicatorEngine.calculate_lsur_z_score_history(lsur_aligned)

    pandas_warnings = [w for w in caught if "Pandas4Warning" in w.category.__name__ or "inplace" in str(w.message).lower()]
    assert pandas_warnings == [], f"Unexpected pandas warnings: {[str(w.message) for w in pandas_warnings]}"

    assert actual_regime == expected_regime
    assert len(ema_res["ema_fast"]) == 300 - 200 + 1
    assert len(rsi_res) == 300
    assert len(bb_res["bb_pctb"]) == 300 - 20 + 1
    assert len(dc_res) == 300
    assert len(macd_res) == 300
    assert len(lsur_z_res) > 250


def test_precomputed_regime_history_dedup_and_parity():
    price_data, cvd_aligned, lsur_aligned = _build_multi_regime_data(300)
    lsur_z = IndicatorEngine.calculate_lsur_z_score_history(lsur_aligned)
    ema_trend = IndicatorEngine.calculate_ema_trend(price_data, symbol="BTC/USDT")
    rsi = IndicatorEngine.calculate_rsi(price_data)
    bb = IndicatorEngine.calculate_bollinger_bands(price_data)["bb_pctb"]
    dc = IndicatorEngine.calculate_donchian_channel(price_data, period=48)
    macd = IndicatorEngine.calculate_macd(price_data)
    funding = [{"time": p["time"], "value": 0.01} for p in price_data]
    oi = [{"time": p["time"], "value": 1e9 + i * 1e6} for i, p in enumerate(price_data)]

    common_kwargs = dict(
        price_data=price_data,
        lsur_z_aligned=lsur_z,
        cvd_aligned=cvd_aligned,
        oi_percentile=55.0,
        funding_aligned=funding,
        rsi_aligned=rsi,
        ema_fast_aligned=ema_trend["ema_fast"],
        ema_slow_aligned=ema_trend["ema_slow"],
        bb_pctb_aligned=bb,
        donchian_aligned=dc,
        macd_aligned=macd,
        timeframe="1h",
        oi_aligned=oi,
        enable_protection=True,
        symbol="BTC/USDT",
    )

    markers_default, regime_default = IndicatorEngine.calculate_confluence_signals(**common_kwargs)
    precomputed = IndicatorEngine.calculate_market_regime_history(price_data, cvd_aligned)

    with patch.object(
        IndicatorEngine,
        "calculate_market_regime_history",
        wraps=IndicatorEngine.calculate_market_regime_history,
    ) as spy_regime:
        markers_pre, regime_pre = IndicatorEngine.calculate_confluence_signals(
            **common_kwargs,
            precomputed_regime_history=precomputed,
        )
        assert spy_regime.call_count == 0

    assert markers_pre == markers_default
    assert regime_pre == regime_default


def test_macro_cycle_zones_helper_matches_classify_zone():
    rows = [
        {"time": 1000, "euphoria_price_30d_v16": True, "bear_left_active_v16": True, "reg_left_active_v16": True, "reg_context_ok_v16": True, "regime_bear_exit_v16": True, "mayer": 2.1, "dd_180_pct": -0.05, "dd_90_pct": -0.02},
        {"time": 2000, "euphoria_price_30d_v16": False, "bear_left_active_v16": True, "reg_left_active_v16": True, "reg_context_ok_v16": True, "regime_bear_exit_v16": False, "mayer": 0.62, "dd_180_pct": -0.45, "dd_90_pct": np.nan},
        {"time": 3000, "euphoria_price_30d_v16": False, "bear_left_active_v16": False, "reg_left_active_v16": True, "reg_context_ok_v16": True, "regime_bear_exit_v16": False, "mayer": 1.05, "dd_180_pct": -0.18, "dd_90_pct": -0.15},
        {"time": 4000, "euphoria_price_30d_v16": False, "bear_left_active_v16": False, "reg_left_active_v16": True, "reg_context_ok_v16": False, "regime_bear_exit_v16": True, "mayer": 0.90, "dd_180_pct": -0.25, "dd_90_pct": -0.20},
        {"time": 5000, "euphoria_price_30d_v16": False, "bear_left_active_v16": False, "reg_left_active_v16": False, "reg_context_ok_v16": False, "regime_bear_exit_v16": False, "mayer": np.nan, "dd_180_pct": np.nan, "dd_90_pct": 0.0},
    ]
    df_feat = pd.DataFrame(rows)

    expected_all = [
        {
            "time": int(row["time"]),
            "zone": _classify_zone(row) if idx >= 2 else "neutral",
            "mayer": None if pd.isna(row["mayer"]) else round(float(row["mayer"]), 3),
            "dd_180_pct": None if pd.isna(row["dd_180_pct"]) else round(float(row["dd_180_pct"]), 4),
            "dd_90_pct": None if pd.isna(row["dd_90_pct"]) else round(float(row["dd_90_pct"]), 4),
        }
        for idx, (_, row) in enumerate(df_feat.iterrows())
    ]
    assert _build_macro_cycle_zones(df_feat, start_idx=0, warmup_bars=2) == expected_all

    expected_slice = [
        {
            "time": int(row["time"]),
            "zone": _classify_zone(row),
            "mayer": None if pd.isna(row["mayer"]) else round(float(row["mayer"]), 3),
            "dd_180_pct": None if pd.isna(row["dd_180_pct"]) else round(float(row["dd_180_pct"]), 4),
            "dd_90_pct": None if pd.isna(row["dd_90_pct"]) else round(float(row["dd_90_pct"]), 4),
        }
        for _, row in df_feat.iloc[1:].iterrows()
    ]
    assert _build_macro_cycle_zones(df_feat, start_idx=1, warmup_bars=0) == expected_slice


def test_fetcher_vectorized_oi_and_lsur_overlap_scaling_parity():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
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

        now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        base_ts = int(now_utc.timestamp()) - 10 * 3600
        # Bars 0..1: Binance-only prefix (before overlap -> ratio=1.0 causal, never bfilled)
        # Bars 2..4: Overlap OKX + Binance -> OKX=100, BIN=300 => OI ratio_to_bin = 400/300, LS avg = 1.5 ratio_to_bin = 1.5/2.0
        # Bars 5..6: Binance-only suffix after gap (>2 bars ffill limit on OKX -> triggers causal ratio)
        with TestSession() as db:
            for i in range(8):
                t = datetime.fromtimestamp(base_ts + i * 3600, tz=timezone.utc)
                db.add(MarketDataPoint(
                    exchange="binance",
                    symbol="AVAX/USDT",
                    timeframe="1h",
                    timestamp=t,
                    open_interest=300.0,
                    long_short_ratio=2.0,
                ))
                if 2 <= i <= 4:
                    db.add(MarketDataPoint(
                        exchange="okx",
                        symbol="AVAX/USDT",
                        timeframe="1h",
                        timestamp=t,
                        open_interest=100.0,
                        long_short_ratio=1.0,
                    ))
            db.commit()

        with patch("api.core.fetcher.SessionLocal", fake_session), warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            fetcher = DataFetcher()
            fetcher.okx.fetch_open_interest_history = MagicMock(return_value=[])
            fetcher.binance.fetch_open_interest_history = MagicMock(return_value=[])
            fetcher.okx.publicGetRubikStatContractsLongShortAccountRatio = MagicMock(return_value={"code": "0", "data": []})
            fetcher.binance.fapidataGetGloballongshortaccountratio = MagicMock(return_value=[])

            oi = fetcher.fetch_open_interest("AVAX/USDT", limit=8, timeframe="1h")
            ls = fetcher.fetch_long_short_ratio("AVAX/USDT", period="1h", limit=8)

        pandas_warnings = [w for w in caught if "Pandas4Warning" in w.category.__name__ or "inplace" in str(w.message).lower()]
        assert pandas_warnings == [], f"Unexpected pandas warnings: {[str(w.message) for w in pandas_warnings]}"

        # Bars 0..1: Binance-only prefix must use causal ratio 1.0 (no bfill!)
        assert abs(oi[0]["value"] - 300.0) < 1e-6
        assert abs(oi[1]["value"] - 300.0) < 1e-6
        assert abs(ls[0]["value"] - 2.0) < 1e-6
        assert abs(ls[1]["value"] - 2.0) < 1e-6

        # Bars 2..4: overlap sums/averages directly
        assert abs(oi[2]["value"] - 400.0) < 1e-6
        assert abs(ls[2]["value"] - 1.5) < 1e-6

        # Bar 7 (>2 bars after OKX ended at bar 4, so OI ffill(limit=2) is exhausted): scales Binance by 400/300 = 400.0
        assert abs(oi[7]["value"] - 400.0) < 1e-6
        # Bar 5 for LS (OKX missing, no ffill on LS): scales Binance 2.0 by (1.5 / 2.0) = 1.5
        assert abs(ls[5]["value"] - 1.5) < 1e-6
    finally:
        engine.dispose()
