import logging
from typing import List, Optional, Sequence, Tuple
from datetime import datetime
from sqlalchemy.orm import Session
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy import desc, asc, func, text
from .models import MarketDataPoint, FundingRate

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
