from sqlalchemy import Column, String, Float, DateTime, Integer, Boolean, JSON, PrimaryKeyConstraint
from .database import Base

class MarketDataPoint(Base):
    """
    Unified table for storing OHLCV + Metric data for signals.
    Composite primary key: (exchange, symbol, timeframe, timestamp)
    """
    __tablename__ = "market_data_points"

    timestamp = Column(DateTime(timezone=True), nullable=False)
    exchange = Column(String(20), nullable=False)     # e.g., 'binance', 'okx'
    symbol = Column(String(20), nullable=False)       # e.g., 'BTC/USDT'
    timeframe = Column(String(10), nullable=False)    # e.g., '15m', '1h', '4h', '1d'

    # OHLCV data
    open = Column(Float, nullable=True)
    high = Column(Float, nullable=True)
    low = Column(Float, nullable=True)
    close = Column(Float, nullable=True)
    volume = Column(Float, nullable=True)

    # Core indicator metrics
    open_interest = Column(Float, nullable=True)      # Absolute OI
    long_short_ratio = Column(Float, nullable=True)   # LS ratio (accounts/volume based)
    top_ls_position_ratio = Column(Float, nullable=True)  # Binance Top 20% Traders Position L/S Ratio
    taker_buy_vol = Column(Float, nullable=True)      # For CVD calculation
    taker_sell_vol = Column(Float, nullable=True)     # For CVD calculation

    __table_args__ = (
        PrimaryKeyConstraint('exchange', 'symbol', 'timeframe', 'timestamp'),
    )


class FundingRate(Base):
    """
    Funding rates are updated generally every 8 hours, independently of our main OHLCV timeframes.
    """
    __tablename__ = "funding_rates"

    timestamp = Column(DateTime(timezone=True), nullable=False)
    exchange = Column(String(20), nullable=False)
    symbol = Column(String(20), nullable=False)

    funding_rate = Column(Float, nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint('exchange', 'symbol', 'timestamp'),
    )


class NotificationSetting(Base):
    """
    Singleton row (id=1) storing persistent Telegram notification configuration
    so container restarts never reset toggles or monitored symbols.
    """
    __tablename__ = "notification_settings"

    id = Column(Integer, primary_key=True, default=1)
    enabled = Column(Boolean, nullable=False, default=True)
    monitored_symbols = Column(JSON, nullable=False)
    enable_mtf_filter = Column(Boolean, nullable=False, default=True)
    enable_protection = Column(Boolean, nullable=False, default=True)
    allow_intraday_prealert = Column(Boolean, nullable=False, default=False)
    enable_v8_alerts = Column(Boolean, nullable=False, default=True)
    enable_macro_cycle_alerts = Column(Boolean, nullable=False, default=True)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class NotifiedSignal(Base):
    """
    Durable audit log & deduplication ledger for every Telegram signal successfully
    dispatched across legacy_v8 and macro_cycle modes, used both to prevent repeat
    alerts after restarts and to track causal forward-test performance.
    """
    __tablename__ = "notified_signals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    dedup_key = Column(String(160), nullable=False, unique=True, index=True)
    strategy_mode = Column(String(20), nullable=False, index=True)
    symbol = Column(String(20), nullable=False, index=True)
    timeframe = Column(String(10), nullable=False)
    signal_time = Column(DateTime(timezone=True), nullable=False, index=True)
    sent_at = Column(DateTime(timezone=True), nullable=False)
    direction = Column(String(16), nullable=False)
    signal_type = Column(String(64), nullable=False)
    archetype = Column(String(64), nullable=True)
    score = Column(Float, nullable=True)
    entry_price = Column(Float, nullable=False)
    base_stop = Column(Float, nullable=True)
    realized_pnl_pct = Column(Float, nullable=True)
    signal_text = Column(String(255), nullable=True)
    is_prealert = Column(Boolean, nullable=False, default=False)
    correlation_warning = Column(Boolean, nullable=False, default=False)
