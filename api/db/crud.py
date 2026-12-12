import logging
import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from datetime import datetime, timezone
from sqlalchemy.orm import Session
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy import desc, asc, func, text
from .models import MarketDataPoint, FundingRate, NotificationSetting, NotifiedSignal

logger = logging.getLogger(__name__)


def run_db_migrations(engine):
    """
    Idempotent schema & data migration:
    1. Ensure `top_ls_position_ratio` column exists on `market_data_points`.
    2. Merge legacy uppercase timeframes (e.g. '1H', '1D') into lowercase ('1h', '1d')
       preserving fresh lowercase metrics while backfilling missing older columns.
    """
    metric_cols = [
        "open", "high", "low", "close", "volume",
        "open_interest", "long_short_ratio", "taker_buy_vol", "taker_sell_vol",
        "top_ls_position_ratio",
    ]
    coalesce_updates = ",\n                ".join(
        f"{col} = COALESCE(market_data_points.{col}, EXCLUDED.{col})"
        for col in metric_cols
    )
    col_list = ", ".join(metric_cols)

    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE market_data_points "
            "ADD COLUMN IF NOT EXISTS top_ls_position_ratio DOUBLE PRECISION;"
        ))
        conn.execute(text(
            "ALTER TABLE notification_settings "
            "ADD COLUMN IF NOT EXISTS enable_v8_alerts BOOLEAN NOT NULL DEFAULT TRUE;"
        ))
        upper_count = conn.execute(text(
            "SELECT COUNT(*) FROM market_data_points WHERE timeframe <> LOWER(timeframe);"
        )).scalar() or 0
        if upper_count > 0:
            logger.info(f"Migrating {upper_count} uppercase timeframe rows into lowercase...")
            conn.execute(text(f"""
                INSERT INTO market_data_points (
                    exchange, symbol, timeframe, timestamp, {col_list}
                )
                SELECT DISTINCT ON (exchange, symbol, LOWER(timeframe), timestamp)
                    exchange, symbol, LOWER(timeframe), timestamp, {col_list}
                FROM market_data_points
                WHERE timeframe <> LOWER(timeframe)
                ORDER BY exchange, symbol, LOWER(timeframe), timestamp
                ON CONFLICT (exchange, symbol, timeframe, timestamp) DO UPDATE SET
                    {coalesce_updates};
            """))
            deleted = conn.execute(text(
                "DELETE FROM market_data_points WHERE timeframe <> LOWER(timeframe);"
            )).rowcount
            logger.info(f"Merged and deleted {deleted} legacy uppercase timeframe rows.")

def upsert_market_data(db: Session, records: List[dict]):
    """
    Upsert (Insert or Update) market data points into the database.
    Expects records to be a list of dictionaries matching MarketDataPoint columns.
    Uses PostgreSQL ON CONFLICT DO UPDATE to avoid duplicates and update missing metrics.
    """
    if not records:
        return

    # 1. Lowercase timeframe and deduplicate within batch by primary key
    dedup_dict = {}
    for r in records:
        r['timeframe'] = str(r.get('timeframe', '')).lower()
        pk = (
            str(r.get('exchange', '')),
            str(r.get('symbol', '')),
            str(r.get('timeframe', '')),
            r.get('timestamp')
        )
        if pk in dedup_dict:
            # Merge fields: non-None fields overwrite earlier fields
            for k, v in r.items():
                if v is not None:
                    dedup_dict[pk][k] = v
        else:
            dedup_dict[pk] = dict(r)

    # 2. Sort records by primary index elements to prevent PostgreSQL deadlocks during concurrent upserts
    def get_sort_key(r):
        ts = r.get('timestamp')
        ts_sec = ts.timestamp() if hasattr(ts, 'timestamp') else float(ts or 0)
        return (
            str(r.get('exchange', '')),
            str(r.get('symbol', '')),
            str(r.get('timeframe', '')),
            ts_sec
        )

    sorted_records = sorted(dedup_dict.values(), key=get_sort_key)

    # Keep track of all keys present across all records
    record_keys = set()
    for r in sorted_records:
        record_keys.update(r.keys())

    # Create the insert statement
    stmt = insert(MarketDataPoint).values(sorted_records)

    # Define the fields to update on conflict (only update if explicitly provided)
    update_dict = {
        c.name: c
        for c in stmt.excluded
        if not c.primary_key and c.name in record_keys
    }

    # If no non-primary fields to update, just do nothing
    if not update_dict:
        return

    # Build the UPSERT statement
    # We use COALESCE/GREATEST/LEAST or just simple overwrite.
    # Here we overwrite with the newest API data, which is standard for CCXT backfilling.
    upsert_stmt = stmt.on_conflict_do_update(
        index_elements=['exchange', 'symbol', 'timeframe', 'timestamp'],
        set_=update_dict
    )

    db.execute(upsert_stmt)
    db.commit()

def get_market_data(
    db: Session, 
    symbol: str, 
    timeframe: str, 
    exchange: str = "okx", 
    limit: int = 100,
    start_time: Optional[datetime] = None,
    end_time: Optional[datetime] = None,
    require_ohlcv: bool = False,
    require_column: Optional[str] = None,
) -> List[MarketDataPoint]:
    """
    Retrieve market data points. Order is chronological (ascending timestamp).
    """
    tf_norm = str(timeframe).lower()
    query = db.query(MarketDataPoint).filter(
        MarketDataPoint.symbol == symbol,
        MarketDataPoint.timeframe == tf_norm,
        MarketDataPoint.exchange == exchange
    )

    if require_ohlcv:
        query = query.filter(MarketDataPoint.open.isnot(None))
    if require_column and hasattr(MarketDataPoint, require_column):
        query = query.filter(getattr(MarketDataPoint, require_column).isnot(None))

    if start_time:
        query = query.filter(MarketDataPoint.timestamp >= start_time)
    if end_time:
        query = query.filter(MarketDataPoint.timestamp <= end_time)

    # If no specific time range but limit is requested, we want the *latest* N records, 
    # but returned in chronological order.
    if limit and not start_time and not end_time:
        # Subquery to get the latest N
        latest_records = query.order_by(desc(MarketDataPoint.timestamp)).limit(limit).all()
        # Sort back to chronological
        return sorted(latest_records, key=lambda x: x.timestamp)
    
    # Otherwise return normal query
    if limit:
        query = query.limit(limit)
        
    return query.order_by(asc(MarketDataPoint.timestamp)).all()


def _coerce_dt(val) -> Optional[datetime]:
    if val is None or isinstance(val, datetime):
        return val
    if isinstance(val, str):
        return datetime.fromisoformat(val)
    return val


def get_market_data_stats(
    db: Session,
    symbol: str,
    timeframe: str,
    exchange: str = "okx",
    limit: int = 100,
    require_ohlcv: bool = False,
    require_column: Optional[str] = None,
) -> Tuple[int, Optional[datetime], Optional[datetime]]:
    """
    Lightweight SQL aggregation over the latest-N chronological window.
    Returns (count, min_timestamp, max_timestamp) without hydrating full ORM rows.
    """
    tf_norm = str(timeframe).lower()
    subq = db.query(MarketDataPoint.timestamp.label("ts")).filter(
        MarketDataPoint.symbol == symbol,
        MarketDataPoint.timeframe == tf_norm,
        MarketDataPoint.exchange == exchange,
    )
    if require_ohlcv:
        subq = subq.filter(MarketDataPoint.open.isnot(None))
    if require_column and hasattr(MarketDataPoint, require_column):
        subq = subq.filter(getattr(MarketDataPoint, require_column).isnot(None))

    if limit:
        subq = subq.order_by(desc(MarketDataPoint.timestamp)).limit(limit)

    sub = subq.subquery()
    count_val, min_ts, max_ts = db.query(
        func.count(sub.c.ts),
        func.min(sub.c.ts),
        func.max(sub.c.ts),
    ).one()
    return int(count_val or 0), _coerce_dt(min_ts), _coerce_dt(max_ts)


def get_market_data_columns(
    db: Session,
    symbol: str,
    timeframe: str,
    columns: Sequence[str],
    exchange: str = "okx",
    limit: int = 100,
    require_ohlcv: bool = False,
    require_column: Optional[str] = None,
) -> List[Tuple]:
    """
    Column-projected read of market data points ordered chronologically (ascending timestamp).
    """
    tf_norm = str(timeframe).lower()
    col_objs = [getattr(MarketDataPoint, c) for c in columns]
    query = db.query(*col_objs).filter(
        MarketDataPoint.symbol == symbol,
        MarketDataPoint.timeframe == tf_norm,
        MarketDataPoint.exchange == exchange,
    )
    if require_ohlcv:
        query = query.filter(MarketDataPoint.open.isnot(None))
    if require_column and hasattr(MarketDataPoint, require_column):
        query = query.filter(getattr(MarketDataPoint, require_column).isnot(None))

    if limit:
        rows = query.order_by(desc(MarketDataPoint.timestamp)).limit(limit).all()
        rows.reverse()
        return rows

    return query.order_by(asc(MarketDataPoint.timestamp)).all()


def get_funding_rate_columns(
    db: Session,
    symbol: str,
    exchange: str = "okx",
    limit: int = 300,
) -> List[Tuple]:
    """
    Column-projected read of latest funding rate (timestamp, funding_rate) pairs.
    """
    query = db.query(FundingRate.timestamp, FundingRate.funding_rate).filter(
        FundingRate.symbol == symbol,
        FundingRate.exchange == exchange,
    ).order_by(desc(FundingRate.timestamp))
    if limit:
        query = query.limit(limit)
    return query.all()

def upsert_funding_rates(db: Session, records: List[dict]):
    """
    Upsert funding rate data with batch deduplication and deterministic primary key sorting.
    """
    if not records:
        return

    # 1. Deduplicate within batch by primary key (exchange, symbol, timestamp)
    dedup_dict = {}
    for r in records:
        pk = (
            str(r.get('exchange', '')),
            str(r.get('symbol', '')),
            r.get('timestamp')
        )
        if pk in dedup_dict:
            for k, v in r.items():
                if v is not None:
                    dedup_dict[pk][k] = v
        else:
            dedup_dict[pk] = dict(r)

    # 2. Sort deterministically by primary index elements
    def get_sort_key(r):
        ts = r.get('timestamp')
        ts_sec = ts.timestamp() if hasattr(ts, 'timestamp') else float(ts or 0)
        return (
            str(r.get('exchange', '')),
            str(r.get('symbol', '')),
            ts_sec
        )

    sorted_records = sorted(dedup_dict.values(), key=get_sort_key)

    stmt = insert(FundingRate).values(sorted_records)
    update_dict = {"funding_rate": stmt.excluded.funding_rate}

    upsert_stmt = stmt.on_conflict_do_update(
        index_elements=['exchange', 'symbol', 'timestamp'],
        set_=update_dict
    )

    db.execute(upsert_stmt)
    db.commit()

def get_latest_funding_rate(db: Session, symbol: str, exchange: str = "okx") -> Optional[FundingRate]:
    """
    Get the most recent funding rate.
    """
    return db.query(FundingRate).filter(
        FundingRate.symbol == symbol,
        FundingRate.exchange == exchange
    ).order_by(desc(FundingRate.timestamp)).first()


# --- Notification Persistence & Live Signal Ledger ---


def get_notification_setting(db: Session) -> Optional[NotificationSetting]:
    """Retrieve the singleton notification settings row (id=1), if initialized."""
    return db.query(NotificationSetting).filter(NotificationSetting.id == 1).first()


def upsert_notification_setting(
    db: Session,
    *,
    enabled: bool,
    monitored_symbols: List[str],
    enable_mtf_filter: bool,
    enable_protection: bool,
    allow_intraday_prealert: bool,
    enable_macro_cycle_alerts: bool,
    enable_v8_alerts: bool = True,
) -> NotificationSetting:
    """Create or update singleton notification settings (dialect-neutral ORM for PG & SQLite)."""
    now_dt = datetime.now(timezone.utc)
    row = db.query(NotificationSetting).filter(NotificationSetting.id == 1).first()
    if row is None:
        row = NotificationSetting(
            id=1,
            enabled=bool(enabled),
            monitored_symbols=list(monitored_symbols),
            enable_mtf_filter=bool(enable_mtf_filter),
            enable_protection=bool(enable_protection),
            allow_intraday_prealert=bool(allow_intraday_prealert),
            enable_v8_alerts=bool(enable_v8_alerts),
            enable_macro_cycle_alerts=bool(enable_macro_cycle_alerts),
            updated_at=now_dt,
        )
        db.add(row)
    else:
        row.enabled = bool(enabled)
        row.monitored_symbols = list(monitored_symbols)
        row.enable_mtf_filter = bool(enable_mtf_filter)
        row.enable_protection = bool(enable_protection)
        row.allow_intraday_prealert = bool(allow_intraday_prealert)
        row.enable_v8_alerts = bool(enable_v8_alerts)
        row.enable_macro_cycle_alerts = bool(enable_macro_cycle_alerts)
        row.updated_at = now_dt
    db.commit()
    db.refresh(row)
    return row


def is_signal_dedup_key_recorded(db: Session, dedup_key: str) -> bool:
    """Fast indexed check whether a dedup_key has already been persisted."""
    return (
        db.query(NotifiedSignal.id)
        .filter(NotifiedSignal.dedup_key == dedup_key)
        .first()
        is not None
    )


def record_notified_signal(db: Session, **kwargs) -> Optional[NotifiedSignal]:
    """
    Idempotently persist a successfully dispatched Telegram signal ledger row.
    Deduplicates on unique `dedup_key` cleanly across PostgreSQL and SQLite.
    """
    dedup_key = kwargs.get("dedup_key")
    if not dedup_key:
        raise ValueError("dedup_key is required when recording a notified signal")

    existing = (
        db.query(NotifiedSignal)
        .filter(NotifiedSignal.dedup_key == dedup_key)
        .first()
    )
    if existing is not None:
        return existing

    row = NotifiedSignal(**kwargs)
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        return (
            db.query(NotifiedSignal)
            .filter(NotifiedSignal.dedup_key == dedup_key)
            .first()
        )


def get_recent_notified_signals(db: Session, since_dt: datetime) -> List[NotifiedSignal]:
    """Fetch chronologically ordered notified signals since `since_dt` for startup hydration."""
    return (
        db.query(NotifiedSignal)
        .filter(NotifiedSignal.signal_time >= since_dt)
        .order_by(asc(NotifiedSignal.signal_time), asc(NotifiedSignal.id))
        .all()
    )


def get_notified_signals(
    db: Session,
    strategy_mode: Optional[str] = None,
    symbol: Optional[str] = None,
    limit: int = 100,
) -> List[NotifiedSignal]:
    """Fetch notified signals ordered newest-first, optionally filtered by mode and symbol."""
    clamped_limit = max(1, min(int(limit or 100), 500))
    query = db.query(NotifiedSignal)
    if strategy_mode:
        query = query.filter(NotifiedSignal.strategy_mode == strategy_mode)
    if symbol:
        query = query.filter(NotifiedSignal.symbol == symbol)
    return (
        query.order_by(desc(NotifiedSignal.signal_time), desc(NotifiedSignal.id))
        .limit(clamped_limit)
        .all()
    )


def get_market_ohlcv_since(
    db: Session,
    symbol: str,
    timeframe: str,
    start_time: datetime,
    exchange: str = "okx",
) -> List[Tuple]:
    """Column-projected OHLCV rows ordered ascending from `start_time`."""
    tf_norm = str(timeframe).lower()
    return (
        db.query(
            MarketDataPoint.timestamp,
            MarketDataPoint.open,
            MarketDataPoint.high,
            MarketDataPoint.low,
            MarketDataPoint.close,
        )
        .filter(
            MarketDataPoint.exchange == exchange,
            MarketDataPoint.symbol == symbol,
            MarketDataPoint.timeframe == tf_norm,
            MarketDataPoint.open.isnot(None),
            MarketDataPoint.timestamp >= start_time,
        )
        .order_by(asc(MarketDataPoint.timestamp))
        .all()
    )


def _dt_to_utc_ts(dt: datetime) -> float:
    """Convert timezone-aware (PostgreSQL) or naive UTC (SQLite) datetime to UTC epoch seconds."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.timestamp()


def _tf_seconds(tf: str) -> int:
    tf_l = str(tf or "").lower()
    if tf_l == "15m":
        return 900
    if tf_l == "1h":
        return 3600
    if tf_l == "4h":
        return 14400
    if tf_l == "1d":
        return 86400
    return 3600


def _safe_round(val: Optional[float], digits: int = 2) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def _aggregate_horizon_stats(values: List[Optional[float]]) -> Tuple[int, Optional[float], Optional[float]]:
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return 0, None, None
    wins = sum(1 for v in valid if v > 0.0)
    win_rate = round((wins / len(valid)) * 100.0, 1)
    avg_ret = round(sum(valid) / len(valid), 2)
    return len(valid), win_rate, avg_ret


def _aggregate_mean(values: List[Optional[float]]) -> Optional[float]:
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return None
    return round(sum(valid) / len(valid), 2)


def evaluate_signal_ledger(
    db: Session,
    signals: List[NotifiedSignal],
    live_prices: Optional[Dict[str, float]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Evaluate causal forward-test outcomes (mark-to-market, 24h/72h/7d/30d returns,
    and forward MFE/MAE) for persisted signals using stored OHLCV candles strictly
    after the triggering candle closes (zero look-ahead leakage).
    """
    if not signals:
        return {
            "summary": {
                "total_signals": 0,
                "entry_signals": 0,
                "prealert_signals": 0,
                "exit_events": 0,
                "count_24h": 0,
                "win_rate_24h_pct": None,
                "avg_return_24h_pct": None,
                "count_72h": 0,
                "win_rate_72h_pct": None,
                "avg_return_72h_pct": None,
                "count_7d": 0,
                "win_rate_7d_pct": None,
                "avg_return_7d_pct": None,
                "avg_mfe_pct": None,
                "avg_mae_pct": None,
                "avg_mtm_pct": None,
            },
            "items": [],
        }

    now_val = float(now_ts if now_ts is not None else time.time())
    live_map = live_prices or {}

    # Compute earliest query start per (symbol, tf) so each unique pair is queried at most once
    min_dt_by_pair: Dict[Tuple[str, str], datetime] = {}
    for row in signals:
        sig_dt = row.signal_time if row.signal_time.tzinfo else row.signal_time.replace(tzinfo=timezone.utc)
        candidate_tfs = ("1d", "1h") if row.strategy_mode == "macro_cycle" else ("1h", str(row.timeframe).lower(), "1d")
        for tf_cand in candidate_tfs:
            pair = (row.symbol, tf_cand)
            if pair not in min_dt_by_pair or sig_dt < min_dt_by_pair[pair]:
                min_dt_by_pair[pair] = sig_dt

    candle_cache: Dict[Tuple[str, str], List[Tuple[int, float, float, float, float]]] = {}

    def _get_candles(sym: str, tf_str: str) -> List[Tuple[int, float, float, float, float]]:
        tf_norm = str(tf_str).lower()
        pair = (sym, tf_norm)
        if pair not in candle_cache:
            start_dt = min_dt_by_pair.get(pair)
            if start_dt is None:
                start_dt = min(
                    (
                        r.signal_time if r.signal_time.tzinfo else r.signal_time.replace(tzinfo=timezone.utc)
                        for r in signals
                        if r.symbol == sym
                    ),
                    default=datetime.now(timezone.utc),
                )
            raw_rows = get_market_ohlcv_since(db, symbol=sym, timeframe=tf_norm, start_time=start_dt, exchange="okx")
            parsed: List[Tuple[int, float, float, float, float]] = []
            for ts_dt, o, h, l, c in raw_rows:
                if o is None or h is None or l is None or c is None:
                    continue
                parsed.append((int(_dt_to_utc_ts(ts_dt)), float(o), float(h), float(l), float(c)))
            candle_cache[pair] = parsed
        return candle_cache[pair]

    items: List[Dict[str, Any]] = []
    entry_items: List[Dict[str, Any]] = []
    prealert_count = 0
    exit_count = 0

    for row in signals:
        signal_ts = int(_dt_to_utc_ts(row.signal_time))
        sent_ts = int(_dt_to_utc_ts(row.sent_at))
        tf_norm = str(row.timeframe or "1h").lower()
        tf_sec = _tf_seconds(tf_norm)
        signal_close_ts = signal_ts + tf_sec
        entry_price = float(row.entry_price)
        is_exit_event = (row.strategy_mode == "macro_cycle" and row.direction == "bearish")
        sign = 1.0 if row.direction == "bullish" else -1.0

        # Select causal evaluation candles without duplicating queries
        eval_tf = "1d" if row.strategy_mode == "macro_cycle" else "1h"
        eval_candles = _get_candles(row.symbol, eval_tf)
        forward_candles = [c for c in eval_candles if c[0] >= signal_close_ts]

        if not forward_candles and row.strategy_mode != "macro_cycle":
            for fallback_tf in (tf_norm, "1d"):
                if fallback_tf == eval_tf:
                    continue
                cand = _get_candles(row.symbol, fallback_tf)
                fwd_cand = [c for c in cand if c[0] >= signal_close_ts]
                if fwd_cand or (not eval_candles and cand):
                    eval_tf = fallback_tf
                    eval_candles = cand
                    forward_candles = fwd_cand
                    if fwd_cand:
                        break

        eval_tf_sec = _tf_seconds(eval_tf)

        # Resolve current price: prefer live price > latest 1h fallback (for macro) > latest eval candle > entry
        live_px = live_map.get(row.symbol)
        current_price: Optional[float] = float(live_px) if live_px and live_px > 0 else None
        if current_price is None and row.strategy_mode == "macro_cycle":
            h1_candles = _get_candles(row.symbol, "1h")
            if h1_candles and (not eval_candles or h1_candles[-1][0] >= eval_candles[-1][0]):
                current_price = h1_candles[-1][4]
        if current_price is None:
            if forward_candles:
                current_price = forward_candles[-1][4]
            elif eval_candles:
                current_price = eval_candles[-1][4]
            else:
                current_price = entry_price

        def _horizon_return(horizon_sec: int, signed: bool) -> Optional[float]:
            if entry_price <= 0 or now_val < signal_close_ts + horizon_sec:
                return None
            target_ts = signal_close_ts + horizon_sec
            matched_close: Optional[float] = None
            for c_ts, _o, _h, _l, c_close in forward_candles:
                if c_ts + eval_tf_sec >= target_ts:
                    matched_close = c_close
                    break
            if matched_close is None and forward_candles:
                last_c = forward_candles[-1]
                if last_c[0] + eval_tf_sec >= target_ts - eval_tf_sec:
                    matched_close = last_c[4]
            if matched_close is None:
                return None
            raw_pct = ((matched_close - entry_price) / entry_price) * 100.0
            return _safe_round(raw_pct * sign if signed else raw_pct, 2)

        if is_exit_event:
            exit_count += 1
            status = "exit_event"
            mtm_pct = (
                _safe_round(((current_price - entry_price) / entry_price) * 100.0, 2)
                if entry_price > 0
                else None
            )
            pnl_24h = _horizon_return(86400, signed=False)
            pnl_72h = _horizon_return(259200, signed=False)
            pnl_7d = _horizon_return(604800, signed=False)
            pnl_30d = _horizon_return(2592000, signed=False)
            mfe_pct = None
            mae_pct = None
        else:
            if row.is_prealert:
                prealert_count += 1
            mtm_pct = (
                _safe_round(sign * ((current_price - entry_price) / entry_price) * 100.0, 2)
                if entry_price > 0
                else None
            )
            pnl_24h = _horizon_return(86400, signed=True)
            pnl_72h = _horizon_return(259200, signed=True)
            pnl_7d = _horizon_return(604800, signed=True)
            pnl_30d = _horizon_return(2592000, signed=True)

            mfe_window_sec = 90 * 86400 if row.strategy_mode == "macro_cycle" else 7 * 86400
            matured_window_sec = 30 * 86400 if row.strategy_mode == "macro_cycle" else 7 * 86400
            window_candles = [
                c for c in forward_candles if signal_close_ts <= c[0] < signal_close_ts + mfe_window_sec
            ]
            if window_candles and entry_price > 0:
                if row.direction == "bullish":
                    mfe_raw = max(((c[2] - entry_price) / entry_price) * 100.0 for c in window_candles)
                    mae_raw = min(((c[3] - entry_price) / entry_price) * 100.0 for c in window_candles)
                else:
                    mfe_raw = max(((entry_price - c[3]) / entry_price) * 100.0 for c in window_candles)
                    mae_raw = min(((entry_price - c[2]) / entry_price) * 100.0 for c in window_candles)
                mfe_pct = _safe_round(max(0.0, mfe_raw), 2)
                mae_pct = _safe_round(min(0.0, mae_raw), 2)
            else:
                mfe_pct = None
                mae_pct = None

            status = "matured" if now_val >= signal_close_ts + matured_window_sec else "open"

        item = {
            "id": row.id,
            "dedup_key": row.dedup_key,
            "strategy_mode": row.strategy_mode,
            "symbol": row.symbol,
            "timeframe": row.timeframe,
            "signal_time": signal_ts,
            "sent_at": sent_ts,
            "direction": row.direction,
            "signal_type": row.signal_type,
            "archetype": row.archetype,
            "score": _safe_round(row.score, 2) if row.score is not None else None,
            "entry_price": entry_price,
            "current_price": float(current_price),
            "base_stop": float(row.base_stop) if row.base_stop is not None else None,
            "realized_pnl_pct": _safe_round(row.realized_pnl_pct, 2),
            "signal_text": row.signal_text,
            "is_prealert": bool(row.is_prealert),
            "correlation_warning": bool(row.correlation_warning),
            "is_exit_event": bool(is_exit_event),
            "status": status,
            "mark_to_market_pct": mtm_pct,
            "pnl_24h_pct": pnl_24h,
            "pnl_72h_pct": pnl_72h,
            "pnl_7d_pct": pnl_7d,
            "pnl_30d_pct": pnl_30d,
            "mfe_pct": mfe_pct,
            "mae_pct": mae_pct,
        }
        items.append(item)
        if not is_exit_event and not row.is_prealert:
            entry_items.append(item)

    c24, wr24, avg24 = _aggregate_horizon_stats([x["pnl_24h_pct"] for x in entry_items])
    c72, wr72, avg72 = _aggregate_horizon_stats([x["pnl_72h_pct"] for x in entry_items])
    c7d, wr7d, avg7d = _aggregate_horizon_stats([x["pnl_7d_pct"] for x in entry_items])

    return {
        "summary": {
            "total_signals": len(items),
            "entry_signals": len(entry_items),
            "prealert_signals": prealert_count,
            "exit_events": exit_count,
            "count_24h": c24,
            "win_rate_24h_pct": wr24,
            "avg_return_24h_pct": avg24,
            "count_72h": c72,
            "win_rate_72h_pct": wr72,
            "avg_return_72h_pct": avg72,
            "count_7d": c7d,
            "win_rate_7d_pct": wr7d,
            "avg_return_7d_pct": avg7d,
            "avg_mfe_pct": _aggregate_mean([x["mfe_pct"] for x in entry_items]),
            "avg_mae_pct": _aggregate_mean([x["mae_pct"] for x in entry_items]),
            "avg_mtm_pct": _aggregate_mean([x["mark_to_market_pct"] for x in entry_items]),
        },
        "items": items,
    }
