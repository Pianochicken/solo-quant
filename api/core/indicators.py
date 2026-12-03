import bisect
import logging
import math
import pandas as pd
import numpy as np
from typing import List, Dict, Optional

logger = logging.getLogger(__name__)

class IndicatorEngine:
    """Processes raw market data into quantitative trading indicators."""

    @staticmethod
    def _get_price_precision(price: float, symbol: Optional[str] = None) -> int:
        if symbol:
            s = symbol.upper()
            if 'CC/USDT' in s or 'CC-USDT' in s:
                return 5

        p = abs(float(price)) if price is not None else 0.0
        if p <= 0:
            return 2
        if p < 0.001:
            return 7
        if p < 0.1:
            return 5
        if p < 1:
            return 4
        if p < 10:
            return 3
        return 2
    
    @staticmethod
    def calculate_lsur_z_score(lsur_history: List[Dict], window: int = 90, min_periods: Optional[int] = None) -> float:
        """
        Calculates the Z-Score of the latest Long/Short Ratio.
        Z = (Current - Mean) / StdDev
        window: data points to consider for mean/std (default 90 periods).
        min_periods: minimum non-null observations required (defaults to window).
        """
        effective_min = min_periods if min_periods is not None else window
        if not lsur_history or len(lsur_history) < effective_min:
            return 0.0
            
        # Convert to Series
        values = [item['value'] for item in lsur_history]
        series = pd.Series(values)
        
        # Calculate Rolling Stats
        rolling_mean = series.rolling(window=window, min_periods=effective_min).mean()
        rolling_std = series.rolling(window=window, min_periods=effective_min).std()
        
        current_val = values[-1]
        mean_val = rolling_mean.iloc[-1]
        std_val = rolling_std.iloc[-1]
        
        if pd.isna(mean_val) or pd.isna(std_val) or std_val == 0:
            return 0.0
            
        z_score = (current_val - mean_val) / std_val
        z_float = float(z_score)
        return z_float if math.isfinite(z_float) else 0.0

    @staticmethod
    def calculate_lsur_z_score_history(lsur_history: List[Dict], window: int = 90) -> List[Dict]:
        """
        Computes the FULL rolling Z-Score history for Long/Short Ratio.
        Returns: [{ time, value (z-score), signal ('bullish'|'bearish'|null) }]
        
        Signals:
          - Z > 2.0  → 'bearish' (Overcrowded Longs → likely squeeze down)
          - Z < -2.0 → 'bullish' (Overcrowded Shorts → likely squeeze up)
        """
        min_periods = min(14, window)
        if not lsur_history or len(lsur_history) < min_periods:
            return []
        
        times = [item['time'] for item in lsur_history]
        values = [item['value'] for item in lsur_history]
        series = pd.Series(values)
        
        rolling_mean = series.rolling(window=window, min_periods=min_periods).mean()
        rolling_std = series.rolling(window=window, min_periods=min_periods).std()
        means = rolling_mean.to_numpy(dtype=float)
        stds = rolling_std.to_numpy(dtype=float)

        results = []
        for t, val, mean_val, std_val in zip(times, values, means, stds):
            if math.isnan(mean_val) or math.isnan(std_val) or std_val == 0:
                continue

            z = (val - mean_val) / std_val

            signal = None
            if z >= 2.0:
                signal = 'bearish'   # Too many longs → potential drop
            elif z <= -2.0:
                signal = 'bullish'   # Too many shorts → potential squeeze up

            results.append({
                "time": t,
                "value": round(float(z), 2),
                "signal": signal
            })

        return results

    @staticmethod
    def calculate_liquidity_density(orderbook: Dict, current_price: float, range_percent: float = 0.05) -> Dict:
        """
        Aggregates Order Book depth to find 'Liquidity Walls'.
        Returns specific price levels with high volume density within +/- range_percent.
        """
        bids = orderbook.get('bids', [])
        asks = orderbook.get('asks', [])
        
        # Filter within range
        lower_bound = current_price * (1 - range_percent)
        upper_bound = current_price * (1 + range_percent)
        
        relevant_bids = [b for b in bids if b[0] >= lower_bound]
        relevant_asks = [a for a in asks if a[0] <= upper_bound]
        
        # Find major walls (Simple logic: Top 5 by volume)
        # Bids: [Price, Amount]
        sorted_bids = sorted(relevant_bids, key=lambda x: x[1], reverse=True)[:5]
        sorted_asks = sorted(relevant_asks, key=lambda x: x[1], reverse=True)[:5]
        
        return {
            "bid_walls": [{"price": b[0], "volume": b[1]} for b in sorted_bids],
            "ask_walls": [{"price": a[0], "volume": a[1]} for a in sorted_asks]
        }
        
    @staticmethod
    def calculate_cvd_history(taker_volume: List[Dict]) -> List[Dict]:
        """
        Calculates Cumulative Volume Delta (CVD) history.
        Delta = Buy Vol - Sell Vol.
        CVD = Cumulative Sum of Delta.
        """
        if not taker_volume:
            return []
            
        # Ensure sorting by time
        sorted_vol = sorted(taker_volume, key=lambda x: x['time'])
        
        cvd_history = []
        cumulative_delta = 0.0
        
        for item in sorted_vol:
            delta = item['buy_vol'] - item['sell_vol']
            cumulative_delta += delta
            
            cvd_history.append({
                "time": item['time'],
                "value": cumulative_delta
            })
            
        return cvd_history

    @staticmethod
    def calculate_oi_percentile(daily_oi: List[Dict]) -> float:
        """
        Calculate where the current OI sits relative to its historical range.
        Uses daily OI data (which has months of history) for robust percentile.
        
        Returns: percentile 0-100 (e.g., 85.0 means current OI is higher than 85% of history)
        """
        if not daily_oi or len(daily_oi) < 10:
            return 50.0  # Default to neutral if not enough data
        
        values = []
        for item in daily_oi:
            raw_val = item.get('value')
            if raw_val is None:
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val > 0:
                values.append(val)
        if not values:
            return 50.0
        
        current = values[-1]
        # Calculate percentile: what % of historical values are below current
        below_count = sum(1 for v in values if v <= current)
        percentile = (below_count / len(values)) * 100
        return round(percentile, 1)

    @staticmethod
    def calculate_ema_trend(
        price_data: List[Dict],
        fast_period: int = 50,
        slow_period: int = 200,
        symbol: Optional[str] = None,
    ) -> Dict:
        """
        Calculate dual EMA trend filter from price close data.
        
        Returns:
            {
                'trend_state': 'uptrend' | 'downtrend' | 'neutral',
                'ema_fast': [{'time': ..., 'value': ...}, ...],  # EMA50
                'ema_slow': [{'time': ..., 'value': ...}, ...],  # EMA200
            }
        
        Trend logic:
            price > EMA_fast > EMA_slow → uptrend (block bearish signals)
            price < EMA_fast < EMA_slow → downtrend (block bullish signals)  
            otherwise → neutral (allow all signals)
        """
        if not price_data or len(price_data) < slow_period:
            return {'trend_state': 'neutral', 'ema_fast': [], 'ema_slow': []}
        
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time')
        
        # Calculate EMAs using pandas ewm
        df['ema_fast'] = df['close'].ewm(span=fast_period, adjust=False).mean()
        df['ema_slow'] = df['close'].ewm(span=slow_period, adjust=False).mean()
        
        # Determine current trend state from latest values
        latest = df.iloc[-1]
        price_now = latest['close']
        ema_fast_now = latest['ema_fast']
        ema_slow_now = latest['ema_slow']
        
        if price_now > ema_fast_now > ema_slow_now:
            trend_state = 'uptrend'
        elif price_now < ema_fast_now < ema_slow_now:
            trend_state = 'downtrend'
        else:
            trend_state = 'neutral'
        
        # Build output series (only where slow EMA is valid — after slow_period bars)
        # Use symbol/price-aware precision so low-priced assets (e.g. CC/USDT)
        # keep enough decimal detail for smooth EMA calculation/display.
        precision = IndicatorEngine._get_price_precision(price_now, symbol)
        valid_df = df.iloc[slow_period - 1:]
        v_times = valid_df['time'].to_numpy()
        v_fast = valid_df['ema_fast'].to_numpy(dtype=float)
        v_slow = valid_df['ema_slow'].to_numpy(dtype=float)
        ema_fast_series = [{'time': int(t), 'value': round(float(v), precision)} for t, v in zip(v_times, v_fast)]
        ema_slow_series = [{'time': int(t), 'value': round(float(v), precision)} for t, v in zip(v_times, v_slow)]
        
        return {
            'trend_state': trend_state,
            'ema_fast': ema_fast_series,
            'ema_slow': ema_slow_series,
        }

    @staticmethod
    def calculate_rsi(price_data: List[Dict], period: int = 14) -> List[Dict]:
        """
        Calculate RSI (Relative Strength Index) using Wilder's smoothing.
        
        RSI < 30 = oversold (potential buy)
        RSI > 70 = overbought (potential sell)
        
        Returns: [{'time': ..., 'value': ...}, ...]
        """
        if not price_data or len(price_data) < period + 1:
            return []
        
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time')
        
        # Calculate price changes
        delta = df['close'].diff()
        
        # Separate gains and losses
        gains = delta.where(delta > 0, 0.0)
        losses = (-delta).where(delta < 0, 0.0)
        
        # Wilder's smoothing (EMA with alpha=1/period)
        avg_gain = gains.ewm(alpha=1/period, min_periods=period, adjust=False).mean()
        avg_loss = losses.ewm(alpha=1/period, min_periods=period, adjust=False).mean()
        
        # Calculate RS and RSI
        rs = avg_gain / avg_loss.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        rsi = rsi.fillna(50)  # Default to neutral if undefined
        
        # Return RSI for ALL timestamps (fillna(50) handles warmup period).
        # This keeps the array length matching price data for chart alignment.
        return [{'time': int(t), 'value': round(float(r), 1)} for t, r in zip(df['time'].to_numpy(), rsi.to_numpy(dtype=float))]

    @staticmethod
    def calculate_bollinger_bands(price_data: List[Dict], period: int = 20, std_multiplier: float = 2.0) -> Dict:
        """
        Calculate Bollinger Bands.
        Returns %B (where price sits relative to bands):
          %B > 1.0 = above upper band (overbought)
          %B < 0.0 = below lower band (oversold)
          %B = 0.5 = at middle band
        """
        if not price_data or len(price_data) < period:
            return {'bb_pctb': []}
        
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time')
        
        df['sma'] = df['close'].rolling(window=period).mean()
        df['std'] = df['close'].rolling(window=period).std()
        df['upper'] = df['sma'] + std_multiplier * df['std']
        df['lower'] = df['sma'] - std_multiplier * df['std']
        
        # %B = (price - lower) / (upper - lower)
        band_width = df['upper'] - df['lower']
        df['pctb'] = (df['close'] - df['lower']) / band_width.replace(0, np.nan)
        df['pctb'] = df['pctb'].fillna(0.5)
        
        valid = df.iloc[period - 1:]
        return {
            'bb_pctb': [{'time': int(t), 'value': round(float(v), 3)} for t, v in zip(valid['time'].to_numpy(), valid['pctb'].to_numpy(dtype=float))]
        }

    @staticmethod
    def calculate_donchian_channel(price_data: List[Dict], period: int = 20) -> List[Dict]:
        """
        Calculate Donchian Channel (Highest High and Lowest Low over 'period' bars prior to current bar).
        Returns: [{'time': ..., 'upper': ..., 'lower': ..., 'middle': ...}, ...]
        """
        if not price_data or len(price_data) < period:
            return []
        
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time')
        
        # rolling().max() over `period`, shifted by 1 to prevent look-ahead bias
        # (the band for the current bar is based on the max/min of the previous `period` bars)
        roll_upper = df['high'].rolling(window=period).max().shift(1)
        roll_lower = df['low'].rolling(window=period).min().shift(1)

        # For warmup period (< period bars), use expanding max/min of past bars shifted by 1
        # Fill bar 0 with bar 0's own high/low so future points are never backfilled into bar 0
        exp_upper = df['high'].expanding().max().shift(1)
        exp_lower = df['low'].expanding().min().shift(1)

        df['upper'] = roll_upper.combine_first(exp_upper).fillna(df['high'])
        df['lower'] = roll_lower.combine_first(exp_lower).fillna(df['low'])
        df['middle'] = (df['upper'] + df['lower']) / 2.0
        
        return [
            {'time': int(t), 'upper': float(u), 'lower': float(l), 'middle': float(m)}
            for t, u, l, m in zip(
                df['time'].to_numpy(),
                df['upper'].to_numpy(dtype=float),
                df['lower'].to_numpy(dtype=float),
                df['middle'].to_numpy(dtype=float),
            )
        ]

    @staticmethod
    def calculate_macd(price_data: List[Dict], fast: int = 12, slow: int = 26, signal: int = 9) -> List[Dict]:
        """
        Calculate MACD.
        Returns: [{'time': ..., 'macd': ..., 'signal': ..., 'hist': ...}, ...]
        """
        if not price_data or len(price_data) < slow + signal:
            return []
        
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time')
        
        df['ema_fast'] = df['close'].ewm(span=fast, adjust=False).mean()
        df['ema_slow'] = df['close'].ewm(span=slow, adjust=False).mean()
        df['macd'] = df['ema_fast'] - df['ema_slow']
        df['signal'] = df['macd'].ewm(span=signal, adjust=False).mean()
        df['hist'] = df['macd'] - df['signal']
        
        return [
            {'time': int(t), 'macd': float(m), 'signal': float(s), 'hist': float(h)}
            for t, m, s, h in zip(
                df['time'].to_numpy(),
                df['macd'].to_numpy(dtype=float),
                df['signal'].to_numpy(dtype=float),
                df['hist'].to_numpy(dtype=float),
            )
        ]

    @staticmethod
    def calculate_oi_percentile_series(oi_aligned: List[Dict], window: int = 90) -> List[Dict]:
        """
        Calculate rolling OI percentile for each bar.
        Returns: [{'time': ..., 'value': percentile}, ...]
        """
        if not oi_aligned or len(oi_aligned) < 10:
            return []
        
        df = pd.DataFrame(oi_aligned)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time')
        
        # Rolling percentile: for each bar, what % of the last `window` bars have OI <= current
        results = []
        values = df['value'].values
        times = df['time'].values
        
        for i in range(len(values)):
            start = max(0, i - window + 1)
            window_vals = values[start:i+1]
            if len(window_vals) < 10:
                results.append({'time': int(times[i]), 'value': 50.0})
                continue
            current = values[i]
            below = np.sum(window_vals <= current)
            pct = (below / len(window_vals)) * 100
            results.append({'time': int(times[i]), 'value': round(float(pct), 1)})
        
        return results

    @staticmethod
    def calculate_market_regime(
        price_data: List[Dict],
        cvd_aligned: List[Dict] = None,
        adx_period: int = 14,
        bb_period: int = 20,
        cvd_lookback: int = 10,
    ) -> Dict:
        """
        Market Regime Detection — determines if market is trending or ranging.
        
        Uses 3 factors (majority vote):
          1. ADX (Average Directional Index): ADX > 25 = trending
          2. BB Width Expansion: current width > 1.5x average width = trending
          3. CVD Slope: sustained directional pressure = trending
        
        Returns:
            {
                'regime': 'trending' | 'ranging',
                'direction': 'up' | 'down' | 'neutral',
                'adx': float,
                'no_short': bool,    # True = block bearish signals
                'no_long': bool,     # True = block bullish signals
            }
        """
        result = {
            'regime': 'ranging',
            'direction': 'neutral',
            'adx': 0.0,
            'bb_width_ratio': 0.0,
            'cvd_slope': 0.0,
            'cvd_consistency': 0.0,
            'no_short': False,
            'no_long': False,
        }
        
        if not price_data or len(price_data) < adx_period * 2 + 10:
            return result
        
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time').reset_index(drop=True)
        
        # === Factor 1: ADX ===
        high = df['high'].values
        low = df['low'].values
        close = df['close'].values
        
        # True Range
        tr = np.zeros(len(close))
        tr[0] = high[0] - low[0]
        for j in range(1, len(close)):
            tr[j] = max(high[j] - low[j], abs(high[j] - close[j-1]), abs(low[j] - close[j-1]))
        
        # +DM / -DM
        plus_dm = np.zeros(len(close))
        minus_dm = np.zeros(len(close))
        for j in range(1, len(close)):
            up_move = high[j] - high[j-1]
            down_move = low[j-1] - low[j]
            plus_dm[j] = up_move if (up_move > down_move and up_move > 0) else 0
            minus_dm[j] = down_move if (down_move > up_move and down_move > 0) else 0
        
        # Wilder's smoothing (Running Sum)
        def wilder_sum(data, period):
            out = np.zeros(len(data))
            if len(data) < period + 1: return out
            out[period] = np.sum(data[1:period+1])
            for j in range(period + 1, len(data)):
                out[j] = out[j-1] - (out[j-1] / period) + data[j]
            return out
        
        atr = wilder_sum(tr, adx_period)
        plus_di_raw = wilder_sum(plus_dm, adx_period)
        minus_di_raw = wilder_sum(minus_dm, adx_period)
        
        # +DI / -DI
        with np.errstate(divide='ignore', invalid='ignore'):
            plus_di = np.where(atr > 0, 100 * plus_di_raw / atr, 0)
            minus_di = np.where(atr > 0, 100 * minus_di_raw / atr, 0)
        
        # DX
        di_sum = plus_di + minus_di
        with np.errstate(divide='ignore', invalid='ignore'):
            dx = np.where(di_sum > 0, 100 * np.abs(plus_di - minus_di) / di_sum, 0)
        
        # ADX = smoothed DX (Running Average, alpha = 1 / period)
        adx = np.zeros(len(dx))
        if len(dx) >= adx_period * 2:
            start_idx = adx_period * 2 - 1
            adx[start_idx] = np.mean(dx[adx_period:start_idx+1])
            for j in range(start_idx + 1, len(dx)):
                adx[j] = (adx[j-1] * (adx_period - 1) + dx[j]) / adx_period
        
        current_adx = float(adx[-1]) if len(adx) > 0 else 0
        result['adx'] = round(current_adx, 1)
        
        adx_trending = current_adx > 25
        adx_direction = 'up' if plus_di[-1] > minus_di[-1] else 'down'
        
        # === Factor 2: BB Width Expansion ===
        bb_trending = False
        if len(close) >= bb_period + 20:
            sma = pd.Series(close).rolling(window=bb_period).mean()
            std = pd.Series(close).rolling(window=bb_period).std()
            bb_width = (2 * std / sma).fillna(0)
            
            # Current BB width vs average of last 20 periods
            current_width = float(bb_width.iloc[-1])
            avg_width = float(bb_width.iloc[-21:-1].mean()) if len(bb_width) > 21 else current_width
            
            bb_trending = current_width > avg_width * 1.5 if avg_width > 0 else False
            result["bb_width_ratio"] = round(current_width / avg_width, 2) if avg_width > 0 else 0.0
        
        # === Factor 3: CVD Slope ===
        cvd_trending = False
        cvd_direction = 'neutral'
        if cvd_aligned and len(cvd_aligned) >= cvd_lookback + 1:
            cvd_vals = [item['value'] for item in cvd_aligned[-cvd_lookback-1:]]
            cvd_slope = cvd_vals[-1] - cvd_vals[0]
            
            # Check if CVD has been mostly one-directional
            positive_moves = sum(1 for k in range(1, len(cvd_vals)) if cvd_vals[k] > cvd_vals[k-1])
            negative_moves = len(cvd_vals) - 1 - positive_moves
            
            consistency = max(positive_moves, negative_moves) / (len(cvd_vals) - 1)
            result["cvd_slope"] = round(cvd_slope, 2)
            result["cvd_consistency"] = round(consistency, 2)
            
            if consistency >= 0.7:  # 70%+ of moves in same direction
                cvd_trending = True
                cvd_direction = 'up' if cvd_slope > 0 else 'down'
        
        # === Factor 4: EMA Structure (Macro Trend Alignment) ===
        ema_trending = False
        ema_direction = 'neutral'
        if len(close) >= 20:
            ema50_s = df['close'].ewm(span=50, adjust=False).mean()
            ema200_s = df['close'].ewm(span=200, adjust=False).mean()
            ema50_val = float(ema50_s.iloc[-1])
            ema200_val = float(ema200_s.iloc[-1])
            close_val = float(close[-1])
            if ema200_val > 0:
                if close_val > ema50_val > ema200_val and (ema50_val - ema200_val) / ema200_val > 0.01:
                    ema_trending = True
                    ema_direction = 'up'
                elif close_val < ema50_val < ema200_val and (ema200_val - ema50_val) / ema200_val > 0.01:
                    ema_trending = True
                    ema_direction = 'down'

        # === Majority Vote (4 Factors) ===
        trending_votes = sum([adx_trending, bb_trending, cvd_trending, ema_trending])
        
        if trending_votes >= 2:
            result['regime'] = 'trending'
            dir_votes = [d for d, t in [(adx_direction, adx_trending), (cvd_direction, cvd_trending), (ema_direction, ema_trending)] if t and d in ('up', 'down')]
            up_count = dir_votes.count('up')
            down_count = dir_votes.count('down')
            if up_count > down_count:
                result['direction'] = 'up'
            elif down_count > up_count:
                result['direction'] = 'down'
            else:
                result['direction'] = ema_direction if ema_trending else adx_direction
            
            # No-Short / No-Long filters
            if result['direction'] == 'up':
                result['no_short'] = True
            elif result['direction'] == 'down':
                result['no_long'] = True
        
        # Macro Trend Structure Guard: Direct directional protection from clear EMA divergence
        if ema_trending and ema_direction == 'up':
            result['no_short'] = True
        elif ema_trending and ema_direction == 'down':
            result['no_long'] = True
        
        return result

    @staticmethod
    def calculate_market_regime_history(
        price_data: List[Dict],
        cvd_aligned: List[Dict] = None,
        adx_period: int = 14,
        bb_period: int = 20,
        cvd_lookback: int = 10,
    ) -> List[Dict]:
        """
        Calculates the historical rolling Market Regime for every timestamp.
        Used by the Backtester AI Mode.
        """
        if not price_data or len(price_data) < adx_period * 2 + 10:
            return []
            
        df = pd.DataFrame(price_data)
        df['time'] = df['time'].astype(int)
        df = df.sort_values('time').reset_index(drop=True)
        
        # === 1. ADX Calculation (Vectorized / Rolling) ===
        high = df['high'].to_numpy(dtype=float)
        low = df['low'].to_numpy(dtype=float)
        close = df['close'].to_numpy(dtype=float)
        n_bars = len(close)

        tr = np.zeros(n_bars, dtype=float)
        tr[0] = high[0] - low[0]
        if n_bars > 1:
            tr[1:] = np.maximum.reduce([
                high[1:] - low[1:],
                np.abs(high[1:] - close[:-1]),
                np.abs(low[1:] - close[:-1]),
            ])

        plus_dm = np.zeros(n_bars, dtype=float)
        minus_dm = np.zeros(n_bars, dtype=float)
        if n_bars > 1:
            up_move = high[1:] - high[:-1]
            down_move = low[:-1] - low[1:]
            plus_dm[1:] = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
            minus_dm[1:] = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
            
        def wilder_sum(data, period):
            out = np.zeros(len(data))
            if len(data) < period + 1: return out
            out[period] = np.sum(data[1:period+1])
            for j in range(period + 1, len(data)):
                out[j] = out[j-1] - (out[j-1] / period) + data[j]
            return out
            
        atr = wilder_sum(tr, adx_period)
        plus_di_raw = wilder_sum(plus_dm, adx_period)
        minus_di_raw = wilder_sum(minus_dm, adx_period)
        
        with np.errstate(divide='ignore', invalid='ignore'):
            plus_di = np.where(atr > 0, 100 * plus_di_raw / atr, 0)
            minus_di = np.where(atr > 0, 100 * minus_di_raw / atr, 0)
            
        di_sum = plus_di + minus_di
        with np.errstate(divide='ignore', invalid='ignore'):
            dx = np.where(di_sum > 0, 100 * np.abs(plus_di - minus_di) / di_sum, 0)
            
        adx = np.zeros(len(dx))
        start_idx = adx_period * 2 - 1
        if len(dx) >= adx_period * 2:
            adx[start_idx] = np.mean(dx[adx_period:start_idx+1])
            for j in range(start_idx + 1, len(dx)):
                adx[j] = (adx[j-1] * (adx_period - 1) + dx[j]) / adx_period
                
        adx_trending = adx > 25
        adx_direction = np.where(plus_di > minus_di, 'up', 'down')
        
        # === 2. BB Width Expansion (Vectorized) ===
        sma = df['close'].rolling(window=bb_period).mean()
        std = df['close'].rolling(window=bb_period).std()
        bb_width = (2 * std / sma).fillna(0)
        
        # Rolling average of BB Width over the last 20 periods
        avg_width = bb_width.rolling(window=20, min_periods=1).mean()
        # Shift avg_width by 1 so we compare current against PREVIOUS 20 average
        avg_width_shifted = avg_width.shift(1).fillna(0)
        bb_trending = (bb_width > avg_width_shifted * 1.5).to_numpy(dtype=bool)
        
        # === 3. CVD Slope (Rolling) ===
        cvd_trending = np.zeros(n_bars, dtype=bool)
        cvd_slopes = np.zeros(n_bars, dtype=float)
        cvd_consistencies = np.zeros(n_bars, dtype=float)

        cvd_direction = np.full(n_bars, 'neutral', dtype=object)
        
        if cvd_aligned and len(cvd_aligned) > 0:
            cvd_df = pd.DataFrame(cvd_aligned)
            if 'timestamp' not in cvd_df.columns and 'time' in cvd_df.columns:
                cvd_df['timestamp'] = cvd_df['time']
            merged_cvd = pd.merge_asof(
                df[['time']], 
                cvd_df[['timestamp', 'value']], 
                left_on='time', 
                right_on='timestamp', 
                direction='backward'
            )
            cvd_vals = merged_cvd['value'].fillna(0).to_numpy(dtype=float)

            if len(cvd_vals) > cvd_lookback + 1:
                pos_step = (np.diff(cvd_vals) > 0).astype(np.int32)
                cs = np.concatenate(([0], np.cumsum(pos_step)))
                slopes = cvd_vals[cvd_lookback + 1:] - cvd_vals[1:len(cvd_vals) - cvd_lookback]
                pos_cnt = cs[cvd_lookback + 1:] - cs[1:len(cvd_vals) - cvd_lookback]
                neg_cnt = cvd_lookback - pos_cnt
                cons = np.maximum(pos_cnt, neg_cnt) / float(cvd_lookback)
                cvd_slopes[cvd_lookback + 1:] = slopes
                cvd_consistencies[cvd_lookback + 1:] = cons
                is_tr = cons >= 0.7
                cvd_trending[cvd_lookback + 1:] = is_tr
                cvd_direction[cvd_lookback + 1:] = np.where(is_tr, np.where(slopes > 0, 'up', 'down'), 'neutral')
                    
        # === 4. EMA Structure (Vectorized) ===
        ema50 = df['close'].ewm(span=50, adjust=False).mean().to_numpy(dtype=float)
        ema200 = df['close'].ewm(span=200, adjust=False).mean().to_numpy(dtype=float)

        safe_ema200 = np.where(ema200 > 0, ema200, 1.0)
        ema_up = (ema200 > 0) & (close > ema50) & (ema50 > ema200) & (((ema50 - ema200) / safe_ema200) > 0.01)
        ema_dn = (ema200 > 0) & (close < ema50) & (ema50 < ema200) & (((ema200 - ema50) / safe_ema200) > 0.01)
        ema_trending = ema_up | ema_dn
        ema_direction = np.where(ema_up, 'up', np.where(ema_dn, 'down', 'neutral'))

        # === Aggregate History ===
        times = df['time'].to_numpy()
        bb_w_arr = bb_width.to_numpy(dtype=float)
        avg_ws_arr = avg_width_shifted.to_numpy(dtype=float)
        bb_ratios = np.where(avg_ws_arr > 0, bb_w_arr / np.where(avg_ws_arr > 0, avg_ws_arr, 1.0), 0.0)

        history = []
        for i in range(n_bars):
            votes = int(adx_trending[i]) + int(bb_trending[i]) + int(cvd_trending[i]) + int(ema_trending[i])
            
            regime = 'ranging'
            direction = 'neutral'
            no_short = False
            no_long = False
            
            if votes >= 2:
                regime = 'trending'
                up_count = 0
                down_count = 0
                if adx_trending[i]:
                    if adx_direction[i] == 'up': up_count += 1
                    elif adx_direction[i] == 'down': down_count += 1
                if cvd_trending[i]:
                    if cvd_direction[i] == 'up': up_count += 1
                    elif cvd_direction[i] == 'down': down_count += 1
                if ema_trending[i]:
                    if ema_direction[i] == 'up': up_count += 1
                    elif ema_direction[i] == 'down': down_count += 1
                if up_count > down_count:
                    direction = 'up'
                elif down_count > up_count:
                    direction = 'down'
                else:
                    direction = str(ema_direction[i]) if ema_trending[i] else str(adx_direction[i])
                
                if direction == 'up':
                    no_short = True
                elif direction == 'down':
                    no_long = True
            
            # Macro Trend Structure Guard: Direct directional protection from clear EMA divergence
            if ema_trending[i] and ema_direction[i] == 'up':
                no_short = True
            elif ema_trending[i] and ema_direction[i] == 'down':
                no_long = True
                    
            history.append({
                "time": int(times[i]),
                "regime": regime,
                "direction": direction,
                "adx": round(float(adx[i]), 1),
                "bb_width_ratio": round(float(bb_ratios[i]), 2),
                "cvd_slope": round(float(cvd_slopes[i]), 2),
                "cvd_consistency": round(float(cvd_consistencies[i]), 2),
                "no_short": no_short,
                "no_long": no_long
            })
            
        return history

    @staticmethod
    def calculate_confluence_signals(
        price_data: List[Dict],
        lsur_z_aligned: List[Dict],
        cvd_aligned: List[Dict],
        oi_percentile: float,
        funding_aligned: List[Dict],
        rsi_aligned: List[Dict] = None,
        ema_fast_aligned: List[Dict] = None,
        ema_slow_aligned: List[Dict] = None,
        bb_pctb_aligned: List[Dict] = None,
        donchian_aligned: List[Dict] = None,
        macd_aligned: List[Dict] = None,
        lookback: int = 3,
        timeframe: str = '1h',
        oi_aligned: List[Dict] = None,
        ranging_threshold: int = 3,
        trending_threshold: int = 3,
        enable_protection: bool = False,
        symbol: str = 'BTC/USDT',
        use_dynamic_profiles: bool = True,
        higher_tf_regime_history: List[Dict] = None,  # Layer 3: e.g. 4h regime history for MTF confirmation
        btc_macro_regime: Optional[Dict] = None,      # Layer 4: BTC macro regime filter for altcoins (single-bar fallback)
        min_score: float = 0.0,
        allowed_types: Optional[List[str]] = None,
        btc_macro_history: Optional[List[Dict]] = None,  # Layer 4 causal per-bar BTC regime/pulse history
        mtf_close_aligned: bool = True,
        setup_symmetry: bool = True,
        use_coin_oi_all: bool = True,
        price_group_cap: Optional[float] = None,
        single_trend_guard: bool = False,
        price_only_mode: bool = False,
        precomputed_regime_history: Optional[List[Dict]] = None,
    ) -> tuple:
        """
        Multi-Indicator Confluence Signal System v8: Macro & Inflection Precision Upgrade.
        
        Upgrades from v6:
          - Layer 3 MTF (Multi-Timeframe) Confirmation: when higher_tf_regime_history is provided,
            Reversion signals are blocked if the higher TF (e.g. 4h) is strongly trending against
            the signal direction. "Loose" mode: only blocks trending+down → bull, trending+up → bear.
            Neutral 4h regimes still allow all signals through. Breakout signals are exempt.
        
        Previous features (v6):
          - Capitulation Detector: OI crash + CVD dump + price stabilization → high-confidence bottom
          - CVD Divergence: price new low but CVD higher low → selling pressure exhaustion
          - Both belong to 'Structure' indicator group (1.5pt weight)
        
        Previous features (v5):
          - Market Regime Detection (ADX + BB Width + CVD slope)
          - Fixed threshold: 3/7 in both ranging and trending regimes
          - No-Short Filter: blocks bearish signals in uptrend regime
          - No-Long Filter: blocks bullish signals in downtrend regime
          - LSUR Dulling Detection: skips Z-score when price contradicts
          - CVD Slope Discount: halves reversal indicator scores in strong CVD trends
        
        INDICATORS:
          Environment (Env) group:
            1. LSUR Z-Score — crowded positioning (+ dulling detection)   [1 pt]
            2. CVD Momentum — buying/selling pressure direction            [1 pt]
            3. OI × Price — leverage fuel divergence                      [1 pt]
            4. Funding Rate — sentiment extreme (+ OI-Weighted logic)     [1 pt]
          Structure group (high-confidence inflection signals):
            5. Capitulation Detector — OI crash + CVD dump + price floor  [1.5 pt]
            6. CVD Divergence — volume-price structural divergence        [1.5 pt]
          Price group (trigger layer):
            7. RSI — overbought/oversold                                  [1 pt]
            8. EMA Zone — price stretched from EMA50                      [1 pt]
            9. Bollinger %B — volatility-based extreme                    [1 pt]
        """
        if not price_data or len(price_data) < lookback + 1:
            return [], {
                'regime': 'ranging',
                'direction': 'neutral',
                'no_short': False,
                'no_long': False,
            }
        
        # === Timeframe-Adaptive Parameter Profiles ===
        PROFILES = {
            '15m': {
                'rsi_bull': 25, 'rsi_bear': 75,
                'ema_pct': 0.5,
                'fr_bull': -0.005, 'fr_bear': 0.01,
                'bb_bull': 0.10, 'bb_bear': 0.90,
                'z_bull': -1.5, 'z_bear': 1.5,
                'cooldown': 8,
                'oi_lookback': 4,    # 4 bars = 1 hour
                'price_thresh': 0.3, # % price change threshold
                # Capitulation & Divergence params
                'cap_oi_window': 8,      # bars to look back for OI peak (2 hours)
                'cap_oi_drop_pct': -12,  # OI must drop at least 12% from peak
                'cap_cvd_window': 6,     # bars for CVD accumulation check
                'cap_price_stab': 0.3,   # price change < 0.3% = stabilized
                'div_window': 12,        # bars to look back for divergence swing detection
            },
            '1h': {
                'rsi_bull': 30, 'rsi_bear': 70,
                'ema_pct': 1.0,
                'fr_bull': -0.003, 'fr_bear': 0.008,
                'bb_bull': 0.08, 'bb_bear': 0.92,
                'z_bull': -1.2, 'z_bear': 1.2,
                'cooldown': 5,
                'oi_lookback': 3,    # 3 bars = 3 hours
                'price_thresh': 0.5,
                # Capitulation & Divergence params
                'cap_oi_window': 6,      # bars to look back for OI peak (6 hours)
                'cap_oi_drop_pct': -10,  # OI must drop at least 10% from peak
                'cap_cvd_window': 4,     # bars for CVD accumulation check
                'cap_price_stab': 0.5,   # price change < 0.5% = stabilized
                'div_window': 10,        # bars to look back for divergence swing detection
            },
            '4h': {
                'rsi_bull': 35, 'rsi_bear': 65,
                'ema_pct': 2.0,
                'fr_bull': -0.002, 'fr_bear': 0.006,
                'bb_bull': 0.05, 'bb_bear': 0.95,
                'z_bull': -1.0, 'z_bear': 1.0,
                'cooldown': 3,
                'oi_lookback': 3,    # 3 bars = 12 hours
                'price_thresh': 1.0,
                # Capitulation & Divergence params
                'cap_oi_window': 5,      # bars to look back for OI peak (20 hours)
                'cap_oi_drop_pct': -8,   # OI must drop at least 8% from peak
                'cap_cvd_window': 4,     # bars for CVD accumulation check
                'cap_price_stab': 1.0,   # price change < 1.0% = stabilized
                'div_window': 8,         # bars to look back for divergence swing detection
            },
            '1d': {
                'rsi_bull': 40, 'rsi_bear': 60,
                'ema_pct': 3.0,
                'fr_bull': -0.001, 'fr_bear': 0.005,
                'bb_bull': 0.05, 'bb_bear': 0.95,
                'z_bull': -0.8, 'z_bear': 0.8,
                'cooldown': 2,
                'oi_lookback': 3,    # 3 bars = 3 days
                'price_thresh': 1.5,
                # Capitulation & Divergence params
                'cap_oi_window': 5,      # bars to look back for OI peak (5 days)
                'cap_oi_drop_pct': -8,   # OI must drop at least 8% from peak
                'cap_cvd_window': 3,     # bars for CVD accumulation check
                'cap_price_stab': 1.5,   # price change < 1.5% = stabilized
                'div_window': 7,         # bars to look back for divergence swing detection
            },
        }
        P = PROFILES.get(timeframe, PROFILES['1h']).copy()
        
        # --- Asset Class Dynamic Profiles ---
        is_btc = 'BTC' in symbol.upper()
        is_midcap = any(s in symbol.upper() for s in ['SOL', 'ETH'])
        is_alt = any(s in symbol.upper() for s in ['HYPE', 'CC'])

        if use_dynamic_profiles:
            # Asset Class Dynamic Overrides (Major, Midcap, Meme/Alt)
            if is_btc:
                P['cap_oi_drop_pct'] = -4.5
            elif is_midcap:
                # Widen funding rate thresholds because midcaps have higher baseline yields
                P['fr_bull'] *= 1.5
                P['fr_bear'] *= 1.5
                P['rsi_bull'] -= 5
                P['rsi_bear'] += 5
                P['cap_oi_drop_pct'] = -7.0
            elif is_alt:
                # Massive widening for alts
                P['fr_bull'] *= 2.5
                P['fr_bear'] *= 2.5
                P['rsi_bull'] -= 10
                P['rsi_bear'] += 10
                P['price_thresh'] *= 2.0  # Alts need bigger price moves to confirm
                P['cap_oi_drop_pct'] = -10.0
        
        COOLDOWN = P['cooldown']
        APPLY_DIRECTIONAL_PROTECTION = enable_protection
        
        # === Signal Threshold ===
        # Adjust threshold based on market regime and provided configs
        regime_history = (
            precomputed_regime_history
            if precomputed_regime_history is not None
            else IndicatorEngine.calculate_market_regime_history(
                price_data=price_data,
                cvd_aligned=cvd_aligned,
            )
        )
        regime_by_time = {r['time']: r for r in regime_history}
        
        # We need the most recent one to return for the frontend Sentiment Panel
        latest_regime = regime_history[-1] if regime_history else IndicatorEngine.calculate_market_regime(
            price_data=price_data,
            cvd_aligned=cvd_aligned,
        )
        
        # === Layer 3: MTF Regime Lookup (sorted for merge_asof-style lookup) ===
        # Build a time-sorted list of (timestamp, regime_dict) for binary-search alignment.
        # We use a simple sorted list + bisect for O(log n) lookup per bar.
        htf_regime_times: List[int] = []
        htf_regime_list: List[Dict] = []
        tf_sec_map = {
            '1m': 60, '3m': 180, '5m': 300, '15m': 900, '30m': 1800,
            '1h': 3600, '2h': 7200, '4h': 14400, '6h': 21600, '12h': 43200,
            '1d': 86400, '1w': 604800,
        }
        tf_sec = tf_sec_map.get(str(timeframe).lower(), 3600)
        htf_sec = 14400
        if higher_tf_regime_history:
            sorted_htf = sorted(higher_tf_regime_history, key=lambda x: x['time'])
            htf_regime_times = [r['time'] for r in sorted_htf]
            htf_regime_list = sorted_htf
            if len(htf_regime_times) >= 2:
                diffs = [htf_regime_times[k+1] - htf_regime_times[k] for k in range(min(5, len(htf_regime_times)-1))]
                positive_diffs = [d for d in diffs if d > 0]
                if positive_diffs:
                    htf_sec = min(positive_diffs)

        # === Layer 4: BTC Macro Regime History Lookup (strictly causal) ===
        btc_macro_times: List[int] = []
        btc_macro_list: List[Dict] = []
        btc_tf_sec = tf_sec
        if btc_macro_history:
            sorted_btc = sorted(btc_macro_history, key=lambda x: x['time'])
            btc_macro_times = [r['time'] for r in sorted_btc]
            btc_macro_list = sorted_btc
            if len(btc_macro_times) >= 2:
                b_diffs = [btc_macro_times[k+1] - btc_macro_times[k] for k in range(min(5, len(btc_macro_times)-1))]
                b_pos = [d for d in b_diffs if d > 0]
                if b_pos:
                    btc_tf_sec = min(b_pos)
        
        # Rolling OI percentile series (Macro Leverage Multiplier)
        oi_pct_series = IndicatorEngine.calculate_oi_percentile_series(oi_aligned, window=90) if oi_aligned else []
        oi_pct_by_time = {item['time']: item['value'] for item in oi_pct_series}
        
        # Build lookup dicts by time for O(1) access
        z_by_time = {item['time']: item['value'] for item in (lsur_z_aligned or [])}
        cvd_by_time = {item['time']: item['value'] for item in (cvd_aligned or [])}
        funding_by_time = {item['time']: item['value'] for item in (funding_aligned or [])}

        # CVD health check: warn when CVD is missing or completely flat/stagnant
        cvd_vals_all = [item['value'] for item in (cvd_aligned or []) if item.get('value') is not None]
        has_global_cvd = len(cvd_vals_all) >= 2 and len(set(cvd_vals_all)) > 1
        if not has_global_cvd and not price_only_mode:
            logger.warning(
                f"CVD data missing or stagnant for {symbol} ({timeframe}); "
                "CVD-dependent CAP/Breakout filters will degrade gracefully."
            )
        rsi_by_time = {item['time']: item['value'] for item in (rsi_aligned or [])}
        ema_fast_by_time = {item['time']: item['value'] for item in (ema_fast_aligned or [])}
        ema_slow_by_time = {item['time']: item['value'] for item in (ema_slow_aligned or [])}
        bb_by_time = {item['time']: item['value'] for item in (bb_pctb_aligned or [])}
        donchian_by_time = {item['time']: item for item in (donchian_aligned or [])}
        macd_by_time = {item['time']: item for item in (macd_aligned or [])}
        
        # Ensure EMA50 & EMA200 are available for every price candle (Macro Trend Structure Guard)
        df_price_eval = pd.DataFrame(price_data)
        ema50_vals = df_price_eval['close'].ewm(span=50, adjust=False).mean().values
        ema200_vals = df_price_eval['close'].ewm(span=200, adjust=False).mean().values
        for k in range(len(price_data)):
            pk_time = price_data[k]['time']
            if pk_time not in ema_fast_by_time:
                ema_fast_by_time[pk_time] = float(ema50_vals[k])
            if pk_time not in ema_slow_by_time:
                ema_slow_by_time[pk_time] = float(ema200_vals[k])

        # Precompute 14-period Wilder's ATR for candle normalization and breakout confirmation
        prev_close_series = df_price_eval['close'].shift(1)
        tr1 = df_price_eval['high'] - df_price_eval['low']
        tr2 = (df_price_eval['high'] - prev_close_series).abs()
        tr3 = (df_price_eval['low'] - prev_close_series).abs()
        tr_series = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        atr_series = tr_series.ewm(alpha=1/14, adjust=False).mean().values
        atr_by_time = {}
        for k in range(len(price_data)):
            pk_time = price_data[k]['time']
            atr_by_time[pk_time] = float(atr_series[k]) if pd.notnull(atr_series[k]) else 1.0
        
        # Precompute 20-bar volume SMA for graceful fallback when CVD is missing/stagnant
        vol_sma20_by_time = {}
        if 'volume' in df_price_eval.columns:
            vol_sma20 = df_price_eval['volume'].rolling(window=20, min_periods=1).mean().values
            for k in range(len(price_data)):
                vol_sma20_by_time[price_data[k]['time']] = float(vol_sma20[k]) if pd.notnull(vol_sma20[k]) else 0.0

        # OI lookup by time (for OI change rate calculation)
        oi_by_time = {item['time']: item['value'] for item in (oi_aligned or [])}
        
        # Price lookup
        price_by_time = {p['time']: p for p in price_data}
        times = [p['time'] for p in price_data]
        
        markers = []
        last_bull_idx = -100
        last_bear_idx = -100
        
        SETUP_WINDOW = 3
        bull_setup_timer = 0
        bull_setup_env_score = 0
        bull_setup_env_reasons = []
        bull_setup_env_groups = set()
        
        bear_setup_timer = 0
        bear_setup_env_score = 0
        bear_setup_env_reasons = []
        bear_setup_env_groups = set()
        
        for i in range(lookback, len(times)):
            t = times[i]
            
            # --- Dynamic Regime & Thresholds ---
            current_regime = regime_by_time.get(t, {
                'regime': 'ranging',
                'direction': 'neutral',
                'no_short': False,
                'no_long': False,
            })
            
            t_profile = P.copy()
            if current_regime.get('regime') == 'trending':
                bull_threshold = float(trending_threshold)
                bear_threshold = float(trending_threshold)
                
                # Regime-Adaptive Thresholds: Controlled relaxation in trends
                if current_regime.get('direction') == 'up':
                    # Uptrend: Controlled relaxation for bullish pullbacks
                    t_profile['rsi_bull'] = 48
                    t_profile['bb_bull'] = 0.25
                elif current_regime.get('direction') == 'down':
                    # Downtrend: Controlled relaxation for bearish bounces
                    t_profile['rsi_bear'] = 52
                    t_profile['bb_bear'] = 0.75
            else:
                bull_threshold = float(ranging_threshold)
                bear_threshold = float(ranging_threshold)

            z_val = z_by_time.get(t)
            cvd_now = cvd_by_time.get(t)
            funding_now = funding_by_time.get(t)
            rsi_now = rsi_by_time.get(t)
            ema_fast_now = ema_fast_by_time.get(t)
            ema_slow_now = ema_slow_by_time.get(t)
            ema50_now = ema_fast_now
            ema200_now = ema_slow_now
            bb_now = bb_by_time.get(t)
            price_bar = price_by_time.get(t)
            price_close = price_bar['close'] if price_bar else None
            atr_now = max(atr_by_time.get(t, 1.0), 1e-6)

            # Rolling CVD slope extreme (lookback window without lookahead bias)
            cvd_slope_extreme = False
            if i >= 20 and cvd_now is not None:
                win_cvd = [cvd_by_time.get(times[k]) for k in range(i - 20, i + 1) if cvd_by_time.get(times[k]) is not None]
                if len(win_cvd) >= lookback + 1:
                    cvd_slope_val = win_cvd[-1] - win_cvd[-lookback - 1]
                    cvd_range = max(max(win_cvd) - min(win_cvd), 1.0)
                    cvd_slope_extreme = (abs(cvd_slope_val) / cvd_range) > 0.35

            # Macro Leverage Multiplier via rolling OI percentile
            curr_oi_pct = oi_pct_by_time.get(t, oi_percentile)
            is_fr_extreme_bull = (funding_now is not None and funding_now < t_profile['fr_bull'])
            is_fr_extreme_bear = (funding_now is not None and funding_now > t_profile['fr_bear'])

            cap_weight_bull = 1.5
            div_weight_bull = 1.5
            if curr_oi_pct is not None and curr_oi_pct >= 80 and is_fr_extreme_bull:
                cap_weight_bull = 2.0
                div_weight_bull = 2.0
            elif curr_oi_pct is not None and curr_oi_pct <= 20:
                cap_weight_bull = 1.0

            cap_weight_bear = 1.5
            div_weight_bear = 1.5
            if curr_oi_pct is not None and curr_oi_pct >= 80 and is_fr_extreme_bear:
                cap_weight_bear = 2.0
                div_weight_bear = 2.0
            elif curr_oi_pct is not None and curr_oi_pct <= 20:
                cap_weight_bear = 1.0
            
            # --- Price Action (Structural) Validation ---
            is_bull_pa = True
            is_bear_pa = True
            if price_bar and 'open' in price_bar and 'high' in price_bar and 'low' in price_bar:
                p_o, p_h, p_l, p_c = price_bar['open'], price_bar['high'], price_bar['low'], price_bar['close']
                total_range = p_h - p_l
                
                # Bullish PA: Need either a green body (Close >= Open) or a noticeable lower wick (>30% of range)
                body_up = p_c >= p_o
                lower_wick = min(p_o, p_c) - p_l
                has_lower_wick = (lower_wick / total_range > 0.3) if total_range > 0 else False
                is_bull_pa = body_up or has_lower_wick
                
                # Bearish PA: Need either a red body (Close <= Open) or a noticeable upper wick (>30% of range)
                body_down = p_c <= p_o
                upper_wick = p_h - max(p_o, p_c)
                has_upper_wick = (upper_wick / total_range > 0.3) if total_range > 0 else False
                is_bear_pa = body_down or has_upper_wick
            
            # CVD immediate momentum (1-bar change) & local CVD activity check
            cvd_prev = cvd_by_time.get(times[i - 1])
            cvd_active = False
            if has_global_cvd and cvd_now is not None and cvd_prev is not None:
                recent_cvd = [
                    cvd_by_time.get(times[k])
                    for k in range(max(0, i - 3), i + 1)
                    if cvd_by_time.get(times[k]) is not None
                ]
                cvd_active = len(recent_cvd) >= 2 and len(set(recent_cvd)) > 1
            
            # OI × Price divergence (N-bar change rate with coin-denominated resolution)
            oi_lookback = t_profile['oi_lookback']
            price_thresh = t_profile['price_thresh']
            oi_now = oi_by_time.get(t)
            oi_prev_t = times[i - oi_lookback] if i >= oi_lookback else times[0]
            oi_prev = oi_by_time.get(oi_prev_t)
            price_prev_bar = price_by_time.get(oi_prev_t)
            
            # Calculate changes
            price_chg_pct = None
            oi_chg_pct = None
            coin_oi_chg_pct = None
            if price_bar and price_prev_bar and price_prev_bar['close'] > 0:
                price_chg_pct = (price_bar['close'] - price_prev_bar['close']) / price_prev_bar['close'] * 100
            if oi_now is not None and oi_prev is not None and oi_prev > 0:
                oi_chg_pct = (oi_now - oi_prev) / oi_prev * 100
                if price_bar and price_prev_bar and price_bar['close'] > 0 and price_prev_bar['close'] > 0:
                    oi_coin_now = oi_now / price_bar['close']
                    oi_coin_prev = oi_prev / price_prev_bar['close']
                    if oi_coin_prev > 0:
                        coin_oi_chg_pct = (oi_coin_now - oi_coin_prev) / oi_coin_prev * 100

            if use_coin_oi_all:
                eff_oi_chg_pct = coin_oi_chg_pct if coin_oi_chg_pct is not None else oi_chg_pct
            else:
                eff_oi_chg_pct = oi_chg_pct

            # Macro BTC Regime Adjustment for Altcoins (causal per-bar history preferred)
            eff_btc_macro = None
            if btc_macro_times:
                cutoff_btc = t + tf_sec - btc_tf_sec
                idx_btc = bisect.bisect_right(btc_macro_times, cutoff_btc) - 1
                if idx_btc >= 0:
                    eff_btc_macro = btc_macro_list[idx_btc]
            elif btc_macro_regime is not None:
                eff_btc_macro = btc_macro_regime

            if 'BTC' not in symbol.upper() and eff_btc_macro:
                btc_reg = eff_btc_macro.get('regime')
                btc_dir = eff_btc_macro.get('direction')
                btc_pulse = eff_btc_macro.get('pulse')
                
                # If BTC is trending down or overbought (pulse >= 80), raise alt long bar
                if (btc_reg == 'trending' and btc_dir == 'down') or (btc_pulse is not None and btc_pulse >= 80):
                    bull_threshold += 1.0
                    
                # If BTC is trending up or oversold (pulse <= 20), raise alt short bar
                if (btc_reg == 'trending' and btc_dir == 'up') or (btc_pulse is not None and btc_pulse <= 20):
                    bear_threshold += 1.0
            
            if z_val is None:
                z_val = 0.0  # Default to neutral value to allow other signals to trigger early on
            
            price_close = price_bar['close'] if price_bar else None
            
            # --- LSUR Dulling Detection ---
            # If LSUR Z says bearish (overcrowded longs) but price is RISING, skip Z
            # If LSUR Z says bullish (overcrowded shorts) but price is FALLING, skip Z
            lsur_dulled = False
            if z_val is not None and price_chg_pct is not None:
                if z_val >= t_profile['z_bear'] and price_chg_pct > price_thresh:
                    lsur_dulled = True  # Z says sell but price going up
                elif z_val <= t_profile['z_bull'] and price_chg_pct < -price_thresh:
                    lsur_dulled = True  # Z says buy but price going down
            
            # ===== BULLISH confluence =====
            t_bull_env_score = 0
            t_bull_env_reasons = []
            t_bull_env_groups = set()
            t_bull_price_score = 0
            t_bull_price_reasons = []
            t_bull_price_groups = set()
            
            if z_val <= t_profile['z_bull'] and not lsur_dulled:
                t_bull_env_score += 1
                t_bull_env_reasons.append('Z')
                t_bull_env_groups.add('Sentiment')
            
            if cvd_now is not None and cvd_prev is not None and (cvd_now - cvd_prev) > 0:
                t_bull_env_score += 1
                t_bull_env_reasons.append('CVD↑')
                t_bull_env_groups.add('Momentum')
            
            atr_pct = (atr_now / price_close * 100) if (price_close and price_close > 0) else 1.0

            if price_chg_pct is not None and eff_oi_chg_pct is not None:
                if price_chg_pct > price_thresh and eff_oi_chg_pct > 0:
                    t_bull_env_score += 1
                    t_bull_env_reasons.append('OI↑P↑')
                    t_bull_env_groups.add('Momentum')
                elif price_chg_pct < -price_thresh and eff_oi_chg_pct < -5.0:
                    t_bull_env_score += 1
                    t_bull_env_reasons.append('OI去槓')
                    t_bull_env_groups.add('Momentum')
            
            if funding_now is not None and funding_now < t_profile['fr_bull']:
                discount = cvd_slope_extreme
                if eff_oi_chg_pct is not None:
                    if eff_oi_chg_pct > 0:
                        t_bull_env_score += 1.0 if not discount else 0.5
                        t_bull_env_reasons.append('FR-(OI↑)')
                    else:
                        t_bull_env_score += 0.5 if not discount else 0.25
                        t_bull_env_reasons.append('FR-(OI↓)')
                else:
                    t_bull_env_score += 1.0 if not discount else 0.5
                    t_bull_env_reasons.append('FR-')
                t_bull_env_groups.add('Sentiment')
            
            if rsi_now is not None and rsi_now < t_profile['rsi_bull'] and is_bull_pa:
                t_bull_price_score += 1
                t_bull_price_reasons.append(f'RSI{int(rsi_now)}')
                t_bull_price_groups.add('Price')
            
            if ema_fast_now is not None and ema_fast_now > 0 and price_close is not None and is_bull_pa:
                if current_regime.get('regime') == 'trending' and current_regime.get('direction') == 'up':
                    if price_bar and 'low' in price_bar:
                        low_ema_dist = (price_bar['low'] - ema_fast_now) / ema_fast_now * 100
                        ema200_ok = (ema200_now is None or price_close > ema200_now)
                        low_min = -max(1.2, atr_pct * 1.1)
                        low_max = max(0.35, atr_pct * 0.3)
                        if low_min <= low_ema_dist <= low_max and ema200_ok:
                            t_bull_price_score += 1
                            t_bull_price_reasons.append('EMA支撐↑')
                            t_bull_price_groups.add('Price')
                else:
                    ema_dist = (price_close - ema_fast_now) / ema_fast_now * 100
                    if ema_dist < -t_profile['ema_pct']:
                        t_bull_price_score += 1
                        t_bull_price_reasons.append('EMA↑')
                        t_bull_price_groups.add('Price')
            
            if bb_now is not None and bb_now < t_profile['bb_bull'] and is_bull_pa:
                t_bull_price_score += 1
                t_bull_price_reasons.append('BB↑')
                t_bull_price_groups.add('Price')
            
            # ===== BEARISH confluence =====
            t_bear_env_score = 0
            t_bear_env_reasons = []
            t_bear_env_groups = set()
            t_bear_price_score = 0
            t_bear_price_reasons = []
            t_bear_price_groups = set()
            
            if z_val >= t_profile['z_bear'] and not lsur_dulled:
                t_bear_env_score += 1
                t_bear_env_reasons.append('Z')
                t_bear_env_groups.add('Sentiment')
            
            if cvd_now is not None and cvd_prev is not None and (cvd_now - cvd_prev) < 0:
                t_bear_env_score += 1
                t_bear_env_reasons.append('CVD↓')
                t_bear_env_groups.add('Momentum')
            
            if price_chg_pct is not None and eff_oi_chg_pct is not None:
                if price_chg_pct < -price_thresh and eff_oi_chg_pct > 0:
                    t_bear_env_score += 1
                    t_bear_env_reasons.append('OI↑P↓')
                    t_bear_env_groups.add('Momentum')
                elif price_chg_pct > price_thresh and eff_oi_chg_pct < -5.0:
                    t_bear_env_score += 1
                    t_bear_env_reasons.append('OI去槓')
                    t_bear_env_groups.add('Momentum')
            
            if funding_now is not None and funding_now > t_profile['fr_bear']:
                discount = cvd_slope_extreme
                if eff_oi_chg_pct is not None:
                    if eff_oi_chg_pct > 0:
                        t_bear_env_score += 1.0 if not discount else 0.5
                        t_bear_env_reasons.append('FR+(OI↑)')
                    else:
                        t_bear_env_score += 0.5 if not discount else 0.25
                        t_bear_env_reasons.append('FR+(OI↓)')
                else:
                    t_bear_env_score += 1.0 if not discount else 0.5
                    t_bear_env_reasons.append('FR+')
                t_bear_env_groups.add('Sentiment')
            
            if rsi_now is not None and rsi_now > t_profile['rsi_bear'] and is_bear_pa:
                t_bear_price_score += 1
                t_bear_price_reasons.append(f'RSI{int(rsi_now)}')
                t_bear_price_groups.add('Price')
            
            if ema_fast_now is not None and ema_fast_now > 0 and price_close is not None and is_bear_pa:
                if current_regime.get('regime') == 'trending' and current_regime.get('direction') == 'down':
                    if price_bar and 'high' in price_bar:
                        high_ema_dist = (price_bar['high'] - ema_fast_now) / ema_fast_now * 100
                        ema200_ok = (ema200_now is None or price_close < ema200_now)
                        high_min = -max(0.35, atr_pct * 0.3)
                        high_max = max(1.2, atr_pct * 1.1)
                        if high_min <= high_ema_dist <= high_max and ema200_ok:
                            t_bear_price_score += 1
                            t_bear_price_reasons.append('EMA壓力↓')
                            t_bear_price_groups.add('Price')
                else:
                    ema_dist = (price_close - ema_fast_now) / ema_fast_now * 100
                    if ema_dist > t_profile['ema_pct']:
                        t_bear_price_score += 1
                        t_bear_price_reasons.append('EMA↓')
                        t_bear_price_groups.add('Price')
            
            if bb_now is not None and bb_now > t_profile['bb_bear'] and is_bear_pa:
                t_bear_price_score += 1
                t_bear_price_reasons.append('BB↓')
                t_bear_price_groups.add('Price')
            
            # ===== STRUCTURAL INDICATORS (Layer 1 & 2) =====
            # High-confidence inflection point detectors for major trend turning points.
            # They contribute to the Env score with a 'Structure' group (1.5pt weight).
            
            # --- Layer 1: Capitulation Detector ---
            # Bullish: OI crashed from recent peak + CVD accumulated negative + price stabilizing
            #   → Liquidation cascade exhausted, selling pressure absorbed = bottom forming
            # Bearish: OI crashed + CVD accumulated positive + price stabilizing from top
            #   → Blow-off top where longs got overleveraged then liquidated = top forming
            cap_oi_window = t_profile['cap_oi_window']
            cap_cvd_window = t_profile['cap_cvd_window']
            if i >= cap_oi_window and oi_by_time:
                oi_window_vals = []
                for k in range(i - cap_oi_window, i + 1):
                    ov = oi_by_time.get(times[k])
                    if ov is not None:
                        oi_window_vals.append(ov)
                
                if len(oi_window_vals) >= 3:
                    oi_peak = max(oi_window_vals[:-1])  # Peak in window excluding current bar
                    oi_current = oi_window_vals[-1]
                    oi_drop = (oi_current - oi_peak) / oi_peak * 100 if oi_peak > 0 else 0
                    
                    # CVD accumulation over the CVD window
                    cvd_window_vals = []
                    for k in range(max(0, i - cap_cvd_window), i + 1):
                        cv = cvd_by_time.get(times[k])
                        if cv is not None:
                            cvd_window_vals.append(cv)

                    has_cap_cvd = len(cvd_window_vals) >= 2 and any(v != cvd_window_vals[0] for v in cvd_window_vals)
                    cvd_accum = (cvd_window_vals[-1] - cvd_window_vals[0]) if has_cap_cvd else 0

                    # Bullish Capitulation: prior drop, OI crash, CVD dump (or absorption fallback if CVD missing), absorbed PA
                    cap_bull_flow_ok = (cvd_accum < 0) if has_cap_cvd else (price_bar is not None and price_bar['close'] >= price_bar['open'])
                    if (oi_drop <= t_profile['cap_oi_drop_pct'] and cap_bull_flow_ok
                            and price_chg_pct is not None and price_chg_pct < -t_profile['price_thresh']
                            and is_bull_pa):
                        t_bull_env_score += cap_weight_bull
                        t_bull_env_reasons.append('CAP↑')
                        t_bull_env_groups.add('Structure')

                    # Bearish Capitulation (inverse): prior rally, OI crash, CVD pump (or exhaustion fallback if CVD missing), bear PA
                    cap_bear_flow_ok = (cvd_accum > 0) if has_cap_cvd else (price_bar is not None and price_bar['close'] <= price_bar['open'])
                    if (oi_drop <= t_profile['cap_oi_drop_pct'] and cap_bear_flow_ok
                            and price_chg_pct is not None and price_chg_pct > t_profile['price_thresh']
                            and is_bear_pa):
                        t_bear_env_score += cap_weight_bear
                        t_bear_env_reasons.append('CAP↓')
                        t_bear_env_groups.add('Structure')
            
            # --- Layer 2: CVD Divergence ---
            # Bullish: Price makes Lower Low but CVD makes Higher Low → selling exhaustion
            # Bearish: Price makes Higher High but CVD makes Lower High → buying exhaustion
            div_window = t_profile['div_window']
            if i >= div_window and cvd_by_time:
                div_price_lows = []
                div_price_highs = []
                div_cvd_vals = []
                for k in range(i - div_window, i + 1):
                    pb = price_by_time.get(times[k])
                    cv = cvd_by_time.get(times[k])
                    if pb and cv is not None:
                        div_price_lows.append(pb['low'])
                        div_price_highs.append(pb['high'])
                        div_cvd_vals.append(cv)
                
                if len(div_price_lows) >= 4:
                    # Split window: first half vs second half to compare swing extremes
                    mid = len(div_price_lows) // 2
                    
                    first_price_low = min(div_price_lows[:mid])
                    second_price_low = min(div_price_lows[mid:])
                    first_cvd_min = min(div_cvd_vals[:mid])
                    second_cvd_min = min(div_cvd_vals[mid:])
                    
                    first_price_high = max(div_price_highs[:mid])
                    second_price_high = max(div_price_highs[mid:])
                    first_cvd_max = max(div_cvd_vals[:mid])
                    second_cvd_max = max(div_cvd_vals[mid:])
                    
                    # Bullish CVD Divergence: Price Lower Low + CVD Higher Low + lowest low in last 2 bars + bull PA
                    if (second_price_low < first_price_low and second_cvd_min > first_cvd_min
                            and min(div_price_lows[-2:]) == second_price_low and is_bull_pa):
                        t_bull_env_score += div_weight_bull
                        t_bull_env_reasons.append('DIV↑')
                        t_bull_env_groups.add('Structure')
                    
                    # Bearish CVD Divergence: Price Higher High + CVD Lower High + highest high in last 2 bars + bear PA
                    if (second_price_high > first_price_high and second_cvd_max < first_cvd_max
                            and max(div_price_highs[-2:]) == second_price_high and is_bear_pa):
                        t_bear_env_score += div_weight_bear
                        t_bear_env_reasons.append('DIV↓')
                        t_bear_env_groups.add('Structure')

            # --- State Machine Update (Setup window) ---
            effective_setup_window = 1 if (timeframe == '1h' and current_regime.get('regime') == 'ranging') else SETUP_WINDOW

            if setup_symmetry:
                prev_bull_timer = bull_setup_timer
                prev_bull_score = bull_setup_env_score if prev_bull_timer > 0 else 0
                prev_bull_reasons = list(bull_setup_env_reasons) if prev_bull_timer > 0 else []
                prev_bull_groups = set(bull_setup_env_groups) if prev_bull_timer > 0 else set()

                prev_bear_timer = bear_setup_timer
                prev_bear_score = bear_setup_env_score if prev_bear_timer > 0 else 0
                prev_bear_reasons = list(bear_setup_env_reasons) if prev_bear_timer > 0 else []
                prev_bear_groups = set(bear_setup_env_groups) if prev_bear_timer > 0 else set()

                # Independent Bull candidate update (preserve higher remembered score within window)
                if t_bull_env_score >= 1.0:
                    if prev_bull_timer > 1 and prev_bull_score > t_bull_env_score:
                        next_bull_timer = prev_bull_timer - 1
                        next_bull_score = prev_bull_score
                        next_bull_reasons = prev_bull_reasons
                        next_bull_groups = prev_bull_groups
                    else:
                        next_bull_timer = effective_setup_window
                        next_bull_score = t_bull_env_score
                        next_bull_reasons = list(t_bull_env_reasons)
                        next_bull_groups = set(t_bull_env_groups)
                else:
                    next_bull_timer = max(0, prev_bull_timer - 1)
                    if next_bull_timer > 0:
                        next_bull_score = prev_bull_score
                        next_bull_reasons = prev_bull_reasons
                        next_bull_groups = prev_bull_groups
                    else:
                        next_bull_score = 0
                        next_bull_reasons = []
                        next_bull_groups = set()

                # Independent Bear candidate update (preserve higher remembered score within window)
                if t_bear_env_score >= 1.0:
                    if prev_bear_timer > 1 and prev_bear_score > t_bear_env_score:
                        next_bear_timer = prev_bear_timer - 1
                        next_bear_score = prev_bear_score
                        next_bear_reasons = prev_bear_reasons
                        next_bear_groups = prev_bear_groups
                    else:
                        next_bear_timer = effective_setup_window
                        next_bear_score = t_bear_env_score
                        next_bear_reasons = list(t_bear_env_reasons)
                        next_bear_groups = set(t_bear_env_groups)
                else:
                    next_bear_timer = max(0, prev_bear_timer - 1)
                    if next_bear_timer > 0:
                        next_bear_score = prev_bear_score
                        next_bear_reasons = prev_bear_reasons
                        next_bear_groups = prev_bear_groups
                    else:
                        next_bear_score = 0
                        next_bear_reasons = []
                        next_bear_groups = set()

                # Order-independent symmetric opponent cancellation:
                # Only cancel an active setup when the opposing bar is strictly stronger
                # AND carries substantive opposing pressure if cancelling a Structure setup.
                bear_cancels_bull = (
                    t_bear_env_score >= 1.0
                    and next_bull_timer > 0
                    and t_bear_env_score > next_bull_score
                    and (('Structure' not in next_bull_groups) or ('Structure' in t_bear_env_groups) or t_bear_env_score >= 2.0)
                )
                bull_cancels_bear = (
                    t_bull_env_score >= 1.0
                    and next_bear_timer > 0
                    and t_bull_env_score > next_bear_score
                    and (('Structure' not in next_bear_groups) or ('Structure' in t_bull_env_groups) or t_bull_env_score >= 2.0)
                )

                if bear_cancels_bull:
                    next_bull_timer = 0
                    next_bull_score = 0
                    next_bull_reasons = []
                    next_bull_groups = set()
                if bull_cancels_bear:
                    next_bear_timer = 0
                    next_bear_score = 0
                    next_bear_reasons = []
                    next_bear_groups = set()

                bull_setup_timer = next_bull_timer
                bull_setup_env_score = next_bull_score
                bull_setup_env_reasons = next_bull_reasons
                bull_setup_env_groups = next_bull_groups

                bear_setup_timer = next_bear_timer
                bear_setup_env_score = next_bear_score
                bear_setup_env_reasons = next_bear_reasons
                bear_setup_env_groups = next_bear_groups
            else:
                if t_bull_env_score >= 1.0:
                    bull_setup_timer = effective_setup_window
                    bull_setup_env_score = t_bull_env_score
                    bull_setup_env_reasons = list(t_bull_env_reasons)
                    bull_setup_env_groups = set(t_bull_env_groups)
                    bear_setup_timer = 0
                elif bull_setup_timer > 0:
                    bull_setup_timer -= 1

                if t_bear_env_score >= 1.0:
                    bear_setup_timer = effective_setup_window
                    bear_setup_env_score = t_bear_env_score
                    bear_setup_env_reasons = list(t_bear_env_reasons)
                    bear_setup_env_groups = set(t_bear_env_groups)
                    bull_setup_timer = 0
                elif bear_setup_timer > 0:
                    bear_setup_timer -= 1

            # --- Confluence Unification ---
            eff_bull_price_score = min(t_bull_price_score, float(price_group_cap)) if price_group_cap is not None else t_bull_price_score
            eff_bear_price_score = min(t_bear_price_score, float(price_group_cap)) if price_group_cap is not None else t_bear_price_score

            bull_score = 0
            bull_reasons = []
            bull_groups = set()
            if price_only_mode:
                if t_bull_price_score >= 2.0:
                    bull_score = t_bull_price_score
                    bull_groups = set(t_bull_price_groups)
                    bull_reasons = list(t_bull_price_reasons)
            elif bull_setup_timer > 0 and t_bull_price_score >= 1.0:
                bull_score = bull_setup_env_score + eff_bull_price_score
                bull_groups = bull_setup_env_groups.union(t_bull_price_groups)
                bull_reasons = bull_setup_env_reasons + t_bull_price_reasons

            bear_score = 0
            bear_reasons = []
            bear_groups = set()
            if price_only_mode:
                if t_bear_price_score >= 2.0:
                    bear_score = t_bear_price_score
                    bear_groups = set(t_bear_price_groups)
                    bear_reasons = list(t_bear_price_reasons)
            elif bear_setup_timer > 0 and t_bear_price_score >= 1.0:
                bear_score = bear_setup_env_score + eff_bear_price_score
                bear_groups = bear_setup_env_groups.union(t_bear_price_groups)
                bear_reasons = bear_setup_env_reasons + t_bear_price_reasons

            # --- Regime tag for signal text ---
            regime_tag = 'T' if current_regime.get('regime') == 'trending' else 'R'

            # --- Layer 3: MTF Confirmation (Loose Mode) ---
            # Strict candle-close causal alignment:
            #   t_htf + htf_sec <= t + tf_sec  <=>  t_htf <= t + tf_sec - htf_sec
            htf_regime_ok_bull = True
            htf_regime_ok_bear = True
            if htf_regime_times:
                htf_cutoff = (t + tf_sec - htf_sec) if mtf_close_aligned else t
                idx_htf = bisect.bisect_right(htf_regime_times, htf_cutoff) - 1
                if idx_htf >= 0:
                    htf = htf_regime_list[idx_htf]
                    if htf.get('regime') == 'trending' and htf.get('direction') == 'down':
                        htf_regime_ok_bull = False  # 4h strong downtrend → block reversion/breakout BUY
                    if htf.get('regime') == 'trending' and htf.get('direction') == 'up':
                        htf_regime_ok_bear = False  # 4h strong uptrend → block reversion/breakdown SELL

            # MTF tag appended to signal text when filter is active
            mtf_tag = "[4h✓]" if htf_regime_times else ""
            
            # --- MACD Momentum ---
            macd_now = macd_by_time.get(t)
            macd_prev = macd_by_time.get(times[i - 1])
            macd_rising = (macd_now is not None and macd_prev is not None and macd_now['hist'] > macd_prev['hist'])
            macd_falling = (macd_now is not None and macd_prev is not None and macd_now['hist'] < macd_prev['hist'])

            prev_bar_1 = price_by_time.get(times[i - 1], {})
            prev_bar_2 = price_by_time.get(times[i - 2], {}) if i >= 2 else None
            prev_close_1 = prev_bar_1.get('close') if isinstance(prev_bar_1, dict) else None
            prev_close_2 = prev_bar_2.get('close') if isinstance(prev_bar_2, dict) else None

            # === TRACK 3: BREAKOUT ENGINE (🚀) ===
            is_breakout_bull = False
            bull_breakout_reasons = []
            is_breakout_bear = False
            bear_breakout_reasons = []

            donchian_now = donchian_by_time.get(t)
            donchian_prev = donchian_by_time.get(times[i - 1]) if i >= 1 else None

            if donchian_now and donchian_prev and price_bar and i >= 1:
                is_trending = (current_regime.get('regime') == 'trending')
                if price_only_mode:
                    vol_now = float(price_bar.get('volume') or 0.0)
                    vol_avg = vol_sma20_by_time.get(t, 0.0)
                    vol_ok = (vol_now >= vol_avg) if (vol_now > 0 and vol_avg > 0) else True
                    cvd_confirm_bull = (price_bar['close'] > price_bar['open']) and vol_ok
                    cvd_confirm_bear = (price_bar['close'] < price_bar['open']) and vol_ok
                    oi_ok = True
                    flow_tag_bull = 'VOL↑'
                    flow_tag_bear = 'VOL↓'
                elif cvd_active:
                    cvd_confirm_bull = (cvd_now > cvd_prev)
                    cvd_confirm_bear = (cvd_now < cvd_prev)
                    oi_ok = True
                    if timeframe in ('15m', '1h'):
                        oi_ok = (eff_oi_chg_pct is not None and eff_oi_chg_pct > 0)
                    flow_tag_bull = 'CVD↑'
                    flow_tag_bear = 'CVD↓'
                else:
                    # Graceful degradation when CVD is missing or stagnant
                    vol_now = float(price_bar.get('volume') or 0.0)
                    vol_avg = vol_sma20_by_time.get(t, 0.0)
                    vol_ok = (vol_now >= vol_avg) if (vol_now > 0 and vol_avg > 0) else True
                    cvd_confirm_bull = (price_bar['close'] > price_bar['open']) and vol_ok
                    cvd_confirm_bear = (price_bar['close'] < price_bar['open']) and vol_ok
                    oi_ok = True
                    if timeframe in ('15m', '1h') and eff_oi_chg_pct is not None:
                        oi_ok = (eff_oi_chg_pct > 0)
                    flow_tag_bull = 'VOL↑'
                    flow_tag_bear = 'VOL↓'

                # Bullish Breakout (Strict first-bar cross + trend/momentum)
                if (price_bar['close'] > donchian_now['upper'] and
                    prev_close_1 is not None and prev_close_1 <= donchian_prev['upper'] and
                    is_trending and
                    macd_rising and
                    cvd_confirm_bull and
                    is_bull_pa and
                    oi_ok and
                    htf_regime_ok_bull):
                    is_breakout_bull = True
                    bull_breakout_reasons.append('DONCHIAN')
                    bull_breakout_reasons.append('MACD↑')
                    bull_breakout_reasons.append(flow_tag_bull)
                    if (not price_only_mode) and eff_oi_chg_pct is not None and eff_oi_chg_pct > 0:
                        bull_breakout_reasons.append('OI↑')

                # Bearish Breakdown (Strict first-bar cross + trend/momentum)
                elif (price_bar['close'] < donchian_now['lower'] and
                      prev_close_1 is not None and prev_close_1 >= donchian_prev['lower'] and
                      is_trending and
                      macd_falling and
                      cvd_confirm_bear and
                      is_bear_pa and
                      oi_ok and
                      htf_regime_ok_bear):
                    is_breakout_bear = True
                    bear_breakout_reasons.append('DONCHIAN')
                    bear_breakout_reasons.append('MACD↓')
                    bear_breakout_reasons.append(flow_tag_bear)
                    if (not price_only_mode) and eff_oi_chg_pct is not None and eff_oi_chg_pct > 0:
                        bear_breakout_reasons.append('OI↑')

            # --- Confluence Validation & Cooldown Gating ---
            if price_only_mode:
                is_bull_valid = (bull_score >= 2.0)
                is_bear_valid = (bear_score >= 2.0)
            else:
                is_bull_valid = (bull_score >= bull_threshold and len(bull_groups) >= 2)
                is_bear_valid = (bear_score >= bear_threshold and len(bear_groups) >= 2)

            bull_emitted = False
            allow_breakout_bull = is_breakout_bull and (i - last_bull_idx) >= (COOLDOWN * 2)
            allow_reversion_bull = is_bull_valid and (i - last_bull_idx) >= COOLDOWN

            allow_breakout_bear = is_breakout_bear and (i - last_bear_idx) >= (COOLDOWN * 2)
            allow_reversion_bear = is_bear_valid and (i - last_bear_idx) >= COOLDOWN

            # --- Extreme Inflection Definitions ---
            is_extreme_bottom = (
                'Structure' in bull_groups and
                rsi_now is not None and rsi_now < 28 and
                bb_now is not None and bb_now < 0.05 and
                bull_score >= bull_threshold + 1.5
            )

            is_extreme_top = (
                'Structure' in bear_groups and
                rsi_now is not None and rsi_now > 72 and
                bb_now is not None and bb_now > 0.95 and
                bear_score >= bear_threshold + 1.5
            )

            # --- Macro Trend Structural Guard (EMA50 / EMA200 alignment) ---
            is_bull_macro_trend = (
                price_close is not None and ema50_now is not None and ema200_now is not None
                and price_close > ema50_now > ema200_now
            )
            is_bear_macro_trend = (
                price_close is not None and ema50_now is not None and ema200_now is not None
                and price_close < ema50_now < ema200_now
            )

            if APPLY_DIRECTIONAL_PROTECTION and not single_trend_guard:
                # In strong bear macro structure (close < ema50 < ema200), bullish reversion requires Structure or extreme bottom
                if allow_reversion_bull and is_bear_macro_trend and not is_extreme_bottom:
                    allow_reversion_bull = False

                # In strong bull macro structure (close > ema50 > ema200), bearish reversion strictly requires Structure or extreme top
                if allow_reversion_bear and is_bull_macro_trend and not is_extreme_top:
                    allow_reversion_bear = False

            # --- 1h/15m Bullish Structure Protection (legacy redundant guard, bypassed when single_trend_guard=True) ---
            if not single_trend_guard:
                prev_24_idx = max(0, i - 24)
                ema200_prev_24 = ema_slow_by_time.get(times[prev_24_idx])
                ema200_rising = (ema200_now is not None and ema200_prev_24 is not None and ema200_now > ema200_prev_24)

                if timeframe in ('15m', '1h') and APPLY_DIRECTIONAL_PROTECTION:
                    is_bull_structure_1h = (
                        (price_close is not None and ema200_now is not None and price_close > ema200_now and ema200_rising)
                        or (bool(htf_regime_times) and not htf_regime_ok_bear)
                    )
                    if is_bull_structure_1h and not is_extreme_top:
                        allow_reversion_bear = False

            # --- SIGNAL EMISSION ---
            bull_emitted = False
            if allow_breakout_bull or allow_reversion_bull:
                blocked_bull = False
                if not is_extreme_bottom:
                    if APPLY_DIRECTIONAL_PROTECTION and current_regime.get('no_long', False):
                        blocked_bull = True
                    elif not htf_regime_ok_bull:
                        blocked_bull = True

                if not blocked_bull:
                    if allow_breakout_bull:
                        markers.append({
                            "time": t,
                            "position": "belowBar",
                            "color": "#0ea5e9",  # Distinct color for Breakout
                            "shape": "arrowUp",
                            "text": f"🚀 [BREAKOUT] {'+'.join(bull_breakout_reasons)}",
                            "score": 7,
                            "direction": "bullish",
                            "strategy_type": "breakout"
                        })
                        last_bull_idx = i
                        bull_emitted = True
                    elif allow_reversion_bull:
                        markers.append({
                            "time": t,
                            "position": "belowBar",
                            "color": "#22c55e",
                            "shape": "arrowUp",
                            "text": f"⚡({len(bull_groups)}G) {bull_score:g}/10 [{regime_tag}]{mtf_tag} {'+'.join(bull_reasons)}",
                            "score": bull_score,
                            "direction": "bullish",
                            "strategy_type": "reversion"
                        })
                        last_bull_idx = i
                        bull_emitted = True

            if (allow_breakout_bear or allow_reversion_bear) and not bull_emitted:
                blocked_bear = False
                if not is_extreme_top:
                    if APPLY_DIRECTIONAL_PROTECTION and current_regime.get('no_short', False):
                        blocked_bear = True
                    elif not htf_regime_ok_bear:
                        blocked_bear = True

                if not blocked_bear:
                    if allow_breakout_bear:
                        markers.append({
                            "time": t,
                            "position": "aboveBar",
                            "color": "#f97316",  # Orange for Breakdown short
                            "shape": "arrowDown",
                            "text": f"🚀 [BREAKDOWN] {'+'.join(bear_breakout_reasons)}",
                            "score": 7,
                            "direction": "bearish",
                            "strategy_type": "breakout"
                        })
                        last_bear_idx = i
                    elif allow_reversion_bear:
                        markers.append({
                            "time": t,
                            "position": "aboveBar",
                            "color": "#ef4444",
                            "shape": "arrowDown",
                            "text": f"⚡({len(bear_groups)}G) {bear_score:g}/10 [{regime_tag}]{mtf_tag} {'+'.join(bear_reasons)}",
                            "score": bear_score,
                            "direction": "bearish",
                            "strategy_type": "reversion"
                        })
                        last_bear_idx = i
        
        # Tag archetypes and apply min_score & allowed_types filters
        filtered_markers = []
        allowed_set = {t.lower().strip() for t in allowed_types} if allowed_types is not None else None

        for m in markers:
            strat_type = m.get('strategy_type', '')
            text = m.get('text', '')
            score = float(m.get('score', 0.0))

            is_breakout = (strat_type == 'breakout') or ('BREAKOUT' in text) or ('🚀' in text)
            is_structure = (not is_breakout) and ('CAP' in text or 'DIV' in text)
            
            if is_breakout:
                archetype = 'breakout'
            elif is_structure:
                archetype = 'structure'
            else:
                archetype = 'reversion'
            
            m['archetype'] = archetype

            if min_score > 0.0 and score < min_score:
                continue

            if allowed_set is not None and archetype not in allowed_set:
                continue

            filtered_markers.append(m)

        return filtered_markers, latest_regime

    @staticmethod
    def calculate_composite_score(
        price_data: List[Dict],
        lsur_z_aligned: List[Dict],
        cvd_aligned: List[Dict],
        funding_aligned: List[Dict],
        rsi_aligned: List[Dict] = None,
        ema_fast_aligned: List[Dict] = None,
        bb_pctb_aligned: List[Dict] = None,
        oi_aligned: List[Dict] = None,
        timeframe: str = '1h',
        symbol: str = 'BTC/USDT',
        use_dynamic_profiles: bool = True
    ) -> List[Dict]:
        """
        Calculates the Market Pulse (Composite Score) from 0 to 100 continuously.
        0-20: Extreme Bullish
        40-60: Neutral
        80-100: Extreme Bearish
        """
        if not price_data:
            return []
            
        # Simplified profiles for continuous scoring bounds
        PROFILES = {
            '15m': {'rsi': (20, 80), 'fr': (-0.006, 0.012), 'bb': (0, 1.0), 'z': (-1.8, 1.8), 'ema': 0.6},
            '1h':  {'rsi': (25, 75), 'fr': (-0.004, 0.010), 'bb': (0, 1.0), 'z': (-1.5, 1.5), 'ema': 1.2},
            '4h':  {'rsi': (30, 70), 'fr': (-0.003, 0.008), 'bb': (0, 1.0), 'z': (-1.2, 1.2), 'ema': 2.5},
            '1d':  {'rsi': (35, 65), 'fr': (-0.002, 0.006), 'bb': (0, 1.0), 'z': (-1.0, 1.0), 'ema': 4.0},
        }
        P = PROFILES.get(timeframe, PROFILES['1h']).copy()

        if use_dynamic_profiles:
            is_midcap = any(s in symbol.upper() for s in ['SOL', 'ETH'])
            is_alt = any(s in symbol.upper() for s in ['HYPE', 'CC'])
            
            if is_midcap:
                P['fr'] = (P['fr'][0]*1.5, P['fr'][1]*1.5)
                P['rsi'] = (P['rsi'][0]-5, P['rsi'][1]+5)
            elif is_alt:
                P['fr'] = (P['fr'][0]*2.5, P['fr'][1]*2.5)
                P['rsi'] = (P['rsi'][0]-10, P['rsi'][1]+10)
                P['ema'] *= 2.0

        # Build lookup dicts
        z_by_time = {item['time']: item['value'] for item in lsur_z_aligned}
        cvd_by_time = {item['time']: item['value'] for item in cvd_aligned}
        funding_by_time = {item['time']: item['value'] for item in funding_aligned}
        rsi_by_time = {item['time']: item['value'] for item in (rsi_aligned or [])}
        ema_fast_by_time = {item['time']: item['value'] for item in (ema_fast_aligned or [])}
        bb_by_time = {item['time']: item['value'] for item in (bb_pctb_aligned or [])}
        oi_by_time = {item['time']: item['value'] for item in (oi_aligned or [])}
        price_by_time = {p['time']: p for p in price_data}
        times = [p['time'] for p in price_data]

        scores = []
        lookback = 3

        def normalize(val, min_val, max_val, clamp=True):
            if val is None: return 0.5
            n = (val - min_val) / (max_val - min_val) if max_val != min_val else 0.5
            return max(0.0, min(1.0, n)) if clamp else n

        for i in range(lookback, len(times)):
            t = times[i]
            
            # --- 1. LSUR Z-Score (15%) ---
            z_val = z_by_time.get(t)
            s_z = normalize(z_val, P['z'][0], P['z'][1])
            
            # --- 2. CVD Momentum (20%) ---
            cvd_now = cvd_by_time.get(t)
            cvd_prev = cvd_by_time.get(times[i - 1])
            s_cvd = 0.5
            if cvd_now is not None and cvd_prev is not None:
                # Approximate normalization: if CVD has moved significantly
                # We use a recent range to estimate
                if i >= 10:
                    cvd_range_vals = [cvd_by_time.get(times[k], 0) for k in range(i-10, i+1)]
                    c_min, c_max = min(cvd_range_vals), max(cvd_range_vals)
                    c_delta = cvd_now - cvd_prev
                    c_range = max(c_max - c_min, 1)
                    # Normalize slope to roughly 0-1 where <0 is bullish(c_delta<0 means selling pressure, meaning bearish. WAIT: higher score = bearish)
                    # if cvd drops (selling pressure), score should be higher (bearish)
                    s_cvd = normalize(-c_delta, -c_range/2, c_range/2) 
            
            # --- 3. RSI (10%) ---
            rsi_val = rsi_by_time.get(t)
            s_rsi = normalize(rsi_val, P['rsi'][0], P['rsi'][1])
            
            # --- 4. Funding Rate (15%) ---
            fr_val = funding_by_time.get(t)
            s_fr = normalize(fr_val, P['fr'][0], P['fr'][1])
            
            # --- 5. EMA Zone Dist (15%) ---
            ema_val = ema_fast_by_time.get(t)
            price_bar = price_by_time.get(t)
            s_ema = 0.5
            if ema_val is not None and price_bar is not None:
                dist_pct = (price_bar['close'] - ema_val) / ema_val * 100
                s_ema = normalize(dist_pct, -P['ema'], P['ema'])
                
            # --- 6. Bollinger %B (10%) ---
            bb_val = bb_by_time.get(t)
            s_bb = normalize(bb_val, P['bb'][0], P['bb'][1])
            
            # --- 7. OI x Price Divergence (15%) ---
            # Approximated continuously:
            oi_now = oi_by_time.get(t)
            oi_prev = oi_by_time.get(times[i - lookback])
            price_prev = price_by_time.get(times[i - lookback])
            s_oi = 0.5
            if oi_now and oi_prev and oi_prev > 0 and price_bar and price_prev:
                oi_chg = (oi_now - oi_prev) / oi_prev * 100
                p_chg = (price_bar['close'] - price_prev['close']) / price_prev['close'] * 100
                
                # If price drops and OI rises (bearish buildup) -> score higher
                # If price rises and OI rises (bullish buildup) -> score lower
                if p_chg < -P['ema']/2 and oi_chg > 0:
                    s_oi = 0.8
                elif p_chg > P['ema']/2 and oi_chg > 0:
                    s_oi = 0.2
                elif oi_chg < -4.0: # Huge deleverage is neutral/reversal
                    s_oi = 0.5

            # Weighted sum
            w_z = 0.15 * s_z
            w_cvd = 0.20 * s_cvd
            w_rsi = 0.10 * s_rsi
            w_fr = 0.15 * s_fr
            w_ema = 0.15 * s_ema
            w_bb = 0.10 * s_bb
            w_oi = 0.15 * s_oi
            
            total = (w_z + w_cvd + w_rsi + w_fr + w_ema + w_bb + w_oi) * 100
            
            scores.append({
                'time': t,
                'value': round(total, 1)
            })

        return scores
