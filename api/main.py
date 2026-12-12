import asyncio
import ctypes
import gc
import hmac
import json
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel as PydanticBaseModel
from sqlalchemy import text
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from api.core.fetcher import DataFetcher
from api.db.database import engine, Base, SessionLocal
from api.db import crud
import api.db.models  # Import to register models with Base

logger = logging.getLogger(__name__)

# --- Configure root logger so INFO messages from scanner/notifier are visible ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

# --- APScheduler: Signal Notification Scheduler & Market Overview Pre-warmer ---
scheduler = AsyncIOScheduler()
_overview_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan: start/stop the APScheduler for periodic signal scanning and market overview pre-warming."""
    from api.core.signal_scanner import scan_and_notify, scan_macro_cycle_and_notify, init_scanner_state_from_db

    # 1. Initialize DB tables with retry logic (up to 5 attempts)
    for attempt in range(1, 6):
        try:
            Base.metadata.create_all(bind=engine)
            crud.run_db_migrations(engine)
            init_scanner_state_from_db()
            logger.info("Database tables, migrations, and scanner state verified successfully.")
            break
        except Exception as e:
            if attempt < 5:
                logger.warning(f"Database connection attempt {attempt}/5 failed ({e}), retrying in 2s...")
                await asyncio.sleep(2)
            else:
                logger.error(f"Failed to connect to database after 5 attempts: {e}")
                raise

    # 2. Schedule APScheduler background jobs with singleton constraints
    scheduler.add_job(
        scan_and_notify,
        trigger=CronTrigger(minute="0,15,30,45", second="25"),
        id="signal_scanner",
        name="Periodic Signal Scanner",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
    )
    scheduler.add_job(
        scan_macro_cycle_and_notify,
        trigger=CronTrigger(hour=0, minute=5, second=0, timezone="UTC"),
        id="macro_cycle_scanner",
        name="Daily 1D Macro Cycle Scanner",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        _background_refresh_market_overview,
        trigger="interval",
        seconds=30,
        id="market_overview_refresher",
        name="Market Overview Pre-warmer",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
        next_run_time=datetime.now(timezone.utc),
    )
    scheduler.start()
    logger.info("APScheduler started — signal scanner & market overview pre-warmer active.")

    yield
    scheduler.shutdown()
    logger.info("APScheduler shut down.")


app = FastAPI(title="SoloQuant API", lifespan=lifespan)

# Compress JSON responses >= 1KB transparently before CORS middleware
app.add_middleware(GZipMiddleware, minimum_size=1000)

DEFAULT_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]


def _parse_cors_origins() -> List[str]:
    """
    Parse comma-separated CORS_ORIGINS from environment while stripping wildcards ('*')
    so allow_credentials=True never violates browser CORS security rules.
    """
    raw = os.getenv("CORS_ORIGINS", "")
    parsed = [
        origin.strip()
        for origin in raw.split(",")
        if origin.strip() and origin.strip() != "*"
    ]
    return parsed if parsed else list(DEFAULT_CORS_ORIGINS)


def verify_api_key(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
) -> None:
    """
    Optional API key protection for mutating/trigger endpoints.
    When SOLO_QUANT_API_KEY is unset/empty (local dev), requests pass through;
    when set, enforces constant-time matching against X-API-Key header.
    """
    expected = os.getenv("SOLO_QUANT_API_KEY", "").strip()
    if not expected:
        return None
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing X-API-Key header.",
        )
    return None


# Enable strict origin-whitelisted CORS for Next.js / configured production domains
app.add_middleware(
    CORSMiddleware,
    allow_origins=_parse_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global DataFetcher instance to maintain the in-memory cache
_fetcher_instance = None
_btc_macro_cache: Dict[str, Dict] = {}
_btc_history_cache: Dict[Tuple[int, str, int, bool], Dict[str, Any]] = {}
_btc_history_locks_guard = threading.Lock()
_btc_history_locks: Dict[Tuple[int, str, int, bool], threading.Lock] = {}
BTC_HISTORY_CACHE_TTL_SEC = 45.0
MARKET_DATA_CACHE_TTL_INTRADAY_SEC = 10.0
MARKET_DATA_CACHE_TTL_DAILY_SEC = 30.0
MARKET_DATA_CACHE_MAX_ENTRIES = 24
_market_data_cache_guard = threading.Lock()
_market_data_cache: "OrderedDict[Tuple[Any, ...], Dict[str, Any]]" = OrderedDict()
_market_data_locks_guard = threading.Lock()
_market_data_locks: Dict[Tuple[Any, ...], threading.Lock] = {}
_market_overview_cache: Dict[str, Any] = {
    "timestamp": 0.0,
    "data": []
}


def _get_btc_history_lock(key: Tuple[int, str, int, bool]) -> threading.Lock:
    with _btc_history_locks_guard:
        lock = _btc_history_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _btc_history_locks[key] = lock
        return lock


def _get_market_data_lock(key: Tuple[Any, ...]) -> threading.Lock:
    with _market_data_locks_guard:
        lock = _market_data_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _market_data_locks[key] = lock
        return lock


def _market_data_cache_ttl(timeframe: str, strategy_mode: str) -> float:
    if timeframe in ("1d", "1w") or strategy_mode == "macro_cycle":
        return MARKET_DATA_CACHE_TTL_DAILY_SEC
    return MARKET_DATA_CACHE_TTL_INTRADAY_SEC


def _build_market_data_cache_key(
    fetcher: DataFetcher,
    formatted_symbol: str,
    timeframe: str,
    limit: int,
    ranging_threshold: int,
    trending_threshold: int,
    enable_protection: bool,
    use_dynamic_profiles: bool,
    enable_mtf_filter: bool,
    min_score: float,
    signal_types: Optional[str],
    include_orderbook: bool,
    include_breakdown: bool,
    lsur_source: str,
    strategy_mode: str,
) -> Tuple[Any, ...]:
    return (
        id(fetcher),
        formatted_symbol,
        timeframe,
        int(limit),
        int(ranging_threshold),
        int(trending_threshold),
        bool(enable_protection),
        bool(use_dynamic_profiles),
        bool(enable_mtf_filter),
        round(float(min_score), 6),
        signal_types or "",
        bool(include_orderbook),
        bool(include_breakdown),
        lsur_source,
        strategy_mode,
    )


def _get_cached_market_entry(
    cache_key: Tuple[Any, ...],
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    curr = time.time() if now is None else now
    with _market_data_cache_guard:
        entry = _market_data_cache.get(cache_key)
        if entry is None:
            return None
        if (curr - float(entry["ts"])) >= float(entry["ttl"]):
            _market_data_cache.pop(cache_key, None)
            return None
        _market_data_cache.move_to_end(cache_key)
        return entry


def _set_cached_market_entry(
    cache_key: Tuple[Any, ...],
    payload: Dict[str, Any],
    ttl: float,
    json_bytes: Optional[bytes] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    curr = time.time() if now is None else now
    entry = {
        "ts": curr,
        "ttl": float(ttl),
        "payload": payload,
        "json_bytes": json_bytes,
    }
    with _market_data_cache_guard:
        expired_keys = [
            k for k, v in _market_data_cache.items()
            if (curr - float(v["ts"])) >= float(v["ttl"])
        ]
        for k in expired_keys:
            _market_data_cache.pop(k, None)
        _market_data_cache[cache_key] = entry
        _market_data_cache.move_to_end(cache_key)
        while len(_market_data_cache) > MARKET_DATA_CACHE_MAX_ENTRIES:
            _market_data_cache.popitem(last=False)
    return entry


def _serialize_market_payload(payload: Dict[str, Any]) -> bytes:
    try:
        return json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except TypeError:
        return json.dumps(jsonable_encoder(payload), allow_nan=False, separators=(",", ":")).encode("utf-8")


def get_fetcher() -> DataFetcher:
    global _fetcher_instance
    if _fetcher_instance is None:
        _fetcher_instance = DataFetcher()
    return _fetcher_instance


_glibc_malloc_trim = None
try:
    _libc = ctypes.CDLL("libc.so.6")
    _libc.malloc_trim.argtypes = [ctypes.c_size_t]
    _libc.malloc_trim.restype = ctypes.c_int
    _glibc_malloc_trim = _libc.malloc_trim
except Exception:
    _glibc_malloc_trim = None


def _reclaim_memory() -> None:
    """Run Python GC and trim glibc arenas back to the OS on Linux containers."""
    gc.collect()
    if _glibc_malloc_trim is not None:
        try:
            _glibc_malloc_trim(0)
        except Exception:
            pass

@app.get("/")
def read_root():
    return {"status": "SoloQuant API is running 🚀"}


@app.get("/health")
def health_check():
    """Container & load-balancer healthcheck verifying live PostgreSQL connectivity."""
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected", "version": "0.8.7"}
    except Exception as e:
        logger.error(f"Healthcheck database query failed: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="Database healthcheck failed.")


@app.post("/clear-cache", dependencies=[Depends(verify_api_key)])
def clear_cache():
    """
    Clears the in-memory cache and re-initializes DataFetcher.
    """
    global _fetcher_instance, _btc_macro_cache, _btc_history_cache, _btc_history_locks, _market_overview_cache
    _fetcher_instance = DataFetcher()
    _btc_macro_cache = {}
    _btc_history_cache = {}
    _btc_history_locks = {}
    with _market_data_cache_guard:
        _market_data_cache.clear()
    with _market_data_locks_guard:
        _market_data_locks.clear()
    _market_overview_cache = {"timestamp": 0.0, "data": []}
    _reclaim_memory()
    return {"status": "success", "message": "Fetcher re-initialized and cache cleared successfully"}

# --- Notification Config Endpoints ---
from api.core.signal_scanner import get_notification_config, update_notification_config
from typing import List, Optional


class NotificationConfigUpdate(PydanticBaseModel):
    enabled: Optional[bool] = None
    monitored_symbols: Optional[List[str]] = None
    enable_mtf_filter: Optional[bool] = None
    enable_protection: Optional[bool] = None
    allow_intraday_prealert: Optional[bool] = None
    enable_v8_alerts: Optional[bool] = None
    enable_macro_cycle_alerts: Optional[bool] = None


@app.get("/notifications/config")
def get_notif_config():
    """Get the current notification settings."""
    return get_notification_config()


@app.post("/notifications/config", dependencies=[Depends(verify_api_key)])
def update_notif_config(body: NotificationConfigUpdate):
    """Update notification settings (toggle on/off, select symbols, mtf, protection, prealert, v8, macro_cycle)."""
    return update_notification_config(
        enabled=body.enabled,
        monitored_symbols=body.monitored_symbols,
        enable_mtf_filter=body.enable_mtf_filter,
        enable_protection=body.enable_protection,
        allow_intraday_prealert=body.allow_intraday_prealert,
        enable_v8_alerts=body.enable_v8_alerts,
        enable_macro_cycle_alerts=body.enable_macro_cycle_alerts,
        persist=True,
    )


@app.get("/notifications/ledger")
def get_notif_ledger(
    strategy_mode: Optional[str] = None,
    symbol: Optional[str] = None,
    limit: int = 100,
):
    """Get persisted Telegram signal history with causal forward-test performance tracking."""
    mode_norm = strategy_mode.strip() if strategy_mode else None
    if mode_norm == "":
        mode_norm = None
    if mode_norm not in (None, "legacy_v8", "macro_cycle"):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid strategy_mode '{strategy_mode}'. Expected 'legacy_v8' or 'macro_cycle'.",
        )

    sym_norm = symbol.strip().replace("-", "/") if symbol else None
    if sym_norm == "":
        sym_norm = None

    live_prices: Dict[str, float] = {}
    with _overview_lock:
        cache_ts = float(_market_overview_cache.get("timestamp", 0.0) or 0.0)
        cached_overview = list(_market_overview_cache.get("data", []) or [])
    if cached_overview and (time.time() - cache_ts <= 300.0):
        for item in cached_overview:
            sym = item.get("symbol")
            px = item.get("price")
            if sym and px is not None:
                live_prices[str(sym)] = float(px)

    with SessionLocal() as db:
        rows = crud.get_notified_signals(
            db,
            strategy_mode=mode_norm,
            symbol=sym_norm,
            limit=limit,
        )
        return crud.evaluate_signal_ledger(db, rows, live_prices=live_prices)


@app.post("/notifications/test", dependencies=[Depends(verify_api_key)])
async def test_notification():
    """Send a test notification to verify Telegram integration."""
    from api.core.notifier import send_telegram_message
    success = await send_telegram_message("✅ Solo-Quant test notification — Telegram integration is working!")
    if success:
        return {"status": "success", "message": "Test notification sent to Telegram."}
    return {"status": "error", "message": "Failed to send. Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."}


@app.post("/notifications/scan-now", dependencies=[Depends(verify_api_key)])
async def trigger_scan_now():
    """Manually trigger a signal scan (useful for testing without waiting 15 min)."""
    from api.core.signal_scanner import scan_and_notify
    await scan_and_notify()
    return {"status": "success", "message": "Manual scan completed."}


@app.post("/notifications/scan-macro-now", dependencies=[Depends(verify_api_key)])
async def trigger_macro_scan_now():
    """Manually trigger the daily 1D Macro Cycle scan."""
    from api.core.signal_scanner import scan_macro_cycle_and_notify
    await scan_macro_cycle_and_notify()
    return {"status": "success", "message": "Manual macro cycle scan completed."}


from api.core.indicators import IndicatorEngine
from api.core.macro_cycle import analyze_macro_cycle

@app.get("/market/{symbol}")
def get_market_data_http(
    symbol: str,
    timeframe: str = '1d',
    limit: int = 100,
    ranging_threshold: int = 3,
    trending_threshold: int = 3,
    enable_protection: bool = False,
    use_dynamic_profiles: bool = True,
    enable_mtf_filter: bool = False,  # Layer 3: enable 4h regime MTF confirmation
    min_score: float = 0.0,
    signal_types: Optional[str] = "structure,reversion,breakout",
    include_orderbook: bool = False,
    include_breakdown: bool = True,
    allow_live_btc_cache: bool = True,
    lsur_source: str = "lsur",
    strategy_mode: str = "legacy_v8",
):
    """
    HTTP endpoint for market data with short-TTL pre-serialized JSON response caching.
    """
    if strategy_mode not in ("legacy_v8", "macro_cycle"):
        raise HTTPException(status_code=400, detail=f"Invalid strategy_mode: {strategy_mode}")

    formatted_symbol = symbol.replace('-', '/')
    cache_eligible = bool(allow_live_btc_cache and not include_orderbook)
    cache_key: Optional[Tuple[Any, ...]] = None

    if cache_eligible:
        fetcher = get_fetcher()
        cache_key = _build_market_data_cache_key(
            fetcher=fetcher,
            formatted_symbol=formatted_symbol,
            timeframe=timeframe,
            limit=limit,
            ranging_threshold=ranging_threshold,
            trending_threshold=trending_threshold,
            enable_protection=enable_protection,
            use_dynamic_profiles=use_dynamic_profiles,
            enable_mtf_filter=enable_mtf_filter,
            min_score=min_score,
            signal_types=signal_types,
            include_orderbook=include_orderbook,
            include_breakdown=include_breakdown,
            lsur_source=lsur_source,
            strategy_mode=strategy_mode,
        )
        cached_entry = _get_cached_market_entry(cache_key)
        if cached_entry is not None:
            cached_bytes = cached_entry.get("json_bytes")
            if cached_bytes is None:
                cached_bytes = _serialize_market_payload(cached_entry["payload"])
                with _market_data_cache_guard:
                    live_entry = _market_data_cache.get(cache_key)
                    if live_entry is not None and live_entry.get("json_bytes") is None:
                        live_entry["json_bytes"] = cached_bytes
            return Response(
                content=cached_bytes,
                media_type="application/json",
                headers={"X-Cache": "HIT"},
            )

    payload = _get_market_data_impl(
        symbol=symbol,
        timeframe=timeframe,
        limit=limit,
        ranging_threshold=ranging_threshold,
        trending_threshold=trending_threshold,
        enable_protection=enable_protection,
        use_dynamic_profiles=use_dynamic_profiles,
        enable_mtf_filter=enable_mtf_filter,
        min_score=min_score,
        signal_types=signal_types,
        include_orderbook=include_orderbook,
        include_breakdown=include_breakdown,
        allow_live_btc_cache=allow_live_btc_cache,
        lsur_source=lsur_source,
        strategy_mode=strategy_mode,
    )
    raw_bytes = _serialize_market_payload(payload)
    if cache_eligible and cache_key is not None:
        with _market_data_cache_guard:
            live_entry = _market_data_cache.get(cache_key)
            if live_entry is not None and live_entry.get("json_bytes") is None:
                live_entry["json_bytes"] = raw_bytes

    return Response(
        content=raw_bytes,
        media_type="application/json",
        headers={"X-Cache": "MISS" if cache_eligible else "BYPASS"},
    )


def get_market_data(
    symbol: str, 
    timeframe: str = '1d', 
    limit: int = 100, 
    ranging_threshold: int = 3, 
    trending_threshold: int = 3, 
    enable_protection: bool = False,
    use_dynamic_profiles: bool = True,
    enable_mtf_filter: bool = False,  # Layer 3: enable 4h regime MTF confirmation
    btc_macro_regime: Optional[Dict] = None,  # Layer 4: BTC macro regime filter for altcoins
    min_score: float = 0.0,
    signal_types: Optional[str] = "structure,reversion,breakout",
    include_orderbook: bool = False,
    include_breakdown: bool = True,
    allow_live_btc_cache: bool = True,
    lsur_source: str = "lsur",
    strategy_mode: str = "legacy_v8",
):
    """
    Get generic market data (Price + Funding + Sentiment).
    """
    return _get_market_data_impl(
        symbol=symbol,
        timeframe=timeframe,
        limit=limit,
        ranging_threshold=ranging_threshold,
        trending_threshold=trending_threshold,
        enable_protection=enable_protection,
        use_dynamic_profiles=use_dynamic_profiles,
        enable_mtf_filter=enable_mtf_filter,
        btc_macro_regime=btc_macro_regime,
        min_score=min_score,
        signal_types=signal_types,
        include_orderbook=include_orderbook,
        include_breakdown=include_breakdown,
        allow_live_btc_cache=allow_live_btc_cache,
        lsur_source=lsur_source,
        strategy_mode=strategy_mode,
    )


def _get_market_data_impl(
    symbol: str,
    timeframe: str = '1d',
    limit: int = 100,
    ranging_threshold: int = 3,
    trending_threshold: int = 3,
    enable_protection: bool = False,
    use_dynamic_profiles: bool = True,
    enable_mtf_filter: bool = False,
    btc_macro_regime: Optional[Dict] = None,
    btc_macro_history: Optional[List[Dict]] = None,
    min_score: float = 0.0,
    signal_types: Optional[str] = "structure,reversion,breakout",
    include_orderbook: bool = False,
    include_breakdown: bool = True,
    allow_live_btc_cache: bool = True,
    lsur_source: str = "lsur",
    strategy_mode: str = "legacy_v8",
):
    if strategy_mode not in ("legacy_v8", "macro_cycle"):
        raise HTTPException(status_code=400, detail=f"Invalid strategy_mode: {strategy_mode}")

    formatted_symbol = symbol.replace('-', '/')
    fetcher = get_fetcher()
    use_response_cache = (
        bool(allow_live_btc_cache)
        and not include_orderbook
        and btc_macro_regime is None
        and btc_macro_history is None
    )
    if not use_response_cache:
        return _compute_market_data_payload(
            fetcher=fetcher,
            formatted_symbol=formatted_symbol,
            timeframe=timeframe,
            limit=limit,
            ranging_threshold=ranging_threshold,
            trending_threshold=trending_threshold,
            enable_protection=enable_protection,
            use_dynamic_profiles=use_dynamic_profiles,
            enable_mtf_filter=enable_mtf_filter,
            btc_macro_regime=btc_macro_regime,
            btc_macro_history=btc_macro_history,
            min_score=min_score,
            signal_types=signal_types,
            include_orderbook=include_orderbook,
            include_breakdown=include_breakdown,
            allow_live_btc_cache=allow_live_btc_cache,
            lsur_source=lsur_source,
            strategy_mode=strategy_mode,
        )

    cache_key = _build_market_data_cache_key(
        fetcher=fetcher,
        formatted_symbol=formatted_symbol,
        timeframe=timeframe,
        limit=limit,
        ranging_threshold=ranging_threshold,
        trending_threshold=trending_threshold,
        enable_protection=enable_protection,
        use_dynamic_profiles=use_dynamic_profiles,
        enable_mtf_filter=enable_mtf_filter,
        min_score=min_score,
        signal_types=signal_types,
        include_orderbook=include_orderbook,
        include_breakdown=include_breakdown,
        lsur_source=lsur_source,
        strategy_mode=strategy_mode,
    )
    cached_entry = _get_cached_market_entry(cache_key)
    if cached_entry is not None:
        return cached_entry["payload"]

    with _get_market_data_lock(cache_key):
        cached_entry = _get_cached_market_entry(cache_key)
        if cached_entry is not None:
            return cached_entry["payload"]

        result = _compute_market_data_payload(
            fetcher=fetcher,
            formatted_symbol=formatted_symbol,
            timeframe=timeframe,
            limit=limit,
            ranging_threshold=ranging_threshold,
            trending_threshold=trending_threshold,
            enable_protection=enable_protection,
            use_dynamic_profiles=use_dynamic_profiles,
            enable_mtf_filter=enable_mtf_filter,
            btc_macro_regime=btc_macro_regime,
            btc_macro_history=btc_macro_history,
            min_score=min_score,
            signal_types=signal_types,
            include_orderbook=include_orderbook,
            include_breakdown=include_breakdown,
            allow_live_btc_cache=allow_live_btc_cache,
            lsur_source=lsur_source,
            strategy_mode=strategy_mode,
        )
        if result.get("data", {}).get("price"):
            _set_cached_market_entry(
                cache_key=cache_key,
                payload=result,
                ttl=_market_data_cache_ttl(timeframe, strategy_mode),
            )
        return result


def _compute_market_data_payload(
    *,
    fetcher: DataFetcher,
    formatted_symbol: str,
    timeframe: str = '1d',
    limit: int = 100,
    ranging_threshold: int = 3,
    trending_threshold: int = 3,
    enable_protection: bool = False,
    use_dynamic_profiles: bool = True,
    enable_mtf_filter: bool = False,
    btc_macro_regime: Optional[Dict] = None,
    btc_macro_history: Optional[List[Dict]] = None,
    min_score: float = 0.0,
    signal_types: Optional[str] = "structure,reversion,breakout",
    include_orderbook: bool = False,
    include_breakdown: bool = True,
    allow_live_btc_cache: bool = True,
    lsur_source: str = "lsur",
    strategy_mode: str = "legacy_v8",
):
    global _btc_macro_cache
    
    try:
        
        # Helper: Map CCXT timeframe to OKX Rubik/OI period
        # OKX Rubik API supports: '5m', '1H', '1D'
        # OKX OI History supports: '5m', '1H', '1D'  
        tf_map = {
            '1m': '5m',   # Round up to nearest supported
            '3m': '5m',
            '5m': '5m',
            '15m': '5m',  # OKX doesn't have 15m, use 5m + merge_asof aligns
            '30m': '1H',
            '1h': '1H',
            '2h': '1H',
            '4h': '1H',
            '6h': '1H',
            '12h': '1H',
            '1d': '1D',
            '1w': '1D',
        }
        indicator_period = tf_map.get(timeframe, '1H')
        
        # 1. Fetch Basic Data and Indicator Data Concurrently
        import concurrent.futures
        fetch_limit = min(limit, 1500) if limit > 1500 else (limit if limit <= 100 else max(limit, 1000))
        daily_limit = min(limit, 1500) if limit > 1500 else (limit if limit <= 100 else max(limit, 1200))
        same_as_daily = (indicator_period == '1D')
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            future_data = pool.submit(fetcher.fetch_market_data, formatted_symbol, timeframe, limit)
            future_ob = pool.submit(fetcher.fetch_order_book_depth, formatted_symbol, limit=400) if include_orderbook else None
            
            future_ls_daily = pool.submit(fetcher.fetch_long_short_ratio, formatted_symbol, period='1D', limit=daily_limit)
            future_ls = None if same_as_daily else pool.submit(fetcher.fetch_long_short_ratio, formatted_symbol, period=indicator_period, limit=fetch_limit)

            future_top_ls_daily = pool.submit(fetcher.fetch_top_trader_position_ratio, formatted_symbol, period='1D', limit=daily_limit)
            future_top_ls = None if same_as_daily else pool.submit(fetcher.fetch_top_trader_position_ratio, formatted_symbol, period=indicator_period, limit=fetch_limit)
            
            future_taker_daily = pool.submit(fetcher.fetch_taker_volume, formatted_symbol, period='1D', limit=daily_limit)
            future_taker = None if same_as_daily else pool.submit(fetcher.fetch_taker_volume, formatted_symbol, period=indicator_period, limit=fetch_limit)
            
            future_oi_daily = pool.submit(fetcher.fetch_open_interest, formatted_symbol, timeframe='1D', limit=daily_limit)
            future_oi_raw = None if same_as_daily else pool.submit(fetcher.fetch_open_interest, formatted_symbol, timeframe=indicator_period, limit=fetch_limit)
            future_breakdown = pool.submit(fetcher.get_exchange_breakdown, formatted_symbol) if include_breakdown else None
            
            # Layer 3 MTF: fetch 4h data concurrently only when needed
            htf_needs_fetch = (strategy_mode != "macro_cycle") and enable_mtf_filter and timeframe not in ('4h', '1d')
            htf_limit = max(1000, limit // 4 + 250) if timeframe == '1h' else max(1000, limit)
            htf_taker_limit = max(1000, limit + 500)
            future_htf_price = pool.submit(fetcher.fetch_market_data, formatted_symbol, '4h', htf_limit) if htf_needs_fetch else None
            future_htf_taker = pool.submit(fetcher.fetch_taker_volume, formatted_symbol, period='1H', limit=htf_taker_limit) if htf_needs_fetch else None
            
            data = future_data.result() or {}
            orderbook = future_ob.result() if future_ob else {"bids": [], "asks": [], "timestamp": int(time.time() * 1000)}
            exchange_breakdown = future_breakdown.result() if future_breakdown else {"binance": 50.0, "okx": 50.0}
            
            ls_ratio_daily = future_ls_daily.result()
            ls_ratio_history_raw = ls_ratio_daily if same_as_daily else future_ls.result()

            top_ls_daily = future_top_ls_daily.result()
            top_ls_raw = top_ls_daily if same_as_daily else future_top_ls.result()
            
            taker_volume_daily = future_taker_daily.result()
            taker_volume_raw = taker_volume_daily if same_as_daily else future_taker.result()
            
            daily_oi_for_percentile = future_oi_daily.result()
            if same_as_daily:
                open_interest_raw = (
                    daily_oi_for_percentile[-fetch_limit:]
                    if (daily_oi_for_percentile and fetch_limit < daily_limit)
                    else daily_oi_for_percentile
                )
            else:
                open_interest_raw = future_oi_raw.result()
            
            htf_price_data = future_htf_price.result() if future_htf_price else None
            htf_taker_raw = future_htf_taker.result() if future_htf_taker else None
            
        # --- Data Alignment: Merge High-Res and Daily for extended history ---
        import pandas as pd
        
        # 1. Prepare Price DataFrame
        # --- Extended History Merging ---
        def merge_history(high_res, daily):
            combined = list(daily or []) if high_res is daily else ((high_res or []) + (daily or []))
            if not combined: return []
            df = pd.DataFrame(combined)
            df['time'] = df['time'].astype(int)
            # Drop duplicates keeping high-res (which is appended first)
            df = df.drop_duplicates(subset=['time'], keep='first').sort_values('time')
            return df.to_dict('records')

        price_data = data.get('price') or []
        if price_data:
            df_price = pd.DataFrame(price_data)
            df_price['time'] = df_price['time'].astype(int)
            df_price = df_price.sort_values('time')

            ls_ratio_history = merge_history(ls_ratio_history_raw, ls_ratio_daily)
            taker_volume = merge_history(taker_volume_raw, taker_volume_daily)
            
            # 2. Align Open Interest
            combined_oi = merge_history(open_interest_raw, daily_oi_for_percentile)
            if combined_oi:
                df_oi = pd.DataFrame(combined_oi)
                merged_oi = pd.merge_asof(
                    df_price[['time']], 
                    df_oi[['time', 'value']], 
                    on='time', 
                    direction='backward'
                )
                import numpy as np
                merged_oi['value'] = merged_oi['value'].ffill().replace(np.nan, None)
                open_interest = merged_oi[['time', 'value']].to_dict('records')
            else:
                open_interest = []

        # 3. Align Funding Rate
            if data.get('funding'):
                df_funding = pd.DataFrame(data['funding'])
                df_funding['time'] = df_funding['time'].astype(int)
                df_funding = df_funding.sort_values('time')
                
                merged_funding = pd.merge_asof(
                    df_price[['time']], 
                    df_funding[['time', 'value']], 
                    on='time', 
                    direction='backward'
                )
                import numpy as np
                merged_funding['value'] = merged_funding['value'].ffill().replace(np.nan, None)
                funding_aligned = merged_funding[['time', 'value']].to_dict('records')
            else:
                funding_aligned = []
                
        # 3.5 Align LS Ratio
            if ls_ratio_history:
                df_ls = pd.DataFrame(ls_ratio_history)
                df_ls['time'] = df_ls['time'].astype(int)
                df_ls = df_ls.sort_values('time')
                
                merged_ls = pd.merge_asof(
                    df_price[['time']], 
                    df_ls[['time', 'value']], 
                    on='time', 
                    direction='backward'
                )
                merged_ls['value'] = merged_ls['value'].ffill().fillna(0)
                ls_aligned_history_val = merged_ls[['time', 'value']].to_dict('records')
                ls_aligned_clean = [x for x in ls_aligned_history_val if x.get('value') and x['value'] > 0]
            else:
                ls_aligned_history_val = []
                ls_aligned_clean = []

            # 3.6 Align Top Trader Position L/S Ratio (Binance Top 20% Whale OI Bias)
            top_ls_history = merge_history(top_ls_raw, top_ls_daily)
            if top_ls_history:
                df_top_ls = pd.DataFrame(top_ls_history)
                df_top_ls['time'] = df_top_ls['time'].astype(int)
                df_top_ls = df_top_ls.sort_values('time')

                merged_top_ls = pd.merge_asof(
                    df_price[['time']],
                    df_top_ls[['time', 'value']],
                    on='time',
                    direction='backward',
                    tolerance=86400 * 2,
                )
                top_ls_aligned = merged_top_ls.dropna(subset=['value'])[['time', 'value']].to_dict('records')
            else:
                top_ls_aligned = []

            # 4. Compute & Align CVD
            # Filter taker volume to price chart's time range FIRST,
            # then compute cumulative sum. This keeps CVD values relative to the visible chart.
            if taker_volume:
                price_start_time = df_price['time'].min()
                price_end_time = df_price['time'].max()
                
                # Only accumulate CVD from data within the price chart's range
                filtered_taker = [t for t in taker_volume if price_start_time <= t['time'] <= price_end_time]
                
                cvd_raw = IndicatorEngine.calculate_cvd_history(filtered_taker)
                if cvd_raw:
                    df_cvd = pd.DataFrame(cvd_raw)
                    df_cvd['time'] = df_cvd['time'].astype(int)
                    df_cvd = df_cvd.sort_values('time')
                    
                    merged_cvd = pd.merge_asof(
                        df_price[['time']],
                        df_cvd[['time', 'value']],
                        on='time',
                        direction='backward'
                    )
                    merged_cvd['value'] = merged_cvd['value'].ffill().fillna(0)
                    cvd_aligned = merged_cvd[['time', 'value']].to_dict('records')
                else:
                    cvd_aligned = []
            else:
                cvd_aligned = [] # Fallback

        else:
            def _finite_float_or_none(val: Any) -> Optional[float]:
                if val is None:
                    return None
                try:
                    fval = float(val)
                except (TypeError, ValueError):
                    return None
                return fval if math.isfinite(fval) else None

            df_price = pd.DataFrame()
            open_interest = [
                {**x, "value": _finite_float_or_none(x.get("value"))}
                for x in (open_interest_raw or [])
            ]
            funding_aligned = [
                {**x, "value": _finite_float_or_none(x.get("value"))}
                for x in (data.get('funding') or [])
            ]

            # Fix UnboundLocalError by properly merging if missing price data
            ls_ratio_history = []
            for x in merge_history(ls_ratio_history_raw, ls_ratio_daily):
                fval = _finite_float_or_none(x.get('value'))
                if fval is not None:
                    ls_ratio_history.append({**x, "value": fval})
            ls_aligned_history_val = ls_ratio_history
            ls_aligned_clean = [x for x in ls_ratio_history if x['value'] > 0]

            top_ls_aligned = []
            for x in merge_history(top_ls_raw, top_ls_daily):
                fval = _finite_float_or_none(x.get('value'))
                if fval is not None:
                    top_ls_aligned.append({**x, "value": fval})
            cvd_aligned = [] # Fallback
        
        # === Layer 3 MTF: Build 4h regime history (no look-ahead bias — uses historical 4h bars only) ===
        htf_regime_history = None
        if enable_mtf_filter and timeframe not in ('4h', '1d') and htf_price_data and (htf_taker_raw or taker_volume_daily):
            try:
                htf_price_list = htf_price_data.get('price', [])
                if htf_price_list and (htf_taker_raw or taker_volume_daily):
                    # Merge high-res htf taker with daily taker for complete deep history
                    htf_taker_combined = merge_history(htf_taker_raw, taker_volume_daily)
                    # Build 4h CVD from merged taker volume
                    htf_price_start = min(p['time'] for p in htf_price_list)
                    htf_price_end = max(p['time'] for p in htf_price_list)
                    htf_taker_filtered = [t for t in htf_taker_combined if htf_price_start <= t['time'] <= htf_price_end]
                    htf_cvd_raw = IndicatorEngine.calculate_cvd_history(htf_taker_filtered)
                    
                    if htf_cvd_raw:
                        df_htf_price = pd.DataFrame(htf_price_list)
                        df_htf_price['time'] = df_htf_price['time'].astype(int)
                        df_htf_price = df_htf_price.sort_values('time')
                        
                        df_htf_cvd = pd.DataFrame(htf_cvd_raw)
                        df_htf_cvd['time'] = df_htf_cvd['time'].astype(int)
                        df_htf_cvd = df_htf_cvd.sort_values('time')
                        
                        merged_htf_cvd = pd.merge_asof(
                            df_htf_price[['time']],
                            df_htf_cvd[['time', 'value']],
                            on='time',
                            direction='backward'
                        )
                        import numpy as np
                        merged_htf_cvd['value'] = merged_htf_cvd['value'].ffill().fillna(0)
                        htf_cvd_aligned = merged_htf_cvd[['time', 'value']].to_dict('records')
                    else:
                        htf_cvd_aligned = []
                    
                    # Calculate 4h regime history (fully causal, no look-ahead bias)
                    htf_regime_history = IndicatorEngine.calculate_market_regime_history(
                        price_data=htf_price_list,
                        cvd_aligned=htf_cvd_aligned,
                    )
            except Exception as htf_err:
                logger.warning(f"MTF 4h regime calc failed, skipping filter: {htf_err}")

        # 3. Calculate Indicators
        # Get current price from last close
        current_price = price_data[-1]['close'] if price_data else 0
        
        # removed: liquidity_walls = IndicatorEngine.calculate_liquidity_density(orderbook, current_price)
        lsur_z_score = IndicatorEngine.calculate_lsur_z_score(ls_aligned_history_val)
        
        # 4. LSUR & Top Trader Position Z-Score History (Aligned to price)
        lsur_z_aligned = IndicatorEngine.calculate_lsur_z_score_history(ls_aligned_history_val)
        lsur_ratio = round(float(ls_aligned_clean[-1]['value']), 3) if ls_aligned_clean else None

        top_ls_ratio = round(float(top_ls_aligned[-1]['value']), 3) if top_ls_aligned else None
        top_ls_z_score = round(IndicatorEngine.calculate_lsur_z_score(top_ls_aligned, window=90, min_periods=14), 2) if top_ls_aligned else 0.0
        top_ls_z_aligned = IndicatorEngine.calculate_lsur_z_score_history(top_ls_aligned)
        
        # 5. OI Percentile (from daily data — always has months of history)
        oi_percentile = IndicatorEngine.calculate_oi_percentile(daily_oi_for_percentile)
        
        # 5.5. EMA Trend Filter (50/200 from price data)
        ema_trend = IndicatorEngine.calculate_ema_trend(price_data, symbol=formatted_symbol)
        trend_state = ema_trend['trend_state']
        
        # 5.6. RSI (14-period)
        rsi_history = IndicatorEngine.calculate_rsi(price_data)
        
        # 5.7. Bollinger Bands %B (20-period, 2 std)
        bb_data = IndicatorEngine.calculate_bollinger_bands(price_data)
        bb_pctb = bb_data['bb_pctb']
        
        # 5.8. Donchian Channel and MACD for Breakout Strategy
        # Dynamic Donchian period: 48 for 15m/1h (48-hour range), 20 for 4h/1d
        donchian_period = 48 if timeframe in ('15m', '1h') else 20
        donchian = IndicatorEngine.calculate_donchian_channel(price_data, period=donchian_period)
        macd_history = IndicatorEngine.calculate_macd(price_data)

        # Resolve effective BTC macro regime & causal per-bar BTC macro history for altcoins
        effective_btc_macro = btc_macro_regime
        effective_btc_history = btc_macro_history
        if strategy_mode != "macro_cycle" and price_data and 'BTC' not in formatted_symbol.upper():
            if effective_btc_history is None and effective_btc_macro is None:
                try:
                    if allow_live_btc_cache:
                        btc_hist_key = (id(fetcher), timeframe, limit, bool(use_dynamic_profiles))
                        cached_entry = _btc_history_cache.get(btc_hist_key)
                        if cached_entry and (time.time() - cached_entry["ts"]) < BTC_HISTORY_CACHE_TTL_SEC:
                            effective_btc_history = cached_entry["history"]
                        else:
                            with _get_btc_history_lock(btc_hist_key):
                                cached_entry = _btc_history_cache.get(btc_hist_key)
                                if cached_entry and (time.time() - cached_entry["ts"]) < BTC_HISTORY_CACHE_TTL_SEC:
                                    effective_btc_history = cached_entry["history"]
                                else:
                                    btc_res = _get_market_data_impl(
                                        symbol='BTC-USDT',
                                        timeframe=timeframe,
                                        limit=limit,
                                        include_orderbook=False,
                                        include_breakdown=False,
                                        enable_mtf_filter=False,
                                        enable_protection=False,
                                        use_dynamic_profiles=use_dynamic_profiles,
                                        allow_live_btc_cache=False,
                                    )
                                    effective_btc_history = _extract_btc_macro_history(btc_res)
                                    if effective_btc_history:
                                        _btc_history_cache[btc_hist_key] = {
                                            "ts": time.time(),
                                            "history": effective_btc_history,
                                        }
                    else:
                        btc_res = _get_market_data_impl(
                            symbol='BTC-USDT',
                            timeframe=timeframe,
                            limit=limit,
                            include_orderbook=False,
                            include_breakdown=False,
                            enable_mtf_filter=False,
                            enable_protection=False,
                            use_dynamic_profiles=use_dynamic_profiles,
                            allow_live_btc_cache=False,
                        )
                        effective_btc_history = _extract_btc_macro_history(btc_res)
                except Exception as btc_err:
                    logger.warning(f"Failed to build causal BTC macro history for {formatted_symbol}: {btc_err}")
                    effective_btc_history = None

            if allow_live_btc_cache and effective_btc_history is None and effective_btc_macro is None and _btc_macro_cache:
                effective_btc_macro = _btc_macro_cache.get(timeframe) or _btc_macro_cache.get('4h') or _btc_macro_cache.get('1h')

        # Select LSUR Z-score source ('lsur' retail global ratio vs 'top_ls' Binance top trader position ratio)
        active_z_aligned = top_ls_z_aligned if (lsur_source == 'top_ls' and top_ls_z_aligned) else lsur_z_aligned

        macro_cycle_state = None
        macro_cycle_zones = []
        ema_20 = []

        # 6 & 9. Signal Engine Branching + Market Regime Detection History
        market_regime_history = IndicatorEngine.calculate_market_regime_history(
            price_data=price_data,
            cvd_aligned=cvd_aligned
        )

        if strategy_mode == "macro_cycle":
            macro_res = analyze_macro_cycle(
                symbol=formatted_symbol,
                price_data=price_data,
                timeframe=timeframe,
                oi_aligned=open_interest,
                funding_settlements=data.get("funding_settlements") or [],
                funding_aligned=funding_aligned,
                lsur_z_aligned=lsur_z_aligned,
            )
            confluence_markers = macro_res["markers"]
            macro_cycle_state = macro_res["macro_cycle_state"]
            macro_cycle_zones = macro_res["macro_cycle_zones"]
            ema_20 = macro_res["ema_20"]
            last_reg = market_regime_history[-1] if market_regime_history else {}
            market_regime = {
                "regime": last_reg.get("regime", "ranging"),
                "direction": last_reg.get("direction", "neutral"),
                "adx": float(last_reg.get("adx", 0.0) or 0.0),
                "bb_width_ratio": float(last_reg.get("bb_width_ratio", 0.0) or 0.0),
                "cvd_consistency": float(last_reg.get("cvd_consistency", 0.0) or 0.0),
                "no_short": False,
                "no_long": False,
            }
        else:
            parsed_allowed_types = [t.strip().lower() for t in signal_types.split(',')] if signal_types else None
            confluence_markers, market_regime = IndicatorEngine.calculate_confluence_signals(
                price_data=price_data,
                lsur_z_aligned=active_z_aligned,
                cvd_aligned=cvd_aligned,
                oi_percentile=oi_percentile,
                funding_aligned=funding_aligned,
                rsi_aligned=rsi_history,
                ema_fast_aligned=ema_trend['ema_fast'],
                ema_slow_aligned=ema_trend['ema_slow'],
                bb_pctb_aligned=bb_pctb,
                donchian_aligned=donchian,
                macd_aligned=macd_history,
                timeframe=timeframe,
                oi_aligned=open_interest,
                ranging_threshold=ranging_threshold,
                trending_threshold=trending_threshold,
                enable_protection=enable_protection,
                symbol=formatted_symbol,
                use_dynamic_profiles=use_dynamic_profiles,
                higher_tf_regime_history=htf_regime_history,  # Layer 3 MTF (None if disabled)
                btc_macro_regime=effective_btc_macro,         # Layer 4 single-bar fallback
                min_score=min_score,
                allowed_types=parsed_allowed_types,
                btc_macro_history=effective_btc_history,      # Layer 4 causal per-bar BTC macro history
                precomputed_regime_history=market_regime_history,
            )
        
        # 7 & 8. Composite Score (Market Pulse) v5 & History
        composite_score_history = IndicatorEngine.calculate_composite_score(
            price_data=price_data,
            lsur_z_aligned=active_z_aligned,
            cvd_aligned=cvd_aligned,
            funding_aligned=funding_aligned,
            rsi_aligned=rsi_history,
            ema_fast_aligned=ema_trend['ema_fast'],
            bb_pctb_aligned=bb_pctb,
            oi_aligned=open_interest,
            timeframe=timeframe,
            symbol=formatted_symbol,
            use_dynamic_profiles=use_dynamic_profiles,
        )
        composite_score = composite_score_history[-1]['value'] if composite_score_history else 50.0

        # Cache BTC macro regime only for live legacy_v8 requests
        if strategy_mode == "legacy_v8" and allow_live_btc_cache and 'BTC' in formatted_symbol.upper() and price_data and len(price_data) >= 250:
            _btc_macro_cache[timeframe] = {
                'regime': market_regime.get('regime', 'ranging'),
                'direction': market_regime.get('direction', 'neutral'),
                'pulse': composite_score,
                'time': time.time(),
            }
            if lsur_source == "lsur" and market_regime_history:
                btc_hist = _extract_btc_macro_history({
                    "indicators": {
                        "market_regime_history": market_regime_history,
                        "composite_score_history": composite_score_history,
                    }
                })
                if btc_hist:
                    _btc_history_cache[(id(fetcher), timeframe, limit, bool(use_dynamic_profiles))] = {
                        "ts": time.time(),
                        "history": btc_hist,
                    }
        
        return {
            "symbol": formatted_symbol,
            "data": {
                "price": df_price.to_dict('records') if not df_price.empty else [],
                "funding": funding_aligned,
                "funding_settlements": data.get("funding_settlements") or [],
            },
            "indicators": {
                "strategy_mode": strategy_mode,
                "lsur_z_score": round(lsur_z_score, 2),
                "lsur_ratio": lsur_ratio,
                "lsur_history": ls_aligned_clean,
                "lsur_z_history": lsur_z_aligned,
                "top_ls_ratio": top_ls_ratio,
                "top_ls_z_score": top_ls_z_score,
                "top_ls_history": top_ls_aligned,
                "top_ls_z_history": top_ls_z_aligned,
                "lsur_markers": confluence_markers,
                "cvd_history": cvd_aligned,
                "open_interest": open_interest,
                "oi_percentile": oi_percentile,
                "ema_20": ema_20,
                "ema_fast": ema_trend['ema_fast'],
                "ema_slow": ema_trend['ema_slow'],
                "trend_state": trend_state,
                "rsi_history": rsi_history,
                "market_regime": market_regime,
                "market_regime_history": market_regime_history,
                "composite_score": composite_score,
                "composite_score_history": composite_score_history,
                "exchange_breakdown": exchange_breakdown,
                "mtf_4h_regime": htf_regime_history[-1] if htf_regime_history else None,  # Layer 3 MTF
                "donchian_channel": donchian,
                "macro_cycle_state": macro_cycle_state,
                "macro_cycle_zones": macro_cycle_zones,
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

# --- Five-Coin Macro Overview & Quadrant Strip Cache & API ---
OVERVIEW_SYMBOLS = ['BTC-USDT', 'ETH-USDT', 'SOL-USDT', 'HYPE-USDT', 'CC-USDT']

def _extract_btc_macro_history(res: Dict) -> Optional[List[Dict]]:
    btc_reg_hist = res.get("indicators", {}).get("market_regime_history", [])
    btc_pulse_hist = res.get("indicators", {}).get("composite_score_history", [])
    if not btc_reg_hist:
        return None
    pulse_map = {p['time']: p['value'] for p in btc_pulse_hist}
    return [
        {
            'time': r['time'],
            'regime': r.get('regime', 'ranging'),
            'direction': r.get('direction', 'neutral'),
            'pulse': pulse_map.get(r['time'], 50.0),
        }
        for r in btc_reg_hist
    ]


def _fetch_single_asset_overview(
    sym: str,
    btc_hist_4h: Optional[List[Dict]] = None,
    btc_hist_1h: Optional[List[Dict]] = None,
) -> Dict:
    # Use limit=300 to ensure full indicator warmup (fetch_limit=1000 in get_market_data)
    res_4h = _get_market_data_impl(
        sym, '4h', limit=300, enable_protection=True,
        btc_macro_history=btc_hist_4h,
        include_orderbook=False, include_breakdown=False, allow_live_btc_cache=False,
    )
    res_1h = _get_market_data_impl(
        sym, '1h', limit=300, enable_protection=True, enable_mtf_filter=False,
        btc_macro_history=btc_hist_1h,
        include_orderbook=False, include_breakdown=False, allow_live_btc_cache=False,
    )
    
    # Truncate and keep only lean summary fields to avoid memory blowup
    p_4h = res_4h.get('data', {}).get('price', [])
    lean_res_4h = {
        "price_tail": p_4h[-7:] if p_4h else [],
        "rsi_4h": float(res_4h.get('indicators', {}).get('rsi_history', [])[-1]['value']) if res_4h.get('indicators', {}).get('rsi_history') else 50.0,
        "oi_tail": res_4h.get('indicators', {}).get('open_interest', [])[-7:] if res_4h.get('indicators', {}).get('open_interest') else [],
        "market_regime": res_4h.get('indicators', {}).get('market_regime', {}),
        "markers": res_4h.get('indicators', {}).get('lsur_markers', [])[-10:] if res_4h.get('indicators', {}).get('lsur_markers') else [],
        "btc_macro_history": _extract_btc_macro_history(res_4h) if 'BTC' in sym else None,
    }
    lean_res_1h = {
        "markers": res_1h.get('indicators', {}).get('lsur_markers', [])[-10:] if res_1h.get('indicators', {}).get('lsur_markers') else [],
        "btc_macro_history": _extract_btc_macro_history(res_1h) if 'BTC' in sym else None,
    }
    return {
        "symbol_key": sym,
        "res_4h": lean_res_4h,
        "res_1h": lean_res_1h
    }

def _compute_and_cache_market_overview() -> List[Dict]:
    global _market_overview_cache
    now = time.time()

    # Concurrency control: prevent overlapping pre-warms with thread lock
    if not _overview_lock.acquire(blocking=False):
        if _market_overview_cache.get("data"):
            return _market_overview_cache["data"]
        _overview_lock.acquire(blocking=True)

    try:
        # Compute BTC first so altcoins reuse its causal BTC macro history without redundant BTC fetches
        btc_overview = _fetch_single_asset_overview('BTC-USDT')
        btc_hist_4h = btc_overview['res_4h'].get('btc_macro_history')
        btc_hist_1h = btc_overview['res_1h'].get('btc_macro_history')

        alt_symbols = [s for s in OVERVIEW_SYMBOLS if s != 'BTC-USDT']
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            alt_results = list(pool.map(
                lambda s: _fetch_single_asset_overview(s, btc_hist_4h=btc_hist_4h, btc_hist_1h=btc_hist_1h),
                alt_symbols,
            ))

        results_raw = [btc_overview] + alt_results
        results_by_sym = {r["symbol_key"]: r for r in results_raw}
        
        # Determine BTC 4h RSI base
        btc_res_4h = results_by_sym.get('BTC-USDT', {}).get('res_4h', {})
        btc_rsi_4h = btc_res_4h.get('rsi_4h', 50.0)

        overview_list = []
        for sym in OVERVIEW_SYMBOLS:
            asset_data = results_by_sym.get(sym)
            if not asset_data:
                continue
            res_4h = asset_data["res_4h"]
            res_1h = asset_data["res_1h"]

            price_list = res_4h.get('price_tail', [])
            price_now = price_list[-1]['close'] if price_list else 0.0

            # 24h Price Change % (6 bars in 4h)
            if len(price_list) >= 7:
                p_24h = price_list[0]['close']
                change_24h_pct = round(((price_now - p_24h) / p_24h) * 100, 2)
            elif len(price_list) > 1:
                p_first = price_list[0]['close']
                change_24h_pct = round(((price_now - p_first) / p_first) * 100, 2)
            else:
                change_24h_pct = 0.0

            # 4h RSI & Relative Strength vs BTC
            rsi_4h = round(res_4h.get('rsi_4h', 50.0), 1)
            rs_vs_btc = 0.0 if sym == 'BTC-USDT' else round(rsi_4h - btc_rsi_4h, 1)

            # 24h Coin-denominated OI change %
            oi_list = res_4h.get('oi_tail', [])
            if len(oi_list) >= 7 and len(price_list) >= 7 and price_now > 0:
                p_24h = price_list[0]['close']
                oi_coin_now = (oi_list[-1]['value'] or 0.0) / price_now
                oi_coin_24h = (oi_list[0]['value'] or 0.0) / p_24h if p_24h > 0 else 0.0
                oi_coin_change_24h_pct = round(((oi_coin_now - oi_coin_24h) / oi_coin_24h) * 100, 2) if oi_coin_24h > 0 else 0.0
            elif len(oi_list) > 1 and len(price_list) > 1 and price_now > 0:
                p_first = price_list[0]['close']
                oi_coin_now = (oi_list[-1]['value'] or 0.0) / price_now
                oi_coin_24h = (oi_list[0]['value'] or 0.0) / p_first if p_first > 0 else 0.0
                oi_coin_change_24h_pct = round(((oi_coin_now - oi_coin_24h) / oi_coin_24h) * 100, 2) if oi_coin_24h > 0 else 0.0
            else:
                oi_coin_change_24h_pct = 0.0

            # Quadrant logic (±3.0% threshold)
            if abs(oi_coin_change_24h_pct) < 3.0:
                quadrant = 'neutral'
            elif rs_vs_btc >= 0 and oi_coin_change_24h_pct >= 3.0:
                quadrant = 'strong_add'
            elif rs_vs_btc < 0 and oi_coin_change_24h_pct >= 3.0:
                quadrant = 'weak_add'
            elif rs_vs_btc >= 0 and oi_coin_change_24h_pct <= -3.0:
                quadrant = 'strong_reduce'
            else:
                quadrant = 'weak_reduce'

            # 4h Market Regime
            regime_dict = res_4h.get('market_regime', {})
            regime_state = regime_dict.get('regime', 'ranging')
            direction = regime_dict.get('direction', 'neutral')
            if regime_state == 'trending' and direction == 'up':
                regime_4h = 'trending_up'
            elif regime_state == 'trending' and direction == 'down':
                regime_4h = 'trending_down'
            else:
                regime_4h = 'ranging'

            # Latest Signal (combined 1h & 4h markers)
            all_markers = (res_1h.get('markers', []) or []) + (res_4h.get('markers', []) or [])
            latest_signal = None
            if all_markers:
                all_markers.sort(key=lambda m: m.get('time', 0))
                latest_m = all_markers[-1]
                m_time = latest_m.get('time', 0)
                m_time_sec = m_time / 1000 if m_time > 1e11 else m_time
                hours_ago = max(0.0, round((now - m_time_sec) / 3600, 1))
                latest_signal = {
                    "direction": latest_m.get('direction', 'neutral'),
                    "time": m_time,
                    "text": latest_m.get('text', ''),
                    "score": latest_m.get('score', 0),
                    "archetype": latest_m.get('archetype', 'reversion'),
                    "hours_ago": hours_ago,
                }

            overview_list.append({
                "symbol": sym.replace('-', '/'),
                "symbol_slug": sym,
                "price": price_now,
                "change_24h_pct": change_24h_pct,
                "rsi_4h": rsi_4h,
                "rs_vs_btc": rs_vs_btc,
                "oi_coin_change_24h_pct": oi_coin_change_24h_pct,
                "quadrant": quadrant,
                "regime_4h": regime_4h,
                "latest_signal": latest_signal
            })

        _market_overview_cache = {
            "timestamp": now,
            "data": overview_list
        }
        return overview_list
    except Exception as e:
        import traceback
        traceback.print_exc()
        if _market_overview_cache.get("data"):
            return _market_overview_cache["data"]
        raise HTTPException(status_code=500, detail=f"Market overview failed: {str(e)}")
    finally:
        _overview_lock.release()
        _reclaim_memory()

async def _background_refresh_market_overview():
    """Background pre-warming task run by APScheduler every 30s."""
    try:
        await asyncio.to_thread(_compute_and_cache_market_overview)
    except Exception as e:
        logger.warning(f"Background market overview pre-warm failed: {e}")

@app.get("/api/market_overview")
@app.get("/market_overview")
def get_market_overview():
    """
    Lightweight batch summary endpoint for BTC, ETH, SOL, HYPE, CC:
    - Relative BTC strength (4h RSI difference)
    - 24h Coin-denominated OI change %
    - Quadrant: strong_add / weak_add / strong_reduce / weak_reduce / neutral
    - 4h Market Regime
    - Latest signal across 1h/4h
    Pre-warmed in background every 30 seconds. Cached for up to 90 seconds.
    """
    global _market_overview_cache
    now = time.time()
    if _market_overview_cache.get("data") and (now - _market_overview_cache["timestamp"] < 90.0):
        return _market_overview_cache["data"]

    return _compute_and_cache_market_overview()

# --- Quant / Grid Trading Endpoints ---
from pydantic import BaseModel
from api.quant.grid_bot import GridBot
from api.core.execution import ExecutionHandler

# Initialize Execution Handler (Dry Run = True)
executor = ExecutionHandler(get_fetcher().exchange, dry_run=True)

@app.get("/quant/smart-params/{symbol}")
def get_smart_grid_params(symbol: str, duration_days: int = 0):
    """
    Returns AI-suggested Grid Parameters based on Liquidity Walls (Live) 
    or Historical Volatility (Backtest).
    """
    formatted_symbol = symbol.replace('-', '/')
    try:
        fetcher = get_fetcher()
        
        if duration_days > 0:
            import time
            # Backtest Mode: Establish range from the starting point in the past
            end_time = int(time.time() * 1000)
            start_time = end_time - (duration_days * 24 * 3600 * 1000)
            
            history = fetcher.fetch_history(formatted_symbol, start_time, end_time, '1h')
            if not history:
                raise HTTPException(status_code=404, detail="No historical data found for duration")
            
            start_price = history[0]['close']
            current_price = history[-1]['close']
            
            # Volatility mapping logic based on duration and asset class
            vol_factor = 0.03 if duration_days <= 3 else (0.06 if duration_days <= 7 else 0.125)
            if 'BTC' not in symbol and 'ETH' not in symbol:
                vol_factor *= 1.5 # Altcoins generally fluctuate more
                
            # Range encompassing both the historical start price and the current price
            min_price = min(start_price, current_price)
            max_price = max(start_price, current_price)
                
            lower_price = min_price * (1 - vol_factor)
            upper_price = max_price * (1 + vol_factor)
            z_score = 0.0 # Sentiment uncalculated for that specific exact split second
            
        else:
            # 1. Fetch needed data (Live Mode)
            price_data = fetcher.fetch_market_data(formatted_symbol, limit=1)
            current_price = price_data['price'][-1]['close']
            
            orderbook = fetcher.fetch_order_book_depth(formatted_symbol, limit=400)
            ls_ratio_history = fetcher.fetch_long_short_ratio(formatted_symbol, limit=100)
            
            # 2. Analyze Indicators
            walls = IndicatorEngine.calculate_liquidity_density(orderbook, current_price)
            z_score = IndicatorEngine.calculate_lsur_z_score(ls_ratio_history)
            
            # 3. Determine Smart Range
            # Lower = First major Support Wall (Bid)
            # Upper = First major Resistance Wall (Ask)
            lower_price = walls['bid_walls'][0]['price'] if walls['bid_walls'] else current_price * 0.95
            upper_price = walls['ask_walls'][0]['price'] if walls['ask_walls'] else current_price * 1.05
            
            # Ensure range is valid
            if lower_price >= current_price: lower_price = current_price * 0.98
            if upper_price <= current_price: upper_price = current_price * 1.02
        
        return {
            "symbol": formatted_symbol,
            "current_price": current_price,
            "lower_price": lower_price,
            "upper_price": upper_price,
            "grid_count": 20, # Default recommended
            "sentiment_score": z_score,
            "signal": "wait" if abs(z_score) > 2 else "neutral" # Simple signal hint
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class GridParams(BaseModel):
    symbol: str
    lower_price: float
    upper_price: float
    grid_count: int
    investment: float

@app.post("/quant/grid/preview")
def preview_grid(params: GridParams):
    """
    Calculates grid lines and simulated initial orders.
    """
    try:
        bot = GridBot(
            params.symbol, 
            params.lower_price, 
            params.upper_price, 
            params.grid_count, 
            params.investment
        )
        
        # Calculate theoretical orders at current price
        # Need current price and sentiment
        formatted_symbol = params.symbol.replace('-', '/')
        fetcher = get_fetcher()
        ticker = fetcher.binance.fetch_ticker(formatted_symbol)
        current_price = ticker['last']
        
        # Fetch Sentiment for Smart Guard
        ls_ratio_history = fetcher.fetch_long_short_ratio(formatted_symbol, limit=100)
        z_score = IndicatorEngine.calculate_lsur_z_score(ls_ratio_history)
        
        orders = bot.get_orders_for_price(current_price, sentiment_score=z_score)
        
        return {
            "grid_lines": bot.grids,
            "current_price": current_price,
            "simulated_orders": orders,
            "sentiment_score": z_score
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/quant/grid/start")
def start_grid(params: GridParams):
    """
    Starts a Grid Bot (Dry Run Only for now).
    """
    # For now, just simulate placements
    try:
        # Re-instantiate bot (in memory storage comes later)
        bot = GridBot(
            params.symbol, 
            params.lower_price, 
            params.upper_price, 
            params.grid_count, 
            params.investment
        )
        
        formatted_symbol = params.symbol.replace('-', '/')
        fetcher = get_fetcher()
        ticker = fetcher.binance.fetch_ticker(formatted_symbol)
        current_price = ticker['last']
        
        # Fetch Sentiment for Smart Guard
        ls_ratio_history = fetcher.fetch_long_short_ratio(formatted_symbol, limit=100)
        z_score = IndicatorEngine.calculate_lsur_z_score(ls_ratio_history)
        
        orders = bot.get_orders_for_price(current_price, sentiment_score=z_score)
        
        executed_orders = []
        for order in orders:
            res = executor.place_order(
                symbol=order['symbol'],
                side=order['side'],
                order_type=order['type'],
                amount=order['amount'],
                price=order['price']
            )
            executed_orders.append(res)
            
        return {
            "status": "started",
            "mode": "dry_run" if executor.dry_run else "live",
            "orders_placed": executed_orders,
            "sentiment_guard": "active" if abs(z_score) > 2 else "monitoring"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- Backtesting API ---
from api.quant.backtester import Backtester
import time

class BacktestParams(BaseModel):
    symbol: str
    lower_price: float
    upper_price: float
    grid_count: int
    investment: float
    duration_days: int = 7 # Default backtest 7 days
    fee_rate: float = 0.0008 # 0.08% default spot fee
    is_ai_mode: bool = False
    ranging_threshold: int = 3
    trending_threshold: int = 3
    enable_protection: bool = False
    use_dynamic_profiles: bool = True

@app.post("/quant/backtest")
def run_backtest(params: BacktestParams):
    try:
        formatted_symbol = params.symbol.replace('-', '/')
        fetcher = get_fetcher()
        
        # 1. Fetch Price History
        end_time = int(time.time() * 1000)
        start_time = end_time - (params.duration_days * 24 * 60 * 60 * 1000)
        
        history = fetcher.fetch_history(formatted_symbol, start_time, end_time, '1h')
        
        if not history:
             raise HTTPException(status_code=404, detail="No historical data found")

        # 2. Fetch AI Indicators History if AI mode is ON
        # In a real heavy backtester, we'd cache this heavily or pull from DB.
        # For our lightweight demo, we fetch or compute on the fly.
        regime_data = []
        pulse_data = []
        
        # Simple LSUR fallback for non-AI mode
        hours_needed = params.duration_days * 24
        lsur_raw = fetcher.fetch_long_short_ratio(formatted_symbol, period='1H', limit=hours_needed + 50) 
        
        import pandas as pd
        import numpy as np
        
        lsur_df = pd.DataFrame(lsur_raw)
        if not lsur_df.empty:
            lsur_df['value'] = lsur_df['value'].astype(float)
            lsur_df = lsur_df.sort_values('time')
            window = 20
            lsur_df['mean'] = lsur_df['value'].rolling(window=window).mean()
            lsur_df['std'] = lsur_df['value'].rolling(window=window).std()
            lsur_df['z_score'] = (lsur_df['value'] - lsur_df['mean']) / lsur_df['std']
            sentiment_data = lsur_df[['time', 'z_score']].dropna().rename(columns={'z_score': 'value'}).to_dict('records')
        else:
            sentiment_data = []

        if params.is_ai_mode:
            # Reusing the existing calculation pipelines
            taker_vol_raw = fetcher.fetch_taker_volume(formatted_symbol, period='1h', limit=hours_needed + 50)
            
            # Align CVD
            df_price = pd.DataFrame(history).sort_values('time')
            
            if taker_vol_raw:
                cvd_raw = IndicatorEngine.calculate_cvd_history(taker_vol_raw)
                if cvd_raw:
                    df_cvd = pd.DataFrame(cvd_raw)
                    df_cvd['time'] = df_cvd['time'].astype(int)
                    df_cvd = df_cvd.sort_values('time')
                    merged_cvd = pd.merge_asof(
                        df_price[['time']],
                        df_cvd[['time', 'value']],
                        on='time',
                        direction='backward'
                    )
                    merged_cvd['value'] = merged_cvd['value'].ffill().fillna(0)
                    cvd_aligned = merged_cvd[['time', 'value']].to_dict('records')
                else:
                    cvd_aligned = []
            else:
                cvd_aligned = []
                
            regime_history_full = IndicatorEngine.calculate_market_regime_history(
                price_data=history,
                cvd_aligned=cvd_aligned
            )
            # Map for quick O(1) time lookups
            regime_data = {r['time']: r for r in regime_history_full}
            
            # (Optional: Also calculate Pulse for visual backtest overlay)
            # pulse_score_full = IndicatorEngine.calculate_composite_score_history(...)
            # pulse_data = {p['time']: p['value'] for p in pulse_score_full}

        # 3. Init Bot
        bot = GridBot(
            params.symbol, 
            params.lower_price, 
            params.upper_price, 
            params.grid_count, 
            params.investment
        )
        
        # 4. Run Backtest
        tester = Backtester(
            bot, 
            history, 
            sentiment_data=sentiment_data, 
            regime_data=regime_data,
            enable_protection=params.enable_protection,
            fee_rate=params.fee_rate
        )
        result = tester.run()
        
        # 5. Metrics
        initial = params.investment
        final = result['final_balance']
        pnl = final - initial
        pnl_percent = (pnl / initial) * 100
        
        return {
            "strategy_mode": "legacy_v8",
            "metrics": {
                "initial_balance": initial,
                "final_balance": final,
                "pnl": pnl,
                "pnl_percent": pnl_percent,
                "total_trades": len(result['trades']),
                "total_fees_paid": result.get("total_fees_paid", 0.0)
            },
            "ai_metrics": result.get("ai_metrics", {}),
            "equity_curve": result['equity'],
            "trades": result['trades'] # Return all trades for full details
        }
        
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

# --- Signal-Driven Backtesting API (v2) ---
from api.quant.signal_backtester import SignalBacktester
from api.quant.macro_cycle_backtester import run_macro_cycle_backtest
from api.quant.signal_strategy import SignalStrategyConfig, get_risk_profile

class SignalBacktestParams(BaseModel):
    symbol: str = 'BTC/USDT'
    investment: float = 10000.0
    duration_days: int = 30
    timeframe: str = '1h'
    strategy_mode: str = 'legacy_v8'
    # Risk & Position Management (None = auto-resolve validated profile for symbol/timeframe)
    risk_per_trade_pct: float = 2.0
    take_profit_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    trailing_stop_pct: Optional[float] = None
    trailing_activation_pct: Optional[float] = None
    max_positions: int = 1
    fee_rate: float = 0.0005
    slippage_bps: float = 5.0
    include_funding: bool = True
    trailing_path_mode: str = 'ohlc'
    use_optimal_risk_profile: bool = True
    allow_short: bool = True
    reverse_on_signal: bool = True
    enable_partial_tp: bool = False
    partial_tp_ratio: float = 0.5
    # Confluence Signal Tuning
    ranging_threshold: int = 3
    trending_threshold: int = 3
    enable_protection: bool = True
    use_dynamic_profiles: bool = True
    enable_mtf_filter: bool = True  # Layer 3: 4h regime MTF confirmation
    min_score: float = 0.0
    signal_types: str = "structure,reversion,breakout"
    lsur_source: str = "lsur"

@app.post("/quant/signal-backtest")
def run_signal_backtest(params: SignalBacktestParams):
    """
    Run a Signal-driven backtest using confluence signals (legacy_v8)
    or the Phase 1.6 1D Macro Cycle engine (macro_cycle).
    """
    try:
        if params.strategy_mode not in ("legacy_v8", "macro_cycle"):
            raise HTTPException(status_code=400, detail=f"Invalid strategy_mode: {params.strategy_mode}")

        formatted_symbol = params.symbol.replace('-', '/')
        effective_tf = '1d' if params.strategy_mode == 'macro_cycle' else params.timeframe
        
        # 1. Dynamically calculate required K-line count based on timeframe + 250 warmup bars
        if effective_tf == '1h':
            required_candles = params.duration_days * 24 + 250
        elif effective_tf == '4h':
            required_candles = params.duration_days * 6 + 250
        elif effective_tf == '1d':
            required_candles = params.duration_days + 250
        else:
            required_candles = params.duration_days * 24 + 250

        fetch_limit = max(2000, required_candles) if params.strategy_mode == 'macro_cycle' else max(1000, required_candles)

        # 2. Fetch data cleanly without orderbook/breakdown or live BTC cache contamination
        market_res = get_market_data(
            symbol=params.symbol,
            timeframe=effective_tf,
            limit=fetch_limit,
            ranging_threshold=params.ranging_threshold,
            trending_threshold=params.trending_threshold,
            enable_protection=params.enable_protection,
            use_dynamic_profiles=params.use_dynamic_profiles,
            enable_mtf_filter=params.enable_mtf_filter,  # Layer 3 MTF
            min_score=params.min_score,
            signal_types=params.signal_types,
            include_orderbook=False,
            include_breakdown=False,
            allow_live_btc_cache=False,
            lsur_source=params.lsur_source,
            strategy_mode=params.strategy_mode,
        )

        history = market_res["data"]["price"]
        funding_settlements = market_res["data"].get("funding_settlements", [])
        confluence_markers = market_res["indicators"]["lsur_markers"]

        if not history:
            raise HTTPException(status_code=404, detail="No historical data found")

        if params.strategy_mode == "macro_cycle":
            return run_macro_cycle_backtest(
                symbol=formatted_symbol,
                price_history=history,
                duration_days=params.duration_days,
                investment=params.investment,
                fee_rate=params.fee_rate,
                slippage_bps=params.slippage_bps,
                include_funding=params.include_funding,
                funding_settlements=funding_settlements,
                oi_aligned=market_res.get("indicators", {}).get("open_interest"),
                funding_aligned=market_res.get("data", {}).get("funding"),
                lsur_z_aligned=market_res.get("indicators", {}).get("lsur_z_history"),
            )

        # 3. Compute actual start time for the backtest window
        import time
        end_time = int(time.time() * 1000)
        actual_start_time = end_time - (params.duration_days * 24 * 3600 * 1000)

        # Resolve per-(symbol, timeframe) risk parameters when omitted
        default_cfg = SignalStrategyConfig()
        profile = get_risk_profile(formatted_symbol, params.timeframe) if params.use_optimal_risk_profile else {
            'take_profit_pct': default_cfg.take_profit_pct,
            'stop_loss_pct': default_cfg.stop_loss_pct,
            'trailing_stop_pct': default_cfg.trailing_stop_pct,
            'trailing_activation_pct': default_cfg.trailing_activation_pct,
        }
        eff_tp = params.take_profit_pct if params.take_profit_pct is not None else profile['take_profit_pct']
        eff_sl = params.stop_loss_pct if params.stop_loss_pct is not None else profile['stop_loss_pct']
        eff_trail = params.trailing_stop_pct if params.trailing_stop_pct is not None else profile['trailing_stop_pct']
        eff_act = params.trailing_activation_pct if params.trailing_activation_pct is not None else profile['trailing_activation_pct']

        # 4. Build Config & Run Signal Backtester
        config = SignalStrategyConfig(
            symbol=formatted_symbol,
            investment=params.investment,
            risk_per_trade_pct=params.risk_per_trade_pct,
            take_profit_pct=eff_tp,
            stop_loss_pct=eff_sl,
            trailing_stop_pct=eff_trail,
            trailing_activation_pct=eff_act,
            max_positions=params.max_positions,
            fee_rate=params.fee_rate,
            slippage_bps=params.slippage_bps,
            include_funding=params.include_funding,
            trailing_path_mode=params.trailing_path_mode,
            allow_short=params.allow_short,
            reverse_on_signal=params.reverse_on_signal,
            enable_partial_tp=params.enable_partial_tp,
            partial_tp_ratio=params.partial_tp_ratio,
            enable_protection=params.enable_protection,
            enable_mtf_filter=params.enable_mtf_filter,
            use_dynamic_profiles=params.use_dynamic_profiles,
            min_score=params.min_score,
            allowed_types=[s.strip().lower() for s in params.signal_types.split(",") if s.strip()] if params.signal_types else None,
        )
        config.validate()

        # Filter back down to actual requested duration for the backtest
        actual_start_sec = actual_start_time / 1000
        backtest_history = [c for c in history if c['time'] >= actual_start_sec]
        backtest_markers = [m for m in confluence_markers if m['time'] >= actual_start_sec]
        backtest_funding = [f for f in funding_settlements if f['time'] >= actual_start_sec]

        tester = SignalBacktester(
            config,
            backtest_history,
            backtest_markers,
            funding_rates=backtest_funding,
        )
        result = tester.run()

        # 5. Build Response
        initial = params.investment
        final = result['final_balance']
        pnl = final - initial
        pnl_percent = (pnl / initial) * 100

        return {
            "strategy_mode": "legacy_v8",
            "metrics": {
                "initial_balance": initial,
                "final_balance": round(final, 2),
                "pnl": round(pnl, 2),
                "pnl_percent": round(pnl_percent, 2),
                "total_trades": result['metrics']['total_trades'],
                "win_rate": result['metrics']['win_rate'],
                "winning_trades": result['metrics']['winning_trades'],
                "losing_trades": result['metrics']['losing_trades'],
                "avg_win_pct": result['metrics']['avg_win_pct'],
                "avg_loss_pct": result['metrics']['avg_loss_pct'],
                "profit_factor": result['metrics']['profit_factor'],
                "max_drawdown_pct": result['metrics']['max_drawdown_pct'],
                "sharpe_ratio": result['metrics']['sharpe_ratio'],
                "total_fees_paid": result['total_fees_paid'],
                "total_funding_pnl": result.get('total_funding_pnl', 0.0),
                "avg_mfe_pct": result['metrics'].get('avg_mfe_pct', 0.0),
                "avg_mae_pct": result['metrics'].get('avg_mae_pct', 0.0),
            },
            "equity_curve": result['equity'],
            "trades": result['trades'],
            "signals_used": backtest_markers,
            "positions": result['positions'],
            "price_data": backtest_history,
            "debug_history_len": len(history),
            "debug_markers_len": len(confluence_markers)
        }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
