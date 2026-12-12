import ccxt
import logging
import math
import pandas as pd
import numpy as np
import threading
import time
import concurrent.futures
from typing import Tuple, Dict, List, Optional, Any
from datetime import datetime, timezone

from api.db.database import SessionLocal
from api.db import crud

logger = logging.getLogger(__name__)


def _wrap_load_markets_threadsafe(exchange: Any, lock: threading.Lock) -> None:
    """Serialize CCXT load_markets() calls per exchange to prevent parallel duplicate allocations."""
    orig_load = exchange.load_markets

    def _safe_load_markets(reload: bool = False, params: Optional[Dict] = None):
        if getattr(exchange, "markets", None) and not reload:
            return exchange.markets
        with lock:
            if getattr(exchange, "markets", None) and not reload:
                return exchange.markets
            return orig_load(reload=reload, params=params or {})

    exchange.load_markets = _safe_load_markets


class DataFetcher:
    """
    SoloQuant Data Handler with PostgreSQL Integration (Aggregator Edition).
    """
    def __init__(self):
        self.okx = ccxt.okx({
            'options': {
                'defaultType': 'swap',
                'fetchMarkets': {'types': ['swap']},
            }
        })
        self.binance = ccxt.binance({
            'options': {
                'defaultType': 'future',
                'fetchMarkets': {'types': ['linear']},
            }
        })
        self._okx_markets_lock = threading.Lock()
        self._binance_markets_lock = threading.Lock()
        _wrap_load_markets_threadsafe(self.okx, self._okx_markets_lock)
        _wrap_load_markets_threadsafe(self.binance, self._binance_markets_lock)
        # Right-size HTTPAdapter connection pool (4 overview altcoins * 8 inner workers = 32 concurrent calls)
        from requests.adapters import HTTPAdapter
        adapter = HTTPAdapter(pool_connections=40, pool_maxsize=40)
        if hasattr(self.okx, 'session'):
            self.okx.session.mount('https://', adapter)
            self.okx.session.mount('http://', adapter)
        if hasattr(self.binance, 'session'):
            self.binance.session.mount('https://', adapter)
            self.binance.session.mount('http://', adapter)

        self.exchange = self.okx
        self.latest_oi_breakdown = {"binance": 0, "okx": 0, "total": 0}
        self._breakdown_cache: Dict[str, Dict[str, Any]] = {}
        self._latest_valid_oi: Dict[str, Dict[str, float]] = {}
        self._full_history_exhausted: Dict[Tuple[str, str], float] = {}
        self._funding_history_exhausted: Dict[str, float] = {}
        self._history_exhausted: Dict[Tuple[str, str, str], float] = {}
        self._last_sync: Dict[Tuple[str, str, str], Tuple[float, int]] = {}
        self._key_locks_guard = threading.Lock()
        self._key_locks: Dict[Tuple[str, str, str], threading.Lock] = {}

    def _get_sync_lock(self, key: Tuple[str, str, str]) -> threading.Lock:
        with self._key_locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def _is_sync_fresh(self, key: Tuple[str, str, str], requested_limit: int, ttl_sec: float) -> bool:
        entry = self._last_sync.get(key)
        if not entry:
            return False
        synced_at, synced_limit = entry
        return (time.time() - synced_at) < ttl_sec and requested_limit <= synced_limit

    def _mark_synced(self, key: Tuple[str, str, str], synced_limit: int, ttl_sec: float = 300.0) -> None:
        now = time.time()
        prev = self._last_sync.get(key)
        if prev and (now - prev[0]) < ttl_sec:
            synced_limit = max(prev[1], synced_limit)
        self._last_sync[key] = (now, synced_limit)

    @staticmethod
    def _derivative_sync_ttl(p_lower: str) -> float:
        if p_lower in ('1d', '2d', '3d', '1w'):
            return 300.0
        if 'm' in p_lower:
            return 30.0
        return 60.0

    @staticmethod
    def _ohlcv_sync_ttl(timeframe: str) -> float:
        return 5.0

    def _ms_to_dt(self, ms: int) -> datetime:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)

    @staticmethod
    def _dt_to_sec(dt: datetime) -> int:
        aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return int(aware.timestamp())

    @staticmethod
    def _dt_to_float_sec(dt: datetime) -> float:
        aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return aware.timestamp()

    def fetch_market_data(self, symbol: str, timeframe: str = '1d', limit: int = 90) -> Dict:
        """
        Fetches OHLCV (Spot) and Funding Rate (Perp) History.
        """
        # Use swap symbol for DB storage
        db_symbol = symbol
        base_asset = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
        swap_symbol = f"{base_asset}-USDT-SWAP"
        
        # Use CCXT Unified Symbol for API fetching to avoid safeMarket ambiguity errors
        ccxt_symbol = f"{base_asset}/USDT:USDT"
        funding_symbol = swap_symbol

        ohlcv_sync_key = ("ohlcv", db_symbol, timeframe)
        funding_sync_key = ("funding", funding_symbol, "all")
        ohlcv_ttl = self._ohlcv_sync_ttl(timeframe)
        funding_ttl = 300.0

        with self._get_sync_lock(ohlcv_sync_key):
            ohlcv_fresh = self._is_sync_fresh(ohlcv_sync_key, limit, ohlcv_ttl)
            funding_fresh = self._is_sync_fresh(funding_sync_key, limit, funding_ttl)

            if not (ohlcv_fresh and funding_fresh):
                if not self.exchange.markets:
                    try:
                        self.exchange.load_markets()
                    except Exception:
                        pass

                # Step 1: Check cache gap in a short-lived DB session
                with SessionLocal() as db:
                    db_count, first_dt, latest_dt = crud.get_market_data_stats(
                        db, symbol=db_symbol, timeframe=timeframe, exchange="okx", limit=limit, require_ohlcv=True
                    )
                    
                is_full_fetch = db_count < limit
                has_timeline_gap = False
                
                # Calculate missing candles to fill any time gaps
                missed_candles = 10
                if db_count > 0 and first_dt is not None and latest_dt is not None:
                    latest_ts = self._dt_to_float_sec(latest_dt)
                    first_ts = self._dt_to_float_sec(first_dt)
                    now_ts = time.time()
                    
                    tf_sec = 60
                    tf_l = timeframe.lower()
                    if 'm' in tf_l: tf_sec = int(tf_l.replace('m', '')) * 60
                    elif 'h' in tf_l: tf_sec = int(tf_l.replace('h', '')) * 3600
                    elif 'd' in tf_l: tf_sec = int(tf_l.replace('d', '')) * 86400
                    elif 'w' in tf_l: tf_sec = int(tf_l.replace('w', '')) * 86400 * 7
                    
                    diff = now_ts - latest_ts
                    span = latest_ts - first_ts
                    expected_span = (db_count - 1) * tf_sec
                    
                    # If there's a gap in the timeline (actual span > expected span), fetch the full limit again to patch it
                    if span > expected_span + tf_sec:
                        is_full_fetch = True
                        has_timeline_gap = True
                        missed_candles = limit
                    elif diff > 0:
                        calc_missed = int((diff // tf_sec) + 2)
                        missed_candles = max(10, min(calc_missed, limit))

                # Avoid repeated full-history pagination storms when requested limit exceeds asset listing history
                if is_full_fetch and not has_timeline_gap and db_count > 0:
                    exhausted_at = self._full_history_exhausted.get((db_symbol, timeframe), 0.0)
                    if (time.time() - exhausted_at) < 21600.0:
                        is_full_fetch = False

                # Step 2: Fetch data via CCXT outside any DB session
                target_limit_ohlcv = max(limit, 300) if is_full_fetch else missed_candles
                funding_exhausted_at = self._funding_history_exhausted.get(funding_symbol, 0.0)
                if is_full_fetch and (time.time() - funding_exhausted_at) >= 21600.0:
                    target_limit_funding = min(max(limit * 3, 300), 2400)
                else:
                    target_limit_funding = max(missed_candles * 3, 30)

                def fetch_paginated(fetch_func, target_symbol, target_limit, is_ohlcv=True):
                    collected = []
                    max_per_req = 100 if not is_ohlcv else 300
                    while len(collected) < target_limit:
                        this_limit = min(target_limit - len(collected), max_per_req)
                        params = {}
                        if collected:
                            oldest_ts = collected[0][0] if is_ohlcv else collected[0]['timestamp']
                            params = {'after': oldest_ts}
                        try:
                            if is_ohlcv:
                                batch = fetch_func(target_symbol, timeframe=timeframe, limit=this_limit, params=params)
                            else:
                                batch = fetch_func(target_symbol, limit=this_limit, params=params)
                            
                            # Fallback for OKX OHLCV when regular candles (1440 limit) run dry
                            if not batch and is_ohlcv and collected:
                                try:
                                    okx_bar = timeframe.upper()
                                    res_hist = self.exchange.publicGetMarketHistoryCandles({
                                        'instId': swap_symbol,
                                        'bar': okx_bar,
                                        'after': str(collected[0][0]),
                                        'limit': str(min(this_limit, 100))
                                    })
                                    raw_hist = res_hist.get('data', [])
                                    if raw_hist:
                                        market = self.exchange.market(target_symbol) if target_symbol in self.exchange.markets else None
                                        batch = self.exchange.parse_ohlcvs(raw_hist, market, timeframe)
                                except Exception:
                                    pass
                            
                            if not batch: break
                            collected = batch + collected
                            if len(batch) < 2 or len(collected) >= target_limit: break
                            time.sleep(0.05)
                        except Exception as e:
                            # Fallback attempt on error
                            if is_ohlcv and collected:
                                try:
                                    okx_bar = timeframe.upper()
                                    res_hist = self.exchange.publicGetMarketHistoryCandles({
                                        'instId': swap_symbol,
                                        'bar': okx_bar,
                                        'after': str(collected[0][0]),
                                        'limit': str(min(this_limit, 100))
                                    })
                                    raw_hist = res_hist.get('data', [])
                                    if raw_hist:
                                        market = self.exchange.market(target_symbol) if target_symbol in self.exchange.markets else None
                                        batch = self.exchange.parse_ohlcvs(raw_hist, market, timeframe)
                                        if batch:
                                            collected = batch + collected
                                            if len(collected) >= target_limit: break
                                            continue
                                except Exception:
                                    pass
                            print(f"Pagination error for {target_symbol}: {e}")
                            break
                    return collected[-target_limit:]

                ohlcv_batch = None
                ohlcv_err = None
                funding_batch = None
                funding_err = None

                if (not ohlcv_fresh) and (not funding_fresh):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                        f_ohlcv = executor.submit(fetch_paginated, self.exchange.fetch_ohlcv, ccxt_symbol, target_limit_ohlcv, True)
                        f_funding = executor.submit(fetch_paginated, self.exchange.fetch_funding_rate_history, ccxt_symbol, target_limit_funding, False)
                        try:
                            ohlcv_batch = f_ohlcv.result()
                        except Exception as e:
                            ohlcv_err = e
                        try:
                            funding_batch = f_funding.result()
                        except Exception as e:
                            funding_err = e
                elif not ohlcv_fresh:
                    try:
                        ohlcv_batch = fetch_paginated(self.exchange.fetch_ohlcv, ccxt_symbol, target_limit_ohlcv, is_ohlcv=True)
                    except Exception as e:
                        ohlcv_err = e
                elif not funding_fresh:
                    try:
                        funding_batch = fetch_paginated(self.exchange.fetch_funding_rate_history, ccxt_symbol, target_limit_funding, is_ohlcv=False)
                    except Exception as e:
                        funding_err = e

                if not ohlcv_fresh:
                    if ohlcv_err is not None:
                        print(f"Error fetching OHLCV for {ccxt_symbol}: {ohlcv_err}")
                    else:
                        ohlcv_batch = ohlcv_batch or []
                        if is_full_fetch and len(ohlcv_batch) < target_limit_ohlcv:
                            self._full_history_exhausted[(db_symbol, timeframe)] = time.time()
                        if ohlcv_batch:
                            self._mark_synced(ohlcv_sync_key, limit, ohlcv_ttl)
                            records = []
                            for x in ohlcv_batch:
                                records.append({
                                    'timestamp': self._ms_to_dt(x[0]),
                                    'exchange': 'okx',
                                    'symbol': db_symbol,
                                    'timeframe': timeframe,
                                    'open': x[1], 'high': x[2], 'low': x[3], 'close': x[4], 'volume': x[5]
                                })
                            with SessionLocal() as session:
                                crud.upsert_market_data(session, records)

                if not funding_fresh:
                    if funding_err is not None:
                        print(f"Error fetching Funding for {funding_symbol}: {funding_err}")
                    else:
                        funding_batch = funding_batch or []
                        if is_full_fetch and len(funding_batch) < target_limit_funding:
                            self._funding_history_exhausted[funding_symbol] = time.time()
                        if funding_batch:
                            self._mark_synced(funding_sync_key, limit, funding_ttl)
                            f_records = []
                            for x in funding_batch:
                                f_records.append({
                                    'timestamp': self._ms_to_dt(x['timestamp']),
                                    'exchange': 'okx',
                                    'symbol': funding_symbol,
                                    'funding_rate': x['fundingRate']
                                })
                            with SessionLocal() as session:
                                crud.upsert_funding_rates(session, f_records)

        # Step 3: Read final series in a short-lived DB session
        with SessionLocal() as db:
            final_ohlcv = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=timeframe,
                columns=("timestamp", "open", "high", "low", "close", "volume"),
                exchange="okx",
                limit=limit,
                require_ohlcv=True,
            )
            price_data = [
                {
                    "time": self._dt_to_sec(ts),
                    "open": o, "high": h, "low": l, "close": c, "volume": v
                }
                for ts, o, h, l, c, v in final_ohlcv if o is not None
            ]
            latest_funding_records = []
            if price_data:
                latest_funding = crud.get_funding_rate_columns(
                    db, symbol=funding_symbol, exchange="okx", limit=limit * 3
                )
                latest_funding_records = [
                    {"timestamp": self._dt_to_sec(ts) * 1000, "fundingRate": fr}
                    for ts, fr in latest_funding
                ]

        funding_data = []
        funding_settlements = []
        if latest_funding_records:
            seen_ft = {}
            for rec in latest_funding_records:
                ft_sec = int(rec['timestamp'] / 1000)
                if rec['fundingRate'] is not None:
                    seen_ft[ft_sec] = float(rec['fundingRate'])
            funding_settlements = [
                {"time": ft, "funding_rate": seen_ft[ft]}
                for ft in sorted(seen_ft.keys())
            ]

        if price_data and latest_funding_records:
            df_price_times = pd.DataFrame([x['time'] * 1000 for x in price_data], columns=['timestamp']).sort_values('timestamp')
            df_funding = pd.DataFrame(latest_funding_records).sort_values('timestamp')

            merged = pd.merge_asof(
                df_price_times, 
                df_funding[['timestamp', 'fundingRate']], 
                on='timestamp', 
                direction='backward'
            )
            ts_arr = merged['timestamp'].to_numpy()
            fr_arr = merged['fundingRate'].to_numpy(dtype=float)
            funding_data = [
                {"time": int(ts / 1000), "value": (None if math.isnan(fr) else float(fr) * 100.0)}
                for ts, fr in zip(ts_arr, fr_arr)
            ]

        return {"price": price_data, "funding": funding_data, "funding_settlements": funding_settlements}

    def fetch_taker_volume(self, symbol: str, period: str = '5m', limit: int = 100) -> list:
        ccy = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
        binance_symbol = f"{ccy}USDT"
        db_symbol = symbol 
        
        p_lower = period.lower()
        period_seconds = 300
        if 'm' in p_lower: period_seconds = int(p_lower.replace('m', '')) * 60
        elif 'h' in p_lower: period_seconds = int(p_lower.replace('h', '')) * 3600
        elif 'd' in p_lower: period_seconds = 86400

        tf_ratio = max(1, period_seconds // 3600) if p_lower in ['2h', '4h', '6h', '8h', '12h'] else 1
        query_limit = limit * tf_ratio

        sync_key = ("taker", db_symbol, p_lower)
        sync_ttl = self._derivative_sync_ttl(p_lower)

        with self._get_sync_lock(sync_key):
            if not self._is_sync_fresh(sync_key, query_limit, sync_ttl):
                # Step 1: Check cache gap in a short-lived DB session
                with SessionLocal() as db:
                    db_count, first_dt, latest_dt = crud.get_market_data_stats(
                        db,
                        symbol=db_symbol,
                        timeframe=p_lower,
                        exchange="binance",
                        limit=query_limit,
                        require_column="taker_buy_vol",
                    )

                is_full_fetch = db_count < query_limit
                has_timeline_gap = False
                missed_candles = 20 * tf_ratio
                if db_count > 0 and first_dt is not None and latest_dt is not None:
                    latest_ts = self._dt_to_float_sec(latest_dt)
                    first_ts = self._dt_to_float_sec(first_dt)
                    now_ts = time.time()
                    
                    raw_step_sec = 3600 if p_lower in ['1h', '2h', '4h', '6h', '8h', '12h'] else period_seconds
                    diff = now_ts - latest_ts
                    span = latest_ts - first_ts
                    expected_span = (db_count - 1) * raw_step_sec
                    
                    if span > expected_span + raw_step_sec:
                        is_full_fetch = True
                        has_timeline_gap = True
                        missed_candles = max(query_limit, 100 * tf_ratio)
                    elif diff > 0:
                        calc_missed = int((diff // raw_step_sec) + 2)
                        missed_candles = max(20 * tf_ratio, min(calc_missed, query_limit))

                if is_full_fetch and not has_timeline_gap and db_count > 0:
                    exhausted_at = self._history_exhausted.get(sync_key, 0.0)
                    if (time.time() - exhausted_at) < 21600.0:
                        is_full_fetch = False

                limit_to_fetch = max(query_limit, 100 * tf_ratio) if is_full_fetch else missed_candles

                # Step 2: Fetch data via Binance outside any DB session
                def fetch_binance():
                    binance_period = '5m'
                    if p_lower in ['1h', '2h', '4h', '6h', '8h', '12h']: binance_period = '1h'
                    elif p_lower in ['1d', '2d', '3d', '1w', '1m']: binance_period = '1d'
                    
                    max_pages = min((limit_to_fetch + 499) // 500, 10)
                    end_ts = None
                    records = []
                    had_error = False
                    for page in range(max_pages):
                        params = {'symbol': binance_symbol, 'period': binance_period, 'limit': min(limit_to_fetch, 500)}
                        if end_ts is not None: params['endTime'] = int(end_ts)
                        try:
                            res = self.binance.fapidataGetTakerlongshortratio(params)
                            if not isinstance(res, list) or not res: break
                            for item in res:
                                records.append({
                                    'timestamp': self._ms_to_dt(int(item['timestamp'])),
                                    'exchange': 'binance',
                                    'symbol': db_symbol,
                                    'timeframe': p_lower,
                                    'taker_sell_vol': float(item['sellVol']),
                                    'taker_buy_vol': float(item['buyVol'])
                                })
                            earliest_ts = min(int(item['timestamp']) for item in res)
                            if end_ts is not None and earliest_ts >= end_ts: break
                            end_ts = earliest_ts - 1
                            if len(res) < 500: break
                        except Exception as e:
                            had_error = True
                            print(f"Error fetching data: {e}")
                            break
                    
                    if is_full_fetch and not had_error and len(records) < limit_to_fetch:
                        self._history_exhausted[sync_key] = time.time()

                    if records:
                        with SessionLocal() as session:
                            crud.upsert_market_data(session, records)

                    if (not had_error) or len(records) > 0:
                        self._mark_synced(sync_key, query_limit, sync_ttl)

                fetch_binance()

        # Step 3: Read final series in a short-lived DB session
        with SessionLocal() as db:
            bin_data = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=p_lower,
                columns=("timestamp", "taker_sell_vol", "taker_buy_vol"),
                exchange="binance",
                limit=query_limit,
                require_column="taker_buy_vol",
            )
            raw_bin_records = [
                {"time": self._dt_to_sec(ts), "sell_vol": sell_v or 0, "buy_vol": buy_v or 0}
                for ts, sell_v, buy_v in bin_data
            ]

        df_bin = pd.DataFrame(raw_bin_records)
        merged = df_bin
        if merged.empty:
            logger.warning(f"No Binance taker_volume data available for {db_symbol} ({p_lower}); CVD will degrade.")
            return []

        merged['rounded_time'] = (merged['time'] // period_seconds) * period_seconds
        agg_df = merged.groupby('rounded_time').agg({'sell_vol': 'sum', 'buy_vol': 'sum'}).reset_index()
        agg_df = agg_df.rename(columns={'rounded_time': 'time'}).sort_values('time')
        return agg_df.to_dict('records')[-limit:]

    def get_exchange_breakdown(self, symbol: str, current_price: Optional[float] = None) -> Dict[str, float]:
        """
        Lightweight live dual-exchange open interest breakdown (USD value).
        Cached in-memory for 60 seconds per symbol.
        """
        now = time.time()
        cached = self._breakdown_cache.get(symbol)
        if cached and (now - cached.get('ts', 0) < 60):
            return cached['data']

        ccy = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
        binance_symbol = f"{ccy}/USDT:USDT"
        okx_symbol = f"{ccy}-USDT-SWAP"

        # 1. Fetch Binance Live OI
        binance_usd = 0.0
        try:
            b_res = self.binance.fetch_open_interest(binance_symbol)
            if b_res.get('openInterestValue'):
                binance_usd = float(b_res['openInterestValue'])
            elif isinstance(b_res.get('info'), dict) and b_res['info'].get('sumOpenInterestValue'):
                binance_usd = float(b_res['info']['sumOpenInterestValue'])
            else:
                amount = float(b_res.get('openInterestAmount') or (b_res.get('info') or {}).get('openInterest') or 0.0)
                if amount > 0:
                    if not current_price or current_price <= 0:
                        try:
                            ticker = self.binance.fetch_ticker(binance_symbol)
                            current_price = float((ticker or {}).get('last', 0))
                        except Exception:
                            pass
                    if current_price and current_price > 0:
                        binance_usd = amount * current_price
        except Exception:
            pass

        # 2. Fetch OKX Live OI
        okx_usd = 0.0
        try:
            o_res = self.okx.fetch_open_interest(okx_symbol)
            info = o_res.get('info', {}) if isinstance(o_res.get('info'), dict) else {}
            if info.get('oiUsd'):
                okx_usd = float(info['oiUsd'])
            elif o_res.get('openInterestValue'):
                okx_usd = float(o_res['openInterestValue'])
            else:
                oi_ccy = float(info.get('oiCcy') or 0.0)
                if oi_ccy > 0:
                    if not current_price or current_price <= 0:
                        try:
                            ticker = self.okx.fetch_ticker(okx_symbol)
                            current_price = float((ticker or {}).get('last', 0))
                        except Exception:
                            pass
                    if current_price and current_price > 0:
                        okx_usd = oi_ccy * current_price
                else:
                    amount = float(o_res.get('openInterestAmount') or 0.0)
                    if amount > 0 and current_price and current_price > 0:
                        okx_usd = amount * current_price
        except Exception:
            okx_usd = 0.0

        # Fallback to latest valid values from historical series if live fetch returned 0
        if binance_usd == 0 and symbol in self._latest_valid_oi:
            binance_usd = self._latest_valid_oi[symbol].get('binance', 0.0)
        if okx_usd == 0 and symbol in self._latest_valid_oi:
            okx_usd = self._latest_valid_oi[symbol].get('okx', 0.0)

        total_usd = binance_usd + okx_usd
        breakdown = {
            "binance": binance_usd,
            "okx": okx_usd,
            "total": total_usd
        }

        if total_usd > 0:
            self._breakdown_cache[symbol] = {
                'ts': now,
                'data': breakdown
            }
            self._latest_valid_oi[symbol] = breakdown
            self.latest_oi_breakdown = breakdown

        return breakdown

    def fetch_open_interest(self, symbol: str, limit: int = 90, timeframe: str = '1h') -> list:
        ccy = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
        binance_symbol = f"{ccy}/USDT:USDT"
        okx_symbol = f"{symbol.split('/')[0]}-USDT-SWAP" if '/' in symbol else f"{symbol.split('-')[0]}-USDT-SWAP"
        db_symbol = symbol 
        
        p_lower = timeframe.lower()
        period_seconds = 3600
        if 'm' in p_lower: period_seconds = int(p_lower.replace('m', '')) * 60
        elif 'h' in p_lower: period_seconds = int(p_lower.replace('h', '')) * 3600
        elif 'd' in p_lower: period_seconds = 86400
        
        tf_ratio = max(1, period_seconds // 3600) if p_lower in ['2h', '4h', '6h', '8h', '12h'] else 1
        query_limit = limit * tf_ratio

        sync_key = ("oi", db_symbol, p_lower)
        sync_ttl = self._derivative_sync_ttl(p_lower)

        with self._get_sync_lock(sync_key):
            if not self._is_sync_fresh(sync_key, query_limit, sync_ttl):
                # Step 1: Check cache gap in a short-lived DB session
                with SessionLocal() as db:
                    db_count, first_dt, latest_dt = crud.get_market_data_stats(
                        db,
                        symbol=db_symbol,
                        timeframe=p_lower,
                        exchange="okx",
                        limit=query_limit,
                        require_column="open_interest",
                    )

                is_full_fetch = db_count < query_limit
                has_timeline_gap = False
                missed_candles = 20 * tf_ratio
                if db_count > 0 and first_dt is not None and latest_dt is not None:
                    latest_ts = self._dt_to_float_sec(latest_dt)
                    first_ts = self._dt_to_float_sec(first_dt)
                    now_ts = time.time()
                    
                    tf_sec = period_seconds
                    diff = now_ts - latest_ts
                    span = latest_ts - first_ts
                    expected_span = (db_count - 1) * tf_sec
                    
                    if span > expected_span + tf_sec:
                        is_full_fetch = True
                        has_timeline_gap = True
                        missed_candles = max(query_limit, 100 * tf_ratio)
                    elif diff > 0:
                        calc_missed = int((diff // tf_sec) + 2)
                        missed_candles = max(20 * tf_ratio, min(calc_missed, query_limit))

                if is_full_fetch and not has_timeline_gap and db_count > 0:
                    exhausted_at = self._history_exhausted.get(sync_key, 0.0)
                    if (time.time() - exhausted_at) < 21600.0:
                        is_full_fetch = False

                limit_to_fetch = max(query_limit, 90 * tf_ratio) if is_full_fetch else missed_candles

                # Step 2: Fetch data via OKX and Binance concurrently outside any DB session
                def fetch_okx():
                    okx_tf = '5m'
                    if p_lower in ['1h', '2h', '4h', '6h', '8h', '12h']: okx_tf = '1H'
                    elif p_lower in ['1d', '2d', '3d', '1w', '1m']: okx_tf = '1D'
                    
                    adjusted_limit = limit_to_fetch * tf_ratio
                    per_page = 100
                    max_pages = min((adjusted_limit + per_page - 1) // per_page, 10)
                    since = None
                    records = []
                    exhausted = False
                    had_error = False
                    for page in range(max_pages):
                        params = {}
                        if since: params['until'] = since
                        try:
                            res = self.okx.fetch_open_interest_history(okx_symbol, okx_tf, limit=min(adjusted_limit, per_page), params=params)
                            if not res:
                                exhausted = True
                                break
                            for item in res:
                                ts = int(item['timestamp'])
                                # Only filter intra-hour bounds for sub-daily timeframes; 1D from OKX is daily at 16:00 UTC
                                if p_lower not in ['1d', '2d', '3d', '1w', '1m'] and period_seconds < 86400:
                                    if (ts // 1000) % period_seconds != 0:
                                        continue # ensure alignment with requested interval bounds
                                
                                val = 0.0
                                if item.get('openInterestValue'):
                                    val = float(item['openInterestValue'])
                                elif isinstance(item.get('info'), dict) and item['info'].get('oiUsd'):
                                    val = float(item['info']['oiUsd'])
                                elif isinstance(item.get('info'), list) and len(item['info']) >= 2:
                                    val = float(item['info'][1])
                                elif item.get('openInterest'):
                                    val = float(item['openInterest'])
                                
                                records.append({
                                    'timestamp': self._ms_to_dt(ts),
                                    'exchange': 'okx',
                                    'symbol': db_symbol,
                                    'timeframe': p_lower,
                                    'open_interest': val
                                })
                            earliest_ts = min(item['timestamp'] for item in res)
                            if since and earliest_ts >= since:
                                exhausted = True
                                break
                            since = earliest_ts - 1
                            if len(res) < per_page:
                                exhausted = True
                                break
                            if page < max_pages - 1: time.sleep(0.2)
                        except Exception:
                            had_error = True
                            break
                    if not had_error and (len(records) < limit_to_fetch):
                        exhausted = True
                    return records, exhausted, had_error

                def fetch_binance():
                    per_page = 500
                    max_pages = min((limit_to_fetch + per_page - 1) // per_page, 10)
                    since = None
                    records = []
                    had_error = False
                    binance_tf = p_lower if p_lower in ['5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d'] else '1h'
                    for page in range(max_pages):
                        params = {}
                        if since: params['endTime'] = since
                        try:
                            res = self.binance.fetch_open_interest_history(binance_symbol, binance_tf, limit=per_page, params=params)
                            if not res: break
                            for item in res:
                                val = float(item.get('openInterestValue') or (item.get('info') or {}).get('sumOpenInterestValue') or item.get('openInterest') or item.get('oi') or 0)
                                records.append({
                                    'timestamp': self._ms_to_dt(item['timestamp']),
                                    'exchange': 'binance',
                                    'symbol': db_symbol,
                                    'timeframe': p_lower,
                                    'open_interest': val
                                })
                            earliest_ts = min(item['timestamp'] for item in res)
                            if since and earliest_ts >= since: break
                            since = earliest_ts - 1
                            if len(res) < per_page: break
                        except Exception:
                            had_error = True
                            break
                    return records, had_error

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    f_okx = executor.submit(fetch_okx)
                    f_bin = executor.submit(fetch_binance)
                    okx_records, okx_exhausted, okx_err = f_okx.result()
                    bin_records, bin_err = f_bin.result()

                if okx_records:
                    with SessionLocal() as session:
                        crud.upsert_market_data(session, okx_records)
                if bin_records:
                    with SessionLocal() as session:
                        crud.upsert_market_data(session, bin_records)

                if is_full_fetch and okx_exhausted and not okx_err:
                    self._history_exhausted[sync_key] = time.time()

                if (not okx_err or not bin_err) or okx_records or bin_records:
                    self._mark_synced(sync_key, query_limit, sync_ttl)

        # Step 3: Read final series in a short-lived DB session
        with SessionLocal() as db:
            okx_data = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=p_lower,
                columns=("timestamp", "open_interest"),
                exchange="okx",
                limit=query_limit,
                require_column="open_interest",
            )
            bin_data = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=p_lower,
                columns=("timestamp", "open_interest"),
                exchange="binance",
                limit=query_limit,
                require_column="open_interest",
            )

            raw_okx_records = [{"time": self._dt_to_sec(ts), "value": oi or 0} for ts, oi in okx_data if oi is not None]
            raw_bin_records = [{"time": self._dt_to_sec(ts), "value": oi or 0} for ts, oi in bin_data if oi is not None]

        # Step 4: In-memory alignment and causal scaling
        df_okx = pd.DataFrame(raw_okx_records)
        df_bin = pd.DataFrame(raw_bin_records)
            
        if not df_bin.empty and not df_okx.empty:
            b_last = float(df_bin.iloc[-1]['value'])
            o_last = float(df_okx.iloc[-1]['value'])
            if b_last > 0 or o_last > 0:
                self._latest_valid_oi[symbol] = {
                    'binance': b_last,
                    'okx': o_last,
                    'total': b_last + o_last
                }
                self.latest_oi_breakdown = self._latest_valid_oi[symbol]

        if df_okx.empty and df_bin.empty:
            return []

        if not df_okx.empty:
            df_okx['rounded_time'] = (df_okx['time'] // period_seconds) * period_seconds
            df_okx = df_okx.groupby('rounded_time')['value'].mean().reset_index().rename(columns={'rounded_time': 'time'})
        if not df_bin.empty:
            df_bin['rounded_time'] = (df_bin['time'] // period_seconds) * period_seconds
            df_bin = df_bin.groupby('rounded_time')['value'].mean().reset_index().rename(columns={'rounded_time': 'time'})

        if df_okx.empty:
            merged = df_bin.rename(columns={'value': 'value_bin'})
            merged['value_okx'] = np.nan
        elif df_bin.empty:
            merged = df_okx.rename(columns={'value': 'value_okx'})
            merged['value_bin'] = np.nan
        else:
            merged = pd.merge(df_okx, df_bin, on='time', how='outer', suffixes=('_okx', '_bin')).sort_values('time')

        merged = merged.reset_index(drop=True)
        merged['value_okx'] = merged['value_okx'].ffill(limit=2)
        merged['value_bin'] = merged['value_bin'].ffill(limit=2)

        # Smooth scaling if one side is missing to prevent cliff jumps
        # Compute causal ratio at overlapping points (ffill past ratio only; never bfill)
        overlap_mask = (merged['value_okx'].notna()) & (merged['value_bin'].notna())
        if overlap_mask.any():
            ratio_to_bin_arr = np.where(
                (merged['value_okx'].notna()) & (merged['value_bin'] > 0),
                (merged['value_okx'] + merged['value_bin']) / merged['value_bin'],
                np.nan
            )
            ratio_to_okx_arr = np.where(
                (merged['value_bin'].notna()) & (merged['value_okx'] > 0),
                (merged['value_okx'] + merged['value_bin']) / merged['value_okx'],
                np.nan
            )
            # Strictly causal forward fill only (never bfill future overlap ratio into earlier single-exchange data)
            ratio_to_bin = pd.Series(ratio_to_bin_arr, index=merged.index).ffill().fillna(1.0)
            ratio_to_okx = pd.Series(ratio_to_okx_arr, index=merged.index).ffill().fillna(1.0)

            v_okx = merged['value_okx'].to_numpy(dtype=float)
            v_bin = merged['value_bin'].to_numpy(dtype=float)
            r_bin = ratio_to_bin.to_numpy(dtype=float)
            r_okx = ratio_to_okx.to_numpy(dtype=float)
            okx_ok = ~np.isnan(v_okx)
            bin_ok = ~np.isnan(v_bin)
            safe_okx = np.where(okx_ok, v_okx, 0.0)
            safe_bin = np.where(bin_ok, v_bin, 0.0)
            merged['value'] = np.where(
                okx_ok & bin_ok,
                safe_okx + safe_bin,
                np.where(bin_ok, safe_bin * r_bin, np.where(okx_ok, safe_okx * r_okx, 0.0)),
            )
        else:
            merged['value'] = merged['value_okx'].fillna(0) + merged['value_bin'].fillna(0)

        merged = merged.sort_values('time')
        return merged[['time', 'value']].to_dict('records')[-limit:]

    def fetch_order_book_depth(self, symbol: str, limit: int = 400) -> Dict:
        """ Orderbook is live snapshot logic, untouched and un-stored. """
        try:
            base_asset = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
            ob_symbol = symbol if (':' in symbol or '-SWAP' in symbol) else f"{base_asset}/USDT:USDT"
            orderbook = self.exchange.fetch_order_book(ob_symbol, limit=limit)
            return {
                "bids": orderbook['bids'],
                "asks": orderbook['asks'],
                "timestamp": orderbook.get('timestamp', int(time.time() * 1000))
            }
        except Exception:
            return {"bids": [], "asks": [], "timestamp": int(time.time() * 1000)}

    def fetch_long_short_ratio(self, symbol: str, period: str = '5m', limit: int = 100) -> list:
        ccy = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
        binance_symbol = f"{ccy}USDT"
        db_symbol = symbol
        p_lower = period.lower()

        sync_key = ("lsur", db_symbol, p_lower)
        sync_ttl = self._derivative_sync_ttl(p_lower)

        with self._get_sync_lock(sync_key):
            if not self._is_sync_fresh(sync_key, limit, sync_ttl):
                # Step 1: Check cache gap in a short-lived DB session
                with SessionLocal() as db:
                    db_count, first_dt, latest_dt = crud.get_market_data_stats(
                        db,
                        symbol=db_symbol,
                        timeframe=p_lower,
                        exchange="okx",
                        limit=limit,
                        require_column="long_short_ratio",
                    )

                is_full_fetch = db_count < limit
                has_timeline_gap = False
                missed_candles = 20
                if db_count > 0 and first_dt is not None and latest_dt is not None:
                    latest_ts = self._dt_to_float_sec(latest_dt)
                    first_ts = self._dt_to_float_sec(first_dt)
                    now_ts = time.time()
                    
                    tf_sec = 300
                    if 'm' in p_lower: tf_sec = int(p_lower.replace('m', '')) * 60
                    elif 'h' in p_lower: tf_sec = int(p_lower.replace('h', '')) * 3600
                    elif 'd' in p_lower: tf_sec = int(p_lower.replace('d', '')) * 86400
                    
                    diff = now_ts - latest_ts
                    span = latest_ts - first_ts
                    expected_span = (db_count - 1) * tf_sec
                    
                    if span > expected_span + tf_sec:
                        is_full_fetch = True
                        has_timeline_gap = True
                        missed_candles = max(limit, 100)
                    elif diff > 0:
                        calc_missed = int((diff // tf_sec) + 2)
                        missed_candles = max(20, min(calc_missed, limit))

                if is_full_fetch and not has_timeline_gap and db_count > 0:
                    exhausted_at = self._history_exhausted.get(sync_key, 0.0)
                    if (time.time() - exhausted_at) < 21600.0:
                        is_full_fetch = False

                limit_to_fetch = max(limit, 100) if is_full_fetch else missed_candles

                # Step 2: Fetch data via OKX and Binance concurrently outside any DB session
                def fetch_okx():
                    okx_period = '5m'
                    if p_lower in ['1h', '2h', '4h', '6h', '8h', '12h']: okx_period = '1H'
                    elif p_lower in ['1d', '2d', '3d', '1w', '1m']: okx_period = '1D'
                    
                    if not hasattr(self.okx, 'publicGetRubikStatContractsLongShortAccountRatio'):
                        return [], False, False
                    records = []
                    had_error = False
                    req_lim = min(limit_to_fetch, 100)
                    try:
                        res = self.okx.publicGetRubikStatContractsLongShortAccountRatio({'ccy': ccy, 'period': okx_period, 'limit': req_lim})
                        if res.get('code') == '0' and res.get('data'):
                            for item in res['data']:
                                ts, ratio = (item[0], item[1]) if isinstance(item, list) else (item['ts'], item['ratio'])
                                records.append({
                                    'timestamp': self._ms_to_dt(int(ts)),
                                    'exchange': 'okx',
                                    'symbol': db_symbol,
                                    'timeframe': p_lower,
                                    'long_short_ratio': float(ratio)
                                })
                    except Exception:
                        had_error = True
                    exhausted = (not had_error) and (len(records) < req_lim or len(records) < limit_to_fetch)
                    return records, exhausted, had_error

                def fetch_binance():
                    binance_period = '5m'
                    if p_lower in ['1h', '2h', '4h', '6h', '8h', '12h']: binance_period = '1h'
                    elif p_lower in ['1d', '2d', '3d', '1w', '1m']: binance_period = '1d'
                    
                    max_pages = min((limit_to_fetch + 499) // 500, 2)
                    end_ts = None
                    records = []
                    had_error = False
                    for page in range(max_pages):
                        params = {'symbol': binance_symbol, 'period': binance_period, 'limit': min(limit_to_fetch, 500)}
                        if end_ts: params['endTime'] = int(end_ts)
                        try:
                            if hasattr(self.binance, 'fapidataGetGloballongshortaccountratio'):
                                res = self.binance.fapidataGetGloballongshortaccountratio(params)
                            else:
                                res = self.binance.fapidataGetToplongshortaccountratio(params)
                            if not isinstance(res, list) or not res: break
                            for item in res:
                                records.append({
                                    'timestamp': self._ms_to_dt(int(item['timestamp'])),
                                    'exchange': 'binance',
                                    'symbol': db_symbol,
                                    'timeframe': p_lower,
                                    'long_short_ratio': float(item['longShortRatio'])
                                })
                            earliest_ts = min(int(item['timestamp']) for item in res)
                            if end_ts and earliest_ts >= end_ts: break
                            end_ts = earliest_ts - 1
                            if len(res) < 500: break
                        except Exception as e:
                            had_error = True
                            print(f"Error fetching data: {e}")
                            break
                    exhausted = (not had_error) and (len(records) < limit_to_fetch)
                    return records, exhausted, had_error

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                    f_okx = executor.submit(fetch_okx)
                    f_bin = executor.submit(fetch_binance)
                    okx_records, okx_exhausted, okx_err = f_okx.result()
                    bin_records, bin_exhausted, bin_err = f_bin.result()

                if okx_records:
                    with SessionLocal() as session:
                        crud.upsert_market_data(session, okx_records)
                if bin_records:
                    with SessionLocal() as session:
                        crud.upsert_market_data(session, bin_records)

                if is_full_fetch and not okx_err and not bin_err and (okx_exhausted or bin_exhausted):
                    self._history_exhausted[sync_key] = time.time()

                if (not okx_err or not bin_err) or okx_records or bin_records:
                    self._mark_synced(sync_key, limit, sync_ttl)

        # Step 3: Read final series in a short-lived DB session
        with SessionLocal() as db:
            okx_data = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=p_lower,
                columns=("timestamp", "long_short_ratio"),
                exchange="okx",
                limit=limit,
                require_column="long_short_ratio",
            )
            bin_data = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=p_lower,
                columns=("timestamp", "long_short_ratio"),
                exchange="binance",
                limit=limit,
                require_column="long_short_ratio",
            )
            raw_okx_records = [{"time": self._dt_to_sec(ts), "value": lsr or 0} for ts, lsr in okx_data if lsr is not None]
            raw_bin_records = [{"time": self._dt_to_sec(ts), "value": lsr or 0} for ts, lsr in bin_data if lsr is not None]

        # Step 4: In-memory alignment and causal overlap ratio scaling
        df_okx = pd.DataFrame(raw_okx_records)
        df_bin = pd.DataFrame(raw_bin_records)
            
        if df_okx.empty and df_bin.empty:
            return []

        period_seconds = 300
        if 'm' in p_lower: period_seconds = int(p_lower.replace('m', '')) * 60
        elif 'h' in p_lower: period_seconds = int(p_lower.replace('h', '')) * 3600
        elif 'd' in p_lower: period_seconds = 86400

        if not df_okx.empty:
            df_okx['rounded_time'] = (df_okx['time'] // period_seconds) * period_seconds
            df_okx = df_okx.groupby('rounded_time')['value'].mean().reset_index().rename(columns={'rounded_time': 'time'})
        if not df_bin.empty:
            df_bin['rounded_time'] = (df_bin['time'] // period_seconds) * period_seconds
            df_bin = df_bin.groupby('rounded_time')['value'].mean().reset_index().rename(columns={'rounded_time': 'time'})

        if df_okx.empty:
            df_bin = df_bin.sort_values('time')
            return df_bin[['time', 'value']].to_dict('records')[-limit:]
        elif df_bin.empty:
            df_okx = df_okx.sort_values('time')
            return df_okx[['time', 'value']].to_dict('records')[-limit:]

        merged = pd.merge(df_okx, df_bin, on='time', how='outer', suffixes=('_okx', '_bin')).sort_values('time')
        merged = merged.reset_index(drop=True)

        overlap_mask = (merged['value_okx'].notna()) & (merged['value_bin'].notna())
        if overlap_mask.any():
            # Smooth scaling across exchange boundaries using causal overlap ratio
            ratio_to_bin_arr = np.where(
                (merged['value_okx'].notna()) & (merged['value_bin'] > 0),
                ((merged['value_okx'] + merged['value_bin']) / 2.0) / merged['value_bin'],
                np.nan
            )
            ratio_to_okx_arr = np.where(
                (merged['value_bin'].notna()) & (merged['value_okx'] > 0),
                ((merged['value_okx'] + merged['value_bin']) / 2.0) / merged['value_okx'],
                np.nan
            )
            # Strictly causal forward fill only (never bfill future overlap ratio into earlier single-exchange data)
            ratio_to_bin = pd.Series(ratio_to_bin_arr, index=merged.index).ffill().fillna(1.0)
            ratio_to_okx = pd.Series(ratio_to_okx_arr, index=merged.index).ffill().fillna(1.0)

            v_okx = merged['value_okx'].to_numpy(dtype=float)
            v_bin = merged['value_bin'].to_numpy(dtype=float)
            r_bin = ratio_to_bin.to_numpy(dtype=float)
            r_okx = ratio_to_okx.to_numpy(dtype=float)
            okx_ok = ~np.isnan(v_okx)
            bin_ok = ~np.isnan(v_bin)
            safe_okx = np.where(okx_ok, v_okx, 0.0)
            safe_bin = np.where(bin_ok, v_bin, 0.0)
            merged['value'] = np.where(
                okx_ok & bin_ok,
                (safe_okx + safe_bin) / 2.0,
                np.where(bin_ok, safe_bin * r_bin, np.where(okx_ok, safe_okx * r_okx, 1.0)),
            )
        else:
            merged['value'] = merged['value_okx'].fillna(merged['value_bin']).fillna(1.0)

        merged = merged.sort_values('time')
        return merged[['time', 'value']].to_dict('records')[-limit:]

    def fetch_top_trader_position_ratio(self, symbol: str, period: str = '1h', limit: int = 100) -> list:
        """
        Fetches Binance Top 20% Trader Position-Weighted Long/Short Ratio.
        Stored exclusively under exchange='binance' because OKX's top trader position ratio
        measures average margin usage ratio (~0.90), which is mathematically incompatible with
        Binance's long/short notional position ratio (~1.83).
        """
        ccy = symbol.split('/')[0] if '/' in symbol else symbol.split('-')[0]
        binance_symbol = f"{ccy}USDT"
        db_symbol = symbol
        p_lower = period.lower()

        binance_period = '1h'
        if p_lower in ['1m', '3m', '5m', '15m']:
            binance_period = '5m'
        elif p_lower in ['30m', '1h', '2h', '4h', '6h', '8h', '12h']:
            binance_period = '1h'
        elif p_lower in ['1d', '2d', '3d', '1w', '1m']:
            binance_period = '1d'

        period_seconds = 3600
        if 'm' in p_lower:
            period_seconds = int(p_lower.replace('m', '')) * 60
        elif 'h' in p_lower:
            period_seconds = int(p_lower.replace('h', '')) * 3600
        elif 'd' in p_lower:
            period_seconds = 86400

        raw_step_sec = 300 if binance_period == '5m' else (3600 if binance_period == '1h' else 86400)
        tf_ratio = max(1, period_seconds // raw_step_sec) if period_seconds > raw_step_sec else 1
        query_limit = limit * tf_ratio

        sync_key = ("top_ls", db_symbol, p_lower)
        sync_ttl = self._derivative_sync_ttl(p_lower)

        with self._get_sync_lock(sync_key):
            if not self._is_sync_fresh(sync_key, query_limit, sync_ttl):
                # Step 1: Check cache gap in a short-lived DB session
                with SessionLocal() as db:
                    db_count, _, latest_dt = crud.get_market_data_stats(
                        db,
                        symbol=db_symbol,
                        timeframe=p_lower,
                        exchange="binance",
                        limit=query_limit,
                        require_column="top_ls_position_ratio",
                    )

                min_backfill_count = 25 if binance_period == '1d' else min(query_limit, 500)
                now_ts = time.time()
                is_full_fetch = (db_count == 0) or (db_count < min_backfill_count)
                if is_full_fetch and db_count > 0:
                    exhausted_at = self._history_exhausted.get(sync_key, 0.0)
                    if (now_ts - exhausted_at) < 21600.0:
                        is_full_fetch = False

                if is_full_fetch:
                    limit_to_fetch = min(max(query_limit, 500), 1000)
                else:
                    diff = (now_ts - self._dt_to_float_sec(latest_dt)) if (db_count > 0 and latest_dt is not None) else 0.0
                    if db_count == 0 or diff < raw_step_sec * 3:
                        limit_to_fetch = 20
                    else:
                        calc_missed = int((diff // raw_step_sec) + 2)
                        limit_to_fetch = max(20, min(calc_missed, min(query_limit, 1000)))

                # Step 2: Fetch from Binance outside any DB session
                def fetch_binance():
                    if not hasattr(self.binance, 'fapidataGetToplongshortpositionratio'):
                        self._mark_synced(sync_key, query_limit, sync_ttl)
                        return
                    max_pages = min((limit_to_fetch + 499) // 500, 2)
                    end_ts = None
                    records = []
                    had_error = False
                    for _ in range(max_pages):
                        params = {
                            'symbol': binance_symbol,
                            'period': binance_period,
                            'limit': min(limit_to_fetch, 500),
                        }
                        if end_ts is not None:
                            params['endTime'] = int(end_ts)
                        try:
                            res = self.binance.fapidataGetToplongshortpositionratio(params)
                            if not isinstance(res, list) or not res:
                                break
                            for item in res:
                                val = item.get('longShortRatio')
                                if val is None:
                                    continue
                                records.append({
                                    'timestamp': self._ms_to_dt(int(item['timestamp'])),
                                    'exchange': 'binance',
                                    'symbol': db_symbol,
                                    'timeframe': p_lower,
                                    'top_ls_position_ratio': float(val),
                                })
                            earliest_ts = min(int(item['timestamp']) for item in res)
                            if end_ts is not None and earliest_ts >= end_ts:
                                break
                            end_ts = earliest_ts - 1
                            if len(res) < 500:
                                break
                        except Exception as e:
                            had_error = True
                            print(f"Error fetching top trader position ratio ({binance_symbol}): {e}")
                            break

                    if is_full_fetch and not had_error and len(records) < limit_to_fetch:
                        self._history_exhausted[sync_key] = time.time()

                    if records:
                        with SessionLocal() as session:
                            crud.upsert_market_data(session, records)

                    if (not had_error) or len(records) > 0:
                        self._mark_synced(sync_key, query_limit, sync_ttl)

                fetch_binance()

        # Step 3: Read final series in a short-lived DB session
        with SessionLocal() as db:
            bin_data = crud.get_market_data_columns(
                db,
                symbol=db_symbol,
                timeframe=p_lower,
                columns=("timestamp", "top_ls_position_ratio"),
                exchange="binance",
                limit=query_limit,
                require_column="top_ls_position_ratio",
            )
            raw_records = [
                {
                    "time": self._dt_to_sec(ts),
                    "value": val,
                }
                for ts, val in bin_data
                if val is not None
            ]

        if not raw_records:
            return []

        df = pd.DataFrame(raw_records)
        df['rounded_time'] = (df['time'] // period_seconds) * period_seconds
        df = df.groupby('rounded_time')['value'].mean().reset_index().rename(columns={'rounded_time': 'time'}).sort_values('time')
        return df[['time', 'value']].to_dict('records')[-limit:]

    def fetch_history(self, symbol: str, start_time: int, end_time: int, timeframe: str = '1h') -> List[Dict]:
        """ History Endpoint explicitly requested via Backend Backtest logic untouched. """
        all_ohlcv = []
        current_since = start_time
        
        # Make sure Backtester also uses Swap markets for continuity
        swap_symbol = f"{symbol.split('/')[0]}-USDT-SWAP" if '/' in symbol else f"{symbol.split('-')[0]}-USDT-SWAP"
        
        while current_since < end_time:
            try:
                batch = self.exchange.fetch_ohlcv(swap_symbol, timeframe, since=current_since, limit=100)
                if not batch: break
                all_ohlcv.extend(batch)
                last_ts = batch[-1][0]
                if last_ts >= end_time: break
                current_since = last_ts + 1
                time.sleep(self.exchange.rateLimit / 1000)
            except Exception as e: print(f"Error fetching data: {e}"); break
                
        return [
            {"time": int(x[0] / 1000), "open": x[1], "high": x[2], "low": x[3], "close": x[4], "volume": x[5]}
            for x in all_ohlcv if start_time <= x[0] <= end_time
        ]
