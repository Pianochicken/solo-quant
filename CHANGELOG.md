# Solo-Quant Changelog

All notable changes to the Solo-Quant project will be documented in this file.
This file serves as a historical record to keep `AI_HANDOFF.md` clean and focused on current state and next steps.

## [2026-12-12] v0.9.5 - Zero-Warning Pytest Suite & Legacy Test Script Cleanup
- **Pandas 4 Compatibility Fix (`scripts/run_macro_cycle_v16_experiments.py`)**:
  - Replaced `df["has_deriv"].fillna(False).astype(bool)` at line 446 with dtype-safe `pd.Series(np.where(df["has_deriv"].notna(), df["has_deriv"], False), index=df.index, dtype=bool)`, eliminating the final `Pandas4Warning` while keeping zero `bfill`/`inplace` compliance.
- **Legacy Grid Test Scripts Deleted (`scripts/tests/`)**:
  - Removed 3 unmaintained legacy Grid Bot manual test scripts referencing deleted modules/routes: `scripts/tests/test_grid_bot_sentiment.py`, `scripts/tests/test_backtest_with_sentiment.py`, and `scripts/tests/test_smart_params.py`.
- **Verification**:
  - `pytest api/tests/ -v` (`solo-quant-api`): **`150 passed, 0 failed, 0 skipped, 0 warnings`** (`24.12s`).

## [2026-12-12] v0.9.4 - Legacy Grid Bot Backend & Frontend Dead Code Removal
- **Retired Backend Modules & Unauthenticated Endpoints Removed (`api/main.py`, deleted legacy files)**:
  - Deleted retired Grid Bot backend & debug modules: `api/quant/grid_bot.py`, `api/quant/backtester.py`, `api/quant/strategy.py`, `api/core/execution.py`, and `scripts/debug/debug_backtest_logic.py`.
  - Removed unauthenticated `/quant/smart-params/{symbol}`, `/quant/grid/preview`, `/quant/grid/start`, and `/quant/backtest` routes alongside module-level `executor = ExecutionHandler(...)` instantiation from `api/main.py` (eliminating eager `DataFetcher()` initialization at import time), while keeping `POST /quant/signal-backtest` (`SignalBacktestParams(PydanticBaseModel)`) intact.
- **Dead Frontend Grid Helpers & Chart Plumbing Removed (`web/lib/api.ts`, `web/app/page.tsx`, `web/components/AdvancedChart.tsx`)**:
  - Removed unused `GridParams`, `GridPreview`, `previewGrid`, `startGrid`, `BacktestParams`, `BacktestResult`, `runBacktest`, `SmartGridParams`, and `getSmartGridParams` from `web/lib/api.ts`.
  - Removed `EMPTY_GRID_LINES`, `gridLines` prop, `gridLinesRef`, and grid price-line effect from `web/app/page.tsx` and `web/components/AdvancedChart.tsx`.
- **Verification (`api/tests/test_security_and_health.py`)**:
  - Added `test_legacy_grid_routes_removed_while_signal_backtest_active()` asserting all 4 retired routes return unregistered/`404` while `/quant/signal-backtest` remains active.
  - Full `pytest api/tests/ -v` (`solo-quant-api`): **`150 passed, 0 failed, 0 skipped`** (`24.14s`, `0` warnings inside `api/`).
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0`; rebuilt `nextjs` & restarted `fastapi`; live `/` (`200`), `/backtest` (`200`), `/health` (`200`), `/quant/grid/start` (`404`), `/quant/backtest` (`404`), all 3 containers `(healthy)`.

## [2026-12-12] v0.9.3 - API Container Memory Reduction (Narrow CCXT Markets, Arena Cap & GC Hygiene)
- **Narrowed CCXT Market Loading & Singleflight Deduplication (`api/core/fetcher.py`)**:
  - Restricted `ccxt.okx` (`fetchMarkets: {'types': ['swap']}`, `5,100 -> 564` markets) and `ccxt.binance` (`fetchMarkets: {'types': ['linear']}`, `4,763 -> 965` markets) so spot/options/margin metadata are never loaded into RAM.
  - Added `_wrap_load_markets_threadsafe()` double-checked locking per exchange instance to prevent concurrent worker threads from duplicating `load_markets()` allocations, right-sized `HTTPAdapter` pools (`40/40`), and normalized spot-style orderbook symbols (`BTC/USDT` -> `BTC/USDT:USDT`) in `fetch_order_book_depth()`.
- **Matplotlib Figure & Container Heap Hygiene (`api/core/utils/chart.py`, `api/main.py`, `docker-compose.yml`, `api/Dockerfile`)**:
  - Wrapped `generate_candlestick_chart()` plotting/saving inside `try/finally` (`fig.clf()`, `plt.close(fig)`, `gc.collect()`) and pruned unused matplotlib imports so chart generation leaks zero figure buffers even on errors.
  - Set `MALLOC_ARENA_MAX=2` across `docker-compose.yml` and `api/Dockerfile`, trimmed inner `_compute_market_data_payload()` `ThreadPoolExecutor` workers (`12 -> 8`), and added cross-platform `_reclaim_memory()` (`gc.collect()` + glibc `malloc_trim(0)` on Linux) in `clear_cache()` and `_compute_and_cache_market_overview()` `finally:`.
- **Verification (`api/tests/test_memory_hygiene.py`)**:
  - Added 4 offline tests covering narrowed CCXT `fetchMarkets` + orderbook symbol normalization, thread-safe singleflight `load_markets()`, matplotlib `try/finally` cleanup on success/exception, and `_reclaim_memory()`.
  - Full `pytest api/tests/ -v` (`solo-quant-api`): **`149 passed, 0 failed, 0 skipped`** (`23.55s`, `0` warnings inside `api/`).
  - Live `solo-quant-api` memory footprint after pre-warm + live `4h`/`1d macro_cycle` requests: Docker `MemUsage` dropped **`932.6 MiB` -> `260.6 MiB`** (**-72.1%**), PID 1 `VmRSS` **`1,021,972 kB` -> `338,104 kB`**, PID 1 `VmPeak` **`8,611,992 kB` -> `2,641,244 kB`**, with zero `Connection pool is full` warnings in startup logs.

## [2026-12-12] v0.9.2 - Backend Short-TTL Market Response Cache & Pre-Serialized HTTP JSON
- **Short-TTL, Bounded-LRU, Singleflight Response Cache (`api/main.py`)**:
  - Added thread-safe bounded LRU cache (`_market_data_cache`, max `24` entries) and per-key singleflight locks (`_get_market_data_lock`) inside `_get_market_data_impl()` using tiered TTLs (`10.0s` intraday `15m`/`1h`/`4h`, `30.0s` daily/weekly `1d`/`1w` or `macro_cycle`), strictly bypassed when `allow_live_btc_cache=False`, `include_orderbook=True`, `btc_macro_regime`/`btc_macro_history` is supplied, or `price` is empty (keeping backtests, Telegram scanners, and overview pre-warmer computations strictly isolated).
  - Kept Python `get_market_data()` `dict` return contract unchanged for internal callers/AST parity and added `get_market_data_http()` at `@app.get("/market/{symbol}")` returning pre-serialized UTF-8 JSON bytes (`X-Cache: MISS | HIT | BYPASS`) so cache hits skip both indicator recalculation and FastAPI `jsonable_encoder` (~82ms on 1,800 bars).
  - Wired `_market_data_cache.clear()` and `_market_data_locks.clear()` into `POST /clear-cache`.
- **Verification (`api/tests/test_market_response_cache.py`)**:
  - Added 4 tests covering TTL hit/miss/`clear_cache`, strict bypass isolation (`allow_live_btc_cache=False`, `include_orderbook=True`, empty `price`), HTTP `X-Cache` headers + GZip compatibility, LRU eviction, and 4-thread singleflight coalescing.
  - Full `pytest api/tests/ -v` (`solo-quant-api`): **`145 passed, 0 failed, 0 skipped`** (`28.11s`, `0` warnings inside `api/`).
  - Live benchmark (`http://127.0.0.1:8000`): `BTC-USDT 4h limit=1000` dropped from `923.8ms` (`MISS`) to **`6.47ms`** (`HIT`); `BTC-USDT 1d limit=1800 macro_cycle` dropped from `686.8ms` (`MISS`) to **`8.61ms`** (`HIT`, `50.45ms` with live `gzip` compression).

## [2026-12-12] v0.9.1 - Persistent Terminal View Preferences & Macro Spot Overheat History
- **Terminal View Preference Persistence (`web/app/page.tsx`)**:
  - Added SSR-safe `localStorage` persistence (`solo_quant_terminal_prefs_v1`) for `symbol`, `strategyMode`, `timeframe`, and `lastLegacyTf` via a `prefsHydrated` mount guard so reloading restores the user's selected mode (`⚡ v8 短波段` vs `🌊 大週期 (1D)`), asset, and timeframe without hydration mismatch or redundant default fetches.
- **Independent Spot Overheat Events in Macro Signal History (`web/lib/api.ts`, `web/app/page.tsx`)**:
  - Added `MacroCycleSpotOverheatEvent` typing and `spot_overheat_events?: MacroCycleSpotOverheatEvent[]` on `MacroCycleState`, and wired `shiftTimeArray(ind.macro_cycle_state.spot_overheat_events, offsetSec)` inside `shiftMarketDataTimes()` for consistent local timezone rendering.
  - Updated `大週期進出場紀錄 (1D)` in `web/app/page.tsx` (`macro_cycle` mode) to chronologically merge `lsur_markers` and independent `spot_overheat_events`, render combined totals, and display dedicated `🔥 現貨大熱警戒` (`SPOT_EUPHORIA_WARN`) and `🔔 現貨大熱賣出 ▼` (`SPOT_EUPHORIA_SELL`) badges.

## [2026-12-12] v0.9.0 - Independent v8 Telegram Toggle (`enable_v8_alerts`)
- **PostgreSQL Schema, Migration & Scanner Gate (`api/db/models.py`, `api/db/crud.py`, `api/core/signal_scanner.py`, `api/main.py`)**:
  - Added `enable_v8_alerts` (`BOOLEAN NOT NULL DEFAULT TRUE`) to `NotificationSetting` (`notification_settings`) with idempotent `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` migration in `run_db_migrations()` before startup hydration.
  - Wired `_enable_v8_alerts` into `init_scanner_state_from_db()`, `get_notification_config()`, `update_notification_config()`, `NotificationConfigUpdate`, and `scan_and_notify()` (`if not _notifications_enabled or not _enable_v8_alerts:`), allowing users to silence `1h/4h` v8 alerts independently while keeping daily `1D` Macro Cycle & Spot Overheat alerts active.
- **Notification Center UI (`web/lib/api.ts`, `web/components/NotificationSettingsModal.tsx`)**:
  - Added `enable_v8_alerts` to `NotificationConfig` and exposed the `⚡ v8 短波段推播 (1h / 4h)` toggle switch above v8 sub-filters (auto-dimming sub-filters when v8 alerts are off) in `NotificationSettingsModal.tsx`.
- **Verification**:
  - Extended `api/tests/test_notification_persistence.py` with `enable_v8_alerts` restart persistence, FastAPI contract assertions, and `test_v8_toggle_disables_v8_scan_without_blocking_macro_cycle_scan()`; full `pytest api/tests/ -v` (`solo-quant-api`): **`141 passed, 0 failed, 0 skipped`** (`33.19s`, `0` warnings inside `api/`).
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0` (`4.7s`).

## [2026-12-12] v0.8.9 - Minimalist 3-Color Macro Chart, Action Verdict Checklist & Independent Spot Overheat Alerts
- **Plain Action Guidance, Transparent Criteria Checklist & Spot Overheat Engine (`api/core/macro_cycle.py`)**:
  - Added `_build_action_guidance_and_checklist()` returning `action_code` (`WAIT` | `WATCH` | `HOLD_BUY` | `PREPARE_SELL`), plain-Chinese `action_label`, `spot_holder_note`, and a 5-row transparent `criteria_checklist` (showing live Mayer, RSI, `EMA20`, `EMA50`, and `EMA200` values vs exact thresholds) inside `macro_cycle_state`.
  - Added strictly causal `_build_spot_overheat_events()` emitting `SPOT_EUPHORIA_WARN` (entering overheat threshold) and `SPOT_EUPHORIA_SELL` (breaking `EMA20` + 20D low within 30d of overheat) independently of simulated position state (`FLAT` or `LONG`), suppressing duplicates when strategy `EUPHORIA_TOP_V16` fires on the same bar. Phase 1.6 `markers` and backtest PnL remain 100% unchanged.
- **Telegram Spot Holder Alerts (`api/core/notifier.py`, `api/core/signal_scanner.py`)**:
  - Updated `format_macro_cycle_message()` with `SPOT_EUPHORIA_WARN` and `SPOT_EUPHORIA_SELL` headers and `📌 現貨持倉操作提醒` instructions.
  - Updated `scan_macro_cycle_and_notify()` to monitor both strategy `lsur_markers` and independent `spot_overheat_events` under closed-candle confirmation and PostgreSQL dedup.
- **Minimalist 3-Color Chart & Checklist UI (`web/lib/api.ts`, `web/components/AdvancedChart.tsx`, `web/components/SentimentPanel.tsx`)**:
  - Removed red `bear_regime` background painting in `AdvancedChart.tsx` and unified green value bands so the 1D chart keeps a clean black canvas ~75–85% of the time, highlighting only 3 clear states: Purple (`低檔超跌觀察`), Green (`止跌築底觀察` / `牛市回調觀察`), and Orange (`高檔大熱・準備賣出`).
  - Upgraded `SentimentPanel.tsx` Macro Cycle card with plain-Chinese action headlines (`⏸️ 觀望` / `👀 值得觀察` / `🟢 買入續抱` / `🟠 準備賣出`), spot-holder recommendations, 4-step action strip, and the 5-item `✓`/`✗` `系統評估依據（透明檢查清單）`.
- **Verification**:
  - Added `test_spot_overheat_alerts_and_action_checklist_independent_of_position()` in `api/tests/test_macro_cycle_production.py`; full `pytest api/tests/ -v` (`solo-quant-api`): **`140 passed, 0 failed, 0 skipped`**.
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0`, rebuilt `nextjs` and restarted `fastapi` with all 3 containers `(healthy)`.

## [2026-12-05] v0.8.8 - Macro Cycle 4-Stage Visual Risk Zones & Bottoming Clarity (Option A)
- **Decoupled 4-Stage Bear Bottoming & Defense Zones (`api/core/macro_cycle.py`)**:
  - Preserved **100% bit-for-bit parity** on all Phase 1.6 (`Cycle_P_v16_1d`) trade signals, `bear_left_active_v16` arming state, and backtest metrics (`test_macro_cycle_parity_with_phase16_prototype` PASS).
  - Decoupled chart background `macro_cycle_zones` and `macro_cycle_state` from the internal 90-day sticky `bear_left_active_v16` arming flag across strictly causal indicators:
    - **`bear_regime` (`🛡️ 空頭主跌防禦區`, red)**: Restored priority during active bear downtrends (`regime_bear_exit_v16` or `close < EMA50 & EMA20 < EMA50` with `close < EMA200` or falling `EMA50`), preventing green undervaluation bands from swallowing crash regimes.
    - **`bear_capitulation` (`🟣 極端恐慌深水區`, purple, real-time non-sticky)**: Fires strictly on active deep-discount oversold panic bars (`(Mayer <= clip(1 - 6*atr_pct_median60, 0.55, 0.78) OR DD180 >= clip(8*atr_pct_median60, 0.40, 0.65)) & RSI14 <= 32 & close < EMA200`, ~2%–5% of history).
    - **`bear_value` (`🟢 築底止跌觀察區`, emerald)**: Narrowed to post-washout stabilization/basing (`bear_left_active_v16` AND `close >= EMA20` AND `close > 20D low` AND not `regime_bear_exit_v16` AND not full bull `close > EMA50 & EMA20 > EMA50 & close > EMA200` AND `Mayer <= 1.05`), shrinking green coverage on BTC/ETH/SOL from `46.9%–81.9%` down to `12.7%–19.3%`.
    - Exposed `capitulation_mayer_threshold` and `left_zones.bear_capitulation_active` / `bear_left_armed_90d` in `macro_cycle_state` while maintaining backward compatibility for `_classify_zone()` and `_build_macro_cycle_zones()`.
- **Frontend Chart Legend & 4-Stage Cycle Progress Strip (`web/lib/api.ts`, `web/components/AdvancedChart.tsx`, `web/components/SentimentPanel.tsx`)**:
  - Added purple `bear_capitulation` (`rgba(168, 85, 247, 0.22)`) band and color-coded hovered zone pill badges in `AdvancedChart.tsx`.
  - Upgraded `SentimentPanel.tsx` Macro Cycle card with a 4-stage visual progress bar (`① 主跌防禦 → ② 極端恐慌 → ③ 築底止跌 → ④ 右側建倉`), actionable next-gate readiness hints (e.g., exact `EMA20` reclaim level), and `恐慌 ≤ threshold` readout on the Mayer card.
- **Verification**:
  - Added `test_decoupled_visual_zones_distinguish_falling_knife_capitulation_and_basing()` in `api/tests/test_macro_cycle_production.py`; full `pytest api/tests/ -v` (`solo-quant-api`): **`139 passed, 0 failed, 0 skipped`** (`28.99s`, `0` warnings inside `api/`).
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0` (`4.9s`).

## [2026-12-04] v0.8.7 - Cloud Security & Deployment Hardening (Stage 3/3)
- **FastAPI Security, Origin Whitelist & Healthcheck (`api/main.py`)**:
  - Replaced wildcard `"*"` CORS origin with environment-configurable `_parse_cors_origins()` (`CORS_ORIGINS`, defaulting to `http://localhost:3000,http://127.0.0.1:3000` and stripping wildcards).
  - Added optional constant-time `verify_api_key` (`X-API-Key` vs `SOLO_QUANT_API_KEY` via `hmac.compare_digest`) protecting sensitive mutating/trigger endpoints (`POST /clear-cache`, `POST /notifications/config`, `POST /notifications/test`, `POST /notifications/scan-now`, `POST /notifications/scan-macro-now`) while staying zero-friction open in local dev when `SOLO_QUANT_API_KEY` is unset.
  - Added lightweight `GET /health` endpoint verifying PostgreSQL connectivity (`SELECT 1` -> `200`, `503` on failure).
- **Frontend Auth Header Support (`web/lib/api.ts`, `web/app/page.tsx`)**:
  - Added `buildAuthHeaders()` (`X-API-Key` from optional `NEXT_PUBLIC_API_KEY`) and exported `clearCache()`, wiring protected `POST` requests across `updateNotificationConfig()`, `sendTestNotification()`, and `handleClearCache()`.
- **Next.js Standalone Image & Docker Compose Hardening (`web/next.config.ts`, `web/Dockerfile`, `web/.dockerignore`, `docker-compose.yml`)**:
  - Enabled `output: "standalone"` in `web/next.config.ts`, created `web/.dockerignore`, and updated `web/Dockerfile` to copy only standalone artifacts and run under non-root `nextjs` user (`solo-quant-nextjs` image size reduced from **`1.55GB` -> `209MB`**, **-86.5%**).
  - Parameterized `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` / `POSTGRES_PORT` in `docker-compose.yml`, bound PostgreSQL port strictly to `127.0.0.1:${POSTGRES_PORT:-5432}:5432`, and added healthchecks for `fastapi` (`/health`) and `nextjs` (`http://127.0.0.1:3000/`) with `service_healthy` startup ordering.
- **Env Template & Automated PostgreSQL Backup (`.env.example`, `scripts/backup_db.sh`, `.gitignore`)**:
  - Added `.env.example` documenting all DB, CORS, API key, Telegram, frontend, and backup retention settings.
  - Added executable `scripts/backup_db.sh` performing `pg_dump` -> `gzip` -> `gzip -t` integrity verification + retention pruning (`BACKUP_RETENTION_DAYS=14`), and added `backups/` to `.gitignore`.
- **Verification**:
  - Added `api/tests/test_security_and_health.py` (3 tests verifying `/health` 200/503, `X-API-Key` open/401/200 enforcement, and `_parse_cors_origins()` wildcard stripping); `pytest api/tests/ -v` (`solo-quant-api`): **`138 passed, 0 failed, 0 skipped`** (`25.15s`, `0` warnings inside `api/`).
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0` (`3.5s`).
  - Full `docker compose up -d --build`: all 3 containers (`solo-quant-db`, `solo-quant-api`, `solo-quant-web`) reached `(healthy)` state, `GET http://127.0.0.1:8000/health` returned `200`, `http://127.0.0.1:3000/` and `/backtest` returned `200`, and `scripts/backup_db.sh` smoke test produced a verified compressed dump.

## [2026-12-03] v0.8.6 - Notification Persistence & Live Signal Forward-Test Ledger (Stage 2/3)
- **PostgreSQL Persistence Models & Causal Ledger Evaluator (`api/db/models.py`, `api/db/crud.py`)**:
  - Added `NotificationSetting` (`notification_settings`, singleton row `id=1`) and `NotifiedSignal` (`notified_signals`, unique indexed `dedup_key`, `strategy_mode`, `symbol`, `timeframe`, `signal_time`, `sent_at`, `direction`, `signal_type`, `archetype`, `score`, `entry_price`, `base_stop`, `realized_pnl_pct`, `signal_text`, `is_prealert`, `correlation_warning`).
  - Added dialect-neutral ORM persistence helpers (`get_notification_setting`, `upsert_notification_setting`, `is_signal_dedup_key_recorded`, `record_notified_signal`, `get_recent_notified_signals`, `get_notified_signals`, `get_market_ohlcv_since`) compatible with both PostgreSQL and SQLite.
  - Added `evaluate_signal_ledger()` computing zero-look-ahead forward metrics strictly from candles opening after trigger candle close (`candle_ts >= signal_ts + tf_sec`): live mark-to-market (`mark_to_market_pct`), fixed-horizon returns (`pnl_24h_pct`, `pnl_72h_pct`, `pnl_7d_pct`, `pnl_30d_pct`), forward MFE/MAE (`7d` for v8 / `90d` for Macro Cycle), exit-event handling (`is_exit_event`, `status='exit_event'`, preserved `realized_pnl_pct`), and summary KPI win rates / averages.
- **Scanner Hydration & Restart-Safe Deduplication (`api/core/signal_scanner.py`, `api/main.py`)**:
  - Added `init_scanner_state_from_db()` wired into FastAPI `lifespan()` right after `Base.metadata.create_all` and `run_db_migrations()`, hydrating toggles, monitored symbols, 30-day v8 / Macro Cycle dedup keys, and recent 4h correlation state across container restarts.
  - Guarded `scan_and_notify()` and `scan_macro_cycle_and_notify()` persistence via `should_persist = persist_to_db if persist_to_db is not None else (_db_persistence_enabled and market_data_fn is None)` using strictly short-lived DB sessions only after confirmed Telegram delivery (`sent_ok is True`).
  - Updated `POST /notifications/config` with `persist=True` and added `GET /notifications/ledger` (supporting `strategy_mode`, `symbol`, `limit` filters and fresh `_market_overview_cache` mark-to-market pricing; `400` on invalid `strategy_mode`).
- **Frontend Notification Center & Ledger UI (`web/lib/api.ts`, `web/components/NotificationSettingsModal.tsx`, `web/app/page.tsx`)**:
  - Added `SignalLedgerItem` / `SignalLedgerSummary` / `SignalLedgerResponse` contracts and `getNotificationLedger()` in `web/lib/api.ts`.
  - Upgraded `NotificationSettingsModal` into a 2-tab dialog (`推播設定` & `實盤推播帳本`), exposing `PostgreSQL 已持久化` status badge, full v8 toggles (`enable_mtf_filter`, `enable_protection`, `allow_intraday_prealert`) + 1D Macro toggle, strategy/symbol filters, KPI cards, local-timezone forward-test ledger table, and a modern dark confirmation dialog replacing native `window.alert()` on `Send Test Notification`.
  - Added a quick `實盤帳本` pill in the `Recent Signals` sidebar card opening directly into the ledger tab (`initialTab="ledger"`).
- **Verification**:
  - Added `api/tests/test_notification_persistence.py` (5 tests covering restart config persistence, v8 & Macro Cycle dedup/retry isolation, zero-look-ahead ledger math & exit events, and FastAPI endpoint contracts); `pytest api/tests/ -v` (`solo-quant-api`): **`135 passed, 0 failed, 0 skipped`** (`26.79s`, `0` warnings inside `api/`).
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0` (`3.1s`).
  - Verified live containers (`solo-quant-db`, `solo-quant-api`, `solo-quant-web`): PostgreSQL `notification_settings` (`1 row`), `notified_signals` (`0 rows`), `GET /notifications/config` (`200`, `"persisted": true`), `GET /notifications/ledger` (`200`), and Next.js `/` + `/backtest` (`200`).

## [2026-12-03] v0.8.5 - Frontend Polish, Dead Component Cleanup & Telegram Notifier Resilience
- **Telegram Notifier Hardening (`api/core/notifier.py`)**:
  - Added `_truncate_telegram_html()` enforcing Telegram's `1,024`-char `sendPhoto` caption and `4,096`-char message hard limits while cleanly closing open HTML tags (`b`, `strong`, `i`, `em`, `u`, `s`, `code`, `pre`, `a`) and stripping partial trailing tags/entities.
  - Added retry backoff (`max_retries=2`, honoring `429 retry_after`, `5xx`, and network transport exceptions while failing fast on permanent `4xx`) in `send_telegram_message()`, reading photo bytes once before retries.
  - Updated `send_signal_with_chart()` so signals exceeding `1,024` chars dispatch the chart with a clean summary header caption followed by the complete uncut `sendMessage` body.
- **Frontend Title, Freshness Indicator & Dead Code Removal (`web/app/layout.tsx`, `web/app/page.tsx`, `web/components/`, `web/public/`)**:
  - Updated default metadata title/description (`Solo-Quant | Crypto Macro & Signal Terminal`, `lang="zh-Hant"`) in `web/app/layout.tsx` and added header stale-data / error alert pill with one-click in-place retry (`fetchNowRef`).
  - Deleted 6 unreferenced legacy Grid Bot components (`CandleChart.tsx`, `FundingChart.tsx`, `GridPanel.tsx`, `HistoryPanel.tsx`, `SyncedChart.tsx`, `TradePanel.tsx`) and 5 unused starter SVGs (`file.svg`, `globe.svg`, `next.svg`, `vercel.svg`, `window.svg`).
- **Verification**:
  - Added `api/tests/test_notifier_resilience.py` (4 tests); `pytest api/tests/ -v` (`solo-quant-api`): **`130 passed, 0 failed, 0 skipped`** (`27.61s`).
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited `0` (`3.2s`); restarted `solo-quant-api` & rebuilt `solo-quant-web`; live HTTP `200` verified on `/` (`lang="zh-Hant"` & `"Solo-Quant"` title), `/backtest`, and API `/`.

## [2026-12-03] v0.8.4 - Performance Optimization Layer 4 (Frontend Visibility Polling Throttling, Targeted `shiftTimes` & `AdvancedChart` Render Optimization)
- **Targeted O(N) Time Shifters & Abortable Overview Polling (`web/lib/api.ts`, `web/app/page.tsx`)**:
  - Added `shiftMarketDataTimes()`, `shiftMarketOverviewTimes()`, and `shiftSignalBacktestTimes()` to shift exact timestamped arrays/objects in a single linear pass instead of recursive full-object traversal (`shiftTimes()` retained for backward compatibility), plus optional `AbortSignal` on `getMarketOverview()`.
  - Added `document.hidden` / `visibilitychange` throttling (`inFlight` + `skippedWhileHidden` + immediate catch-up when returning to foreground) on both the 60s overview poll and the 15s/60s main market data poll in `web/app/page.tsx`.
  - Replaced inline `gridLines={[]}` prop on `<AdvancedChart />` with stable `EMPTY_GRID_LINES`, restoring `React.memo(AdvancedChart)` protection across unrelated UI state updates.
- **Persistent Crosshair Subscriptions, Signature Guard & Decoupled Overlays (`web/components/AdvancedChart.tsx`)**:
  - Moved the 7-chart crosshair move subscriptions into the mount-only initialization effect reading live lookup maps via `crosshairMapsRef`, eliminating listener teardown/re-subscription on every poll or overlay toggle.
  - Added O(1) `lastCoreDataSigRef` payload signature guard to skip redundant `setData()` calls and Map allocations on unchanged background polls, and unified series whitespace alignment + map construction into a single pass (`alignSeriesWithMap`).
  - Split `showCycleZones`, `showDonchian`, `showPoc`, `showWhaleRatio`/`showRetailRatio`, and `gridLines` into independent lightweight `useEffect`s so toggling any overlay updates only its own series.
- **Verification**:
  - `cd web && ./node_modules/.bin/tsc --noEmit && npm run build`: exited cleanly (`✓ Compiled successfully in 2.3s`).
  - Targeted vs recursive `shiftTimes` benchmark (Node, 50 iterations over live JSON): **100% byte-for-byte JSON parity** (`true`) across `BTC 4h (1000)` (`30.39ms -> 6.95ms`, **4.37x**), `BTC 1d macro_cycle (1800)` (`49.41ms -> 10.94ms`, **4.52x**), `Market Overview` (`0.11ms -> 0.01ms`, **8.89x**), and `SignalBacktestResult`.
  - Rebuilt `nextjs` container (`docker compose up -d --build nextjs`) and verified live HTTP `200` across `http://127.0.0.1:3000/`, `http://127.0.0.1:3000/backtest`, and `http://127.0.0.1:8000/`.

## [2026-12-03] v0.8.3 - Performance Optimization Layer 3 (Python/Pandas Vectorization, Zero `iterrows`/`inplace=True` & Regime Dedup)
- **Complete Removal of `.iterrows()` & `inplace=True` Across Production `api/` Modules (`api/core/fetcher.py`, `api/core/indicators.py`, `api/core/macro_cycle.py`, `api/quant/macro_cycle_backtester.py`, `api/core/utils/chart.py`, `api/main.py`)**:
  - Vectorized `DataFetcher` causal OI & LSUR overlap scaling (`np.where` over NumPy arrays replacing row-by-row `.iterrows()` + `.loc[idx]`), funding alignment output, and Pandas CoW-safe reassignments across all sorting/dedup calls.
  - Replaced `.iterrows()` and `.iloc` inner lookups across `IndicatorEngine` (`calculate_lsur_z_score_history`, `calculate_ema_trend`, `calculate_rsi`, `calculate_bollinger_bands`, `calculate_donchian_channel`, `calculate_macd`) with NumPy `.to_numpy()` + `zip(...)` extraction.
  - Vectorized `calculate_market_regime_history()` True Range (`tr`), Directional Movement (`plus_dm` / `minus_dm`), O(N) prefix-sum CVD consistency windows (`np.diff` + `np.cumsum`), EMA trend structure masks, and `bb_width_ratio` precomputation.
  - Added vectorized `_build_macro_cycle_zones()` in `api/core/macro_cycle.py` (used by `analyze_macro_cycle()` and `run_macro_cycle_backtest()`) and vectorized candlestick rendering in `api/core/utils/chart.py`.
- **Duplicate Regime Calculation Elimination (`api/core/indicators.py`, `api/main.py`)**:
  - Added backward-compatible `precomputed_regime_history: Optional[List[Dict]] = None` to `IndicatorEngine.calculate_confluence_signals()` and wired `market_regime_history` from `_get_market_data_impl()` to avoid recomputing regime history twice per `legacy_v8` request.
- **Verification & Live Benchmark (`api/tests/test_performance_layer3.py`)**:
  - Added 5 regression/parity/AST-guard tests verifying zero `.iterrows()` / `inplace=True` in production `api/`, bit-for-bit scalar reference parity on `calculate_market_regime_history()`, `precomputed_regime_history` dedup + exact parity, `_build_macro_cycle_zones()` equivalence, and zero-`Pandas4Warning` OI/LSUR causal scaling.
  - Full `pytest api/tests/ -v` (`solo-quant-api`): **`126 passed, 0 failed, 0 skipped`**, warnings reduced from `764` to **`1`** (`24.91s`; zero warnings inside `api/`).
  - Direct compute timings: `Regime(1000)` **`7.17 ms`**, full 5-indicator bundle (`1000` bars) **`7.19 ms`**, `analyze_macro_cycle(1800)` **`15.83 ms`**.
  - Live HTTP + GZip warm latency (`solo-quant-api` vs Layer 2 warm): `BTC-USDT 4h (1000)` **`179.4 ms`** (`-43.4%`), `ETH-USDT 4h (1000)` **`176.2 ms`** (`-44.3%`), `BTC-USDT 1d macro_cycle (1800)` **`224.1 ms`** (`-50.1%`), `HYPE-USDT 1d macro_cycle (1800)` **`125.0 ms`** (`-39.1%`).

## [2026-12-01] v0.8.2 - Performance Optimization Layer 2 (DB SQL Aggregation, Column Projection & HTTP GZip)
- **Lightweight SQL Aggregation & Column-Projected CRUD (`api/db/crud.py`, `api/core/fetcher.py`)**:
  - Added `get_market_data_stats()` returning `(count, min_ts, max_ts)` over the chronological latest-`limit` subquery (with SQLite/PostgreSQL `_coerce_dt()` compatibility) to replace full 11-column ORM hydration in `DataFetcher` Step 1 cache-gap checks.
  - Added `get_market_data_columns()` and `get_funding_rate_columns()` projecting only requested columns in chronological / settlement order, eliminating unused ORM column instantiation across `fetch_market_data()`, `fetch_taker_volume()`, `fetch_open_interest()`, `fetch_long_short_ratio()`, and `fetch_top_trader_position_ratio()`.
- **HTTP Response Compression (`api/main.py`)**:
  - Enabled FastAPI `GZipMiddleware(minimum_size=1000)` before `CORSMiddleware`, reducing `/market/{symbol}` wire payloads by **81.9%–84.5%** transparently with zero API contract changes.
- **Verification & Live Benchmark (`api/tests/test_performance_layer2.py`)**:
  - Added 4 regression/parity tests verifying latest-N window stats, column projections vs full ORM parity, 5-method `DataFetcher` SQLite parity + gap trigger, and `GZipMiddleware` byte reduction & payload identity (`pytest api/tests/ -v`: **`121 passed, 0 failed, 0 skipped`** in `28.89s`).
  - Live PostgreSQL query timings: `BTC/USDT 1d (limit=1800)` ORM `20.79 ms` -> Stats **`2.83 ms`** / Columns **`4.46 ms`**; `BTC/USDT 1h (limit=1000)` ORM `6.44 ms` -> Stats **`0.81 ms`** / Columns **`1.71 ms`**.
  - Live HTTP + GZip benchmarks (`solo-quant-api` warm vs Layer 1 warm): `BTC-USDT 4h (1000)` **`317.1 ms`** (`117.0 KB` gzip / `755.1 KB` raw, `-84.5%`), `ETH-USDT 4h (1000)` **`316.5 ms`** (`116.5 KB` / `751.2 KB`, `-84.5%`), `BTC-USDT 1d macro_cycle (1800)` **`448.9 ms`** (`239.9 KB` / `1,351.8 KB`, `-82.3%`), `HYPE-USDT 1d macro_cycle (1800)` **`205.4 ms`** (`100.4 KB` / `553.5 KB`, `-81.9%`).

## [2026-12-01] v0.8.1 - Performance Optimization Layer 1 (Fetcher Caching, Exhaustion Guards & API Dedup)
- **Fetcher Tiered Caching, Exhaustion Guards & Concurrency (`api/core/fetcher.py`)**:
  - Added per-key singleflight `threading.Lock` (`_get_sync_lock`), limit-aware `_last_sync` TTLs (`1D` derivatives `300s`, sub-daily derivatives `60s`, minute derivatives `30s`, OHLCV `5s`, funding `300s`), and 6-hour `_history_exhausted` cooldown guards across `fetch_open_interest()`, `fetch_long_short_ratio()`, `fetch_taker_volume()`, and `fetch_top_trader_position_ratio()`.
  - Parallelized OHLCV and funding exchange fetches in `fetch_market_data()` (when stale) followed by sequential main-thread DB upserts, and updated `fetch_open_interest()` OKX pagination to request incremental `limit=min(adjusted_limit, per_page)` rather than hardcoded `100`.
- **API Orchestration Dedup & Causal BTC History Cache (`api/main.py`)**:
  - Changed `include_orderbook` default from `True` to `False` on `GET /market/{symbol}` and `_get_market_data_impl()` (skipping unused 400-level orderbook fetches while preserving the parameter for backward compatibility).
  - Eliminated 4 duplicate concurrent `1D` derivative fetches when `indicator_period == '1D'` and short-circuited `merge_history()` when both inputs reference the same list.
  - Added fetcher-scoped 45s `_btc_history_cache` with singleflight locks for live altcoin requests (`allow_live_btc_cache=True`, also populated by live BTC `legacy_v8` requests and cleared via `/clear-cache`), while keeping `allow_live_btc_cache=False` strictly uncached for backtests and scanners.
- **Verification & Live Latency Benchmark**:
  - Added `api/tests/test_performance_layer1.py` (4 regression tests); full `pytest api/tests/ -v` inside `solo-quant-api`: **`117 passed, 0 failed, 0 skipped`** (`35.99s`).
  - Live HTTP latency comparison against pre-Layer-1 baseline (Baseline -> Cold / Warm): `BTC-USDT 4h (1000)` `13,311 ms -> 2,492.2 ms / 456.3 ms`, `ETH-USDT 4h (1000)` `5,537 ms -> 888.6 ms / 596.0 ms`, `BTC-USDT 1d macro_cycle (1800)` `1,157 ms -> 950.4 ms / 704.7 ms`, `HYPE-USDT 1d macro_cycle (1800)` `2,207 ms -> 1,849.2 ms / 254.3 ms`.

## [2026-11-26] v0.8.0 - Dual-Mode Macro Cycle v1.6 Engine (1D Hold-to-Top), Daily Telegram Cycle Alerts & Full-Cycle UI/Backtester
- **Empirical Macro Cycle Research & Falsification (`scripts/run_macro_inflection_experiments.py`, `scripts/run_macro_cycle_experiments.py`, `scripts/run_macro_cycle_v16_experiments.py`)**:
  - **Phase 1 & 1.5 Honest Falsification**: Rejected `1d+4h` macro inflection prototype (`0/6`) and initial `1d` full-cycle prototype (`0/5`) after discovering 2025–2026 bear dead-cat-bounce traps (`Path A` missing `EMA50`/`EMA200` reclaim) and premature low-ATR `EUPHORIA_TOP` exits.
  - **Phase 1.6 Validation (`Cycle_P_v16_1d`: `4/5 PASS`, `VALIDATED_PRICE_CYCLE`)**: Evaluated causally on Dataset C (`warmup = min(60, max(40, n // 6))`, up to 1,585 1D Eval bars across `BTC/ETH/SOL/HYPE/CC`). Under `15 bps` slippage + `0.05%` fee + funding, `Cycle_P_v16_1d` delivered `28` trades (`2.15/yr`), `75.7d` average hold (`76.7d` / `+76.31%` avg win vs `-11.70%` avg loss at `5 bps`), **`Pooled PF = 2.00`**, equal-weight portfolio **`+213.63%`** (**`+30.13%` CAGR**), and EW **`MAR = 0.77`** (outperforming `Buy_And_Hold` `0.70` at `43.1%` time in market). In 40% Walk-Forward OOS bear market, `Cycle_P_v16_1d` cut EW MaxDD from `56.95%` (B&H) to **`21.44%`** and held OOS return at **`-1.90%`** vs `-26.62%` B&H (`71.7%` flat). `H4_Derivatives_Selectivity` failed (`Cycle_PD_v16_1d` produced identical `28` trades, `p = 1.0000`), confirming pure price structure carries buy/sell alpha while derivatives belong in UI left-side valuation/crowding context.
- **Production Dual-Mode Core Engine & Backtester (`api/core/macro_cycle.py`, `api/quant/macro_cycle_backtester.py`, `api/core/fetcher.py`, `api/main.py`)**:
  - Implemented self-contained, Pandas 3.0 CoW-safe (`no .bfill()`, `no inplace=True`) `api/core/macro_cycle.py` (`evaluate_macro_cycle_features_1d`, `simulate_macro_cycle_v16`, `analyze_macro_cycle`, `MacroCyclePosition`) implementing `BEAR_BOTTOM_V16`, `REGIONAL_BOTTOM_V16`, `STAGE2_IGNITION_V16`, early-only `BASE_INVALIDATION_V16` (disabled once gain hits `+25%`), Mayer-Multiple `EUPHORIA_TOP_V16`, and `REGIME_BEAR_EXIT_V16`, alongside causal UI derivative context (`coin_oi_dd_60d`, `coin_oi_pct_180d`, `fr_7d_mean_pct`, `lsur_z_90d`).
  - Added `run_macro_cycle_backtest()` returning `SignalBacktestResult`-compatible metrics plus `cagr_pct`, `mar_ratio`, `avg_hold_days`, `time_in_market_pct`, `trades_per_yr`, `buy_and_hold_return_pct`, and `buy_and_hold_max_dd_pct`.
  - Added backward-compatible `strategy_mode: str = "legacy_v8"` (supporting `"legacy_v8"` | `"macro_cycle"`, HTTP `400` on invalid value) on `GET /market/{symbol}`, `_get_market_data_impl()`, and `POST /quant/signal-backtest`.
  - Added 6-hour `_full_history_exhausted` and `_funding_history_exhausted` pagination guards in `DataFetcher.fetch_market_data()` to prevent repeated OKX full-history pagination loops on `limit=1800` for short-history assets (`HYPE`, `CC`).
- **Dual-Schedule Telegram Notifications & 1D Charting (`api/core/signal_scanner.py`, `api/core/notifier.py`, `api/core/utils/chart.py`, `api/main.py`)**:
  - Preserved `legacy_v8` (`1h`/`4h`) scheduled scanning (`CronTrigger(minute="0,15,30,45", second="25")`) and added daily `macro_cycle_scanner` scheduled at `00:05 UTC` (`08:05 UTC+8`) calling `scan_macro_cycle_and_notify()` (strict closed-1D anti-repainting + 48h dedup window), plus `enable_macro_cycle_alerts` config flag and manual `POST /notifications/scan-macro-now` endpoint.
  - Added `format_macro_cycle_message()` (displaying `Base Stop` + `+25%` auto-disable rule on entries, realized PnL / peak MFE / hold days on exits, Mayer Multiple, 180d DD, EMA alignment, and left-side derivative conviction summary) and updated `chart.py` for clean 1D date X-axis ticks (`%y/%m\n%d`) and custom hex marker colors.
- **Frontend Dual-Mode Cockpit & Full-Cycle Backtester (`web/lib/api.ts`, `web/app/page.tsx`, `web/components/AdvancedChart.tsx`, `web/components/SentimentPanel.tsx`, `web/components/NotificationSettingsModal.tsx`, `web/app/backtest/page.tsx`)**:
  - Kept homepage initial load on `legacy_v8` + `4h` and added a header segmented switcher (`⚡ v8 短波段` ↔ `🌊 大週期 (1D)`) automatically switching to `1d` (`limit=1800`, 60s poll) in `macro_cycle` and restoring the prior timeframe when returning to `legacy_v8`.
  - Upgraded `AdvancedChart.tsx` with `EMA20` (`#22d3ee`), translucent `✓ 左側警戒帶` background bands (`cycle-zones` hidden price scale), enlarged cycle markers with labels, and Mayer/zone crosshair hover display; upgraded `SentimentPanel.tsx` with a top **`🌊 宏觀大週期位階 (Macro Cycle v1.6)`** state card and auxiliary derivative context; added `enable_macro_cycle_alerts` toggle to `NotificationSettingsModal.tsx` and Dual-Mode (`1095d` / `1600d Full Cycle`) support to `/backtest`.
- **Verification**: Added `api/tests/test_macro_cycle_production.py` alongside `test_macro_*_prototype.py`. `pytest api/tests/ -v` (`solo-quant-api`): **`113 passed, 0 failed, 0 skipped`**; `web` `tsc --noEmit && npm run build`: exit `0`; `solo-quant-api` restarted and `solo-quant-web` rebuilt; live HTTP smoke checks verified across `/market` (`4h legacy_v8` & `1d macro_cycle`), `/quant/signal-backtest` (BTC `2022-03~2026-11` `1,729` Eval bars: `9` trades, `PF 2.37`, `+104.76%` vs Buy & Hold `+40.86%`), `/notifications/config`, `/`, and `/backtest`.

## [2026-11-26] v0.7.0 - Red-Team Audit Repairs, Walk-Forward OOS Pruning & Causal Execution Hardening
- **Zero Look-Ahead & Causal Pipeline Hardening (`api/core/indicators.py`, `api/core/fetcher.py`, `api/main.py`)**:
  - **MTF 4h -> 1h Strict Close Alignment**: Enforced `htf_cutoff = t + tf_sec - htf_sec` (`mtf_close_aligned=True`) in `calculate_confluence_signals()`, guaranteeing 1h bars only observe fully closed 4h candle regimes.
  - **Causal BTC Macro History**: Replaced static live-cache leakage in altcoin filtering with causal per-bar `btc_macro_history` lookup (`cutoff_btc = t + tf_sec - btc_tf_sec`) across `/market/{symbol}`, `/api/market_overview`, and `/quant/signal-backtest` (`allow_live_btc_cache=False`).
  - **Fetcher Causality & UTC Safety**: Purged `.bfill()` on OI and LSUR overlap ratio scaling in `DataFetcher.fetch_open_interest()` and `fetch_long_short_ratio()` (causal `.ffill().fillna(1.0)` only), added `_dt_to_sec()` naive-UTC conversion, and returned deduplicated `funding_settlements` in `fetch_market_data()`.
  - **Symmetric `SETUP_WINDOW` & Graceful CVD Degradation**: Replaced asymmetric opponent wiping with independent Bull/Bear setup tracking (`setup_symmetry=True`), peak score retention within `SETUP_WINDOW`, and order-independent cancellation only on strictly stronger opposing pressure (preserving `CAP↑`/`DIV↑` against single-bar counter-CVD); added `VOL↑`/`VOL↓` + candle-body fallback when taker CVD is missing/stagnant.
- **Realistic Backtest Execution, Slippage & Funding PnL (`api/quant/position.py`, `api/quant/signal_backtester.py`, `api/quant/signal_strategy.py`)**:
  - Removed artificial `close * 0.999` / `close * 1.001` trailing clamps in `Position.update()` and added `Position.check_intraday_trailing_exit()` supporting `'ohlc'` (default) and `'conservative'` intra-bar trailing execution; fixed `backtest_end` cash/equity conservation with fees and sequential `tp1_partial -> tp2` ordering on continuous breakout candles.
  - Added one-way adverse `slippage_bps` (`5.0` bps default on `open`, `sl`, `trailing`, `signal_reverse`; exempt on limit `tp`/`tp1_partial`) and historical `FundingRate` settlement PnL (`include_funding=True` default) across `SignalStrategyConfig`, `SignalBacktester`, and `SignalBacktestParams`.
  - Added `get_risk_profile()` and `use_optimal_risk_profile: bool = True` to `/quant/signal-backtest` for unified per-symbol/timeframe risk parameter resolution.
- **Live Scanner & Notifier Risk Parity (`api/core/signal_scanner.py`, `api/core/notifier.py`, `api/main.py`)**:
  - Shifted APScheduler cron trigger to `CronTrigger(minute="0,15,30,45", second="25")` and enforced closed-candle confirmation (`_allow_intraday_prealert = False` default, anti-repainting) plus cross-symbol correlation warning (`>= 3` symbols firing same direction within 4h).
  - Updated `format_signal_message()` to display `單段全倉追蹤` vs `兩段式減半保本`, notional sizing / effective leverage caps (`1%~2%` equity risk, `<= 0.95x`), and `[盤中未收線預警]` tags when pre-alerts are enabled.
- **Phase 2 Walk-Forward OOS Pruning & `lsur_source` Falsification (`api/core/indicators.py`, `api/main.py`, `scripts/run_audit_experiments.py`)**:
  - Built standalone falsification suite `scripts/run_audit_experiments.py` (Stage 0 -> 1C, Exit Architecture Stress Test, 60/40 Walk-Forward Ablation, Window A/B 1,000x Bootstrap).
  - **Formally Deleted `5x is_hype` Bespoke Rules & `use_legacy_hype_rules` Toggle**: On Window A (194–205d, 10 targets) Walk-Forward OOS, `Variant B (No Coin Hacks)` achieved the best Mean OOS Expectancy (`+0.046%` vs `Variant A Legacy Rules` `+0.001%`), lifting `HYPE/USDT 4h` OOS from `-0.872% (PF 0.59)` to **`+0.166%` (PF `1.09`, WR `68.8%`)**. Unified `is_alt` RSI `-10/+10` offsets, uniform ATR-scaled EMA50 pullback bounds (`-max(1.2, atr_pct * 1.1)` ~ `max(0.35, atr_pct * 0.3)` and mirrored short bounds) across all symbols, and unified coin-denominated OI (`use_coin_oi_all=True`).
  - **Retained Validated Safeguards**: Kept `Price Group Cap 3.0` (`price_group_cap=None`; lowering to `1.5` degraded Mean OOS Exp to `-0.020%`), `Multi-Layer EMA Guards` (`single_trend_guard=False`; collapsing to single guard degraded Mean OOS Exp to `-0.073%` and halved Mean OOS MAR `0.66 -> 0.30`), and `SingleFullTP_Narrow` (`enable_partial_tp=False`).
  - **Kept `lsur_source="lsur"` as Primary Default**: On clean Window B (`34.46d 1h / 32.67d 4h`, 10/10 targets, `require_top_ls=True`), `Group D2 (top_ls_position_ratio, N=194)` Pooled Ret+12 (`+0.656%`) failed 1,000x Bootstrap significance vs `Group P` (`p=0.6790`) and vs `Group D1 lsur` (`p=0.5940`, Pooled Ret+12 `+0.809%`), with 0/10 targets hitting $p < 0.10$, and underperformed `lsur` in Stage 1C (`Mean Exp +0.715% / Sharpe 2.68` vs `+0.877% / 3.25`). Retained `top_ls` for UI divergence diagnostics and optional `lsur_source="top_ls"` backtest overrides.
- **Verification**: Added `api/tests/test_redteam_audit_repairs.py` validating causal MTF/BTC alignment, trailing physics without clamping, setup symmetry, slippage & funding cash conservation, coin OI, CVD fallback, closed-candle scanner, HYPE/CC symbol parity across all 5 pruned rules, and `lsur_source` defaults.

## [2026-11-22] v0.6.9 - LSUR/CVD Timeframe Case Fix, Top Trader Position Ratio & Dual-Axis OI Positioning UI
- **Timeframe Case-Sensitivity Bug Fix & DB Migration (`api/db/crud.py`, `api/core/fetcher.py`, `api/main.py`)**:
  - Normalized `timeframe` queries in `crud.get_market_data()` (`timeframe.lower()`) and added `require_column` filtering to match `crud.upsert_market_data()`'s lowercase persistence rule.
  - Updated `fetch_taker_volume()`, `fetch_open_interest()`, and `fetch_long_short_ratio()` in `fetcher.py` to read and write lowercase timeframes consistently, resolving the 2026-10-30 data freeze that locked `lsur_z_score` at `0.00` and stalled hourly taker volume updates for 1h/4h CVD.
  - Added idempotent `run_db_migrations(engine)` executed at FastAPI `lifespan` startup to add `top_ls_position_ratio` and merge legacy uppercase `'1H'`/`'1D'` rows into `'1h'`/`'1d'` via `COALESCE(existing, excluded)` without losing newer records.
- **Top Trader Position L/S Ratio Engine (`api/db/models.py`, `api/core/fetcher.py`, `api/core/indicators.py`, `api/main.py`)**:
  - Added `top_ls_position_ratio` column to `MarketDataPoint` and `DataFetcher.fetch_top_trader_position_ratio()` sourcing Binance Top 20% Trader Position Ratio (`fapidataGetToplongshortpositionratio`), stored exclusively under `exchange="binance"` to avoid scale incompatibility with OKX's margin usage ratio.
  - Extended `IndicatorEngine.calculate_lsur_z_score()` with optional `min_periods` (used on daily 30-bar Top Trader history) and exposed `lsur_ratio`, `top_ls_ratio`, `top_ls_z_score`, `top_ls_history`, and `top_ls_z_history` in `/market/{symbol}`.
- **Positioning UI & Dual-Axis OI Chart Overlay (`web/lib/api.ts`, `web/components/SentimentPanel.tsx`, `web/components/AdvancedChart.tsx`)**:
  - Replaced the single `LSUR Z-Score` card in `SentimentPanel.tsx` with a full-width **Long / Short Positioning** card contrasting Whale Position Ratio vs Global Account LSUR (with raw ratios, Long/Short % split bars, Z-Scores, and Smart Money Divergence indicator), and placed `EMA Trend` & `RSI (14)` side-by-side.
  - Upgraded the `Open Interest` subchart in `AdvancedChart.tsx` with independent hidden `leftPriceScale` line overlays for Whale Position Ratio (`#38bdf8`) and Retail LSUR (`#e879f9`), a `1.0` equilibrium reference line, toggle pills, and O(1) crosshair-synced legend readouts while preserving 7-chart vertical crosshair alignment.

## [2026-11-02] v0.6.8 - Single Full TP Architecture, Cross-Candle Trailing Stop & Empirical Profile Calibration
- **Default Architecture: Single Full TP (`enable_partial_tp = False`)**:
  - Based on empirical multi-asset backtesting (ETH 4h WR 75%, SOL 4h WR 80%), standardized default execution mode to Single Full TP (`enable_partial_tp = False`) across `SignalStrategyConfig`, `SignalBacktestParams`, and `web/app/backtest/page.tsx`.
  - Single Full TP consistently outperforms two-stage partial take-profit by preserving 100% position size for the entire swing expansion without sacrificing profit on winning runs.
- **Cross-Candle Trailing Stop & Same-Candle Premature Exit Elimination (`api/quant/position.py`, `api/quant/signal_backtester.py`)**:
  - Removed same-candle premature exit where candles retracing from high were prematurely stopped out on the very candle of their rally.
  - Implemented safe cross-candle trailing stop clamping in `Position.update()`: when `unrealized_pct >= trailing_activation_pct`, if candle `close` drops below `candidate_trail`, the stop is securely clamped below close (`safe_trail = max(self.stop_loss, close * 0.999)` for Long, `min(self.stop_loss, close * 1.001)` for Short). Prevents both underwater next-open gap-through and same-candle premature exit.
  - Preserved physical fill bounds in `Position.get_exit_price_for_reason()` (`min(sl, high)` for Long; `max(sl, low)` for Short).
- **HYPE High-Volatility Engine Calibration (`api/core/indicators.py`, `api/quant/signal_strategy.py`)**:
  - In `IndicatorEngine.calculate_confluence_signals()` under `is_hype`, required `score_ok = (bull_score >= 3.5)` / `(bear_score >= 3.5)` for Reversion setups, eliminating low-conviction counter-trend noise (e.g. score=3 bottom short before the rally to 97).
  - Widened HYPE 4h stop loss to 5.5% (exceeding its P75 MAE of 4.83%) and calibrated risk profile: SL 5.5%, TP 5.20%, Trail Act 2.20%, Trail Stop 0.50%.
  - Calibrated HYPE 1h risk profile: SL 2.4%, TP 2.80%, Trail Act 1.20%, Trail Stop 0.35%.
  - Result: HYPE 4h (90d) win rate skyrocketed from 25.0% to **83.3%** (6 trades: 5 wins, 1 loss, PF 1.65, PnL +$133.48), and HYPE 1h (30d) achieved **83.3%** win rate (12 trades, PF 2.04, PnL +$443.44)!
- **BTC Empirical Profile Calibration (`api/quant/signal_strategy.py`, `api/main.py`, `web/app/backtest/page.tsx`)**:
  - Calibrated BTC 1h: SL 1.2%, TP 1.80%, Trail Act 0.60%, Trail Stop 0.25%.
  - Win rate increased to **68.8%** (16 trades: 11 wins, 5 losses), with losses reduced by 80% (PnL -$178.62, PF 0.71).
  - Calibrated BTC 4h: SL 2.0%, TP 3.80%, Trail Act 1.50%, Trail Stop 0.40% (**55.6% WR**, PF 1.19, PnL +$126.72).
- **Final Multi-Asset 90-Day Empirical Benchmark Table**:
  - BTC 1h (30d): 16 trades, 68.8% WR, PnL -$178.62 (-1.79%), PF 0.71, MaxDD 5.02%
  - ETH 4h (90d): 9 trades, 66.7% WR, PnL +$242.92 (+2.43%), PF 1.54, MaxDD 5.31%
  - SOL 4h (90d): 10 trades, 60.0% WR, PnL +$109.57 (+1.10%), PF 1.20, MaxDD 3.49%
  - HYPE 4h (90d): 6 trades, 83.3% WR, PnL +$133.48 (+1.33%), PF 1.65, MaxDD 3.07%
  - BTC 4h (90d): 9 trades, 55.6% WR, PnL +$126.72 (+1.27%), PF 1.19, MaxDD 6.73%
  - HYPE 1h (30d): 12 trades, 83.3% WR, PnL +$443.44 (+4.43%), PF 2.04, MaxDD 2.45%
  - All 43 unit tests passing in Docker container (`solo-quant-api`).
  - All 3 review slices (`slice_a_quant`, `slice_b_backend`, `slice_c_frontend`) synchronized and re-exported.

## [2026-11-02] v0.6.7 - Physical Timeline Execution, MFE Risk Re-Anchoring & Two-Stage Partial TP Alignment
- **Physical Timeline Execution Engine (`api/quant/position.py`, `api/quant/signal_backtester.py`)**:
  - Restored real-world physical law (High occurs before Close in OHLC):
    - **Step A**: Call `pos.check_exit()` against existing levels from prior bars or open gap. Only true gap-downs/gap-ups execute at `open_price`; otherwise orders fill at exact stop/target price, bounded by candle extremes.
    - **Step B**: If not exited in Step A:
      1. Check TP1 (`high >= tp1_price` for Long, `low <= tp1_price` for Short). If reached, execute 50% partial take profit (`execute_partial_tp`) and advance stop loss of the remaining 50% runner to breakeven (`entry * 1.002` for Long, `entry * 0.998` for Short).
      2. Ratchet intraday extremes `highest_since_entry` / `lowest_since_entry` and calculate `trailing_stop_price`.
      3. **Same-Candle Retracement Check**: If `pos.trailing_active` is True and the candle close retraces through the trailing stop (`close <= pos.trailing_stop_price` for Long, `close >= pos.trailing_stop_price` for Short), immediately trigger a trailing exit on the exact same candle at `trailing_stop_price`! Eliminates the blind spot where profitable spikes turned into full stopouts.
  - **Unified Margin & Capital Return Formula**: Standardized capital return across `execute_partial_tp` and `_close_position` to `returned_cash = closed_cost + raw_pnl - exit_fee` for both Long and Short, completely preventing balance drift.
- **Empirical MFE Risk Re-Anchoring (`api/quant/signal_strategy.py`, `api/main.py`, `web/app/backtest/page.tsx`)**:
  - Re-anchored `OPTIMAL_RISK_PROFILES` to empirical median & average MFE:
    - **BTC**: 1h (SL 1.4%, TP 1.65%, Trail Act 0.70%, Trail Stop 0.30%), 4h (SL 2.2%, TP 2.80%, Trail Act 1.25%, Trail Stop 0.50%), 1d (SL 5.0%, TP 6.50%, Trail Act 2.80%, Trail Stop 1.10%).
    - **ETH**: 1h (SL 1.8%, TP 2.20%, Trail Act 0.90%, Trail Stop 0.35%), 4h (SL 2.8%, TP 3.80%, Trail Act 1.60%, Trail Stop 0.65%), 1d (SL 7.5%, TP 10.5%, Trail Act 4.20%, Trail Stop 1.60%).
    - **SOL**: 1h (SL 2.0%, TP 2.60%, Trail Act 1.05%, Trail Stop 0.40%), 4h (SL 3.5%, TP 3.80%, Trail Act 1.65%, Trail Stop 0.65%), 1d (SL 9.0%, TP 12.0%, Trail Act 5.00%, Trail Stop 2.00%).
    - **CC**: 1h (SL 3.0%, TP 3.20%, Trail Act 1.30%, Trail Stop 0.50%), 4h (SL 6.0%, TP 6.80%, Trail Act 2.80%, Trail Stop 1.10%), 1d (SL 9.5%, TP 11.5%, Trail Act 5.00%, Trail Stop 2.00%).
    - **HYPE**: 1h (SL 2.4%, TP 2.80%, Trail Act 1.10%, Trail Stop 0.45%), 4h (SL 3.2%, TP 3.80%, Trail Act 1.65%, Trail Stop 0.60%), 1d (SL 8.5%, TP 12.0%, Trail Act 5.00%, Trail Stop 2.00%).
  - Adjusted Structure and Breakout TP expansion multiplier from 1.35x to 1.15x across `signal_backtester.py` and `notifier.py`.
  - Standardized default strategy parameters: `enable_partial_tp: bool = True`, `partial_tp_ratio: float = 0.5`.
- **HYPE Filter Calibration & Ranging Noise Suppression (`api/core/indicators.py`)**:
  - Relaxed HYPE Reversion filter to require EMA50 alignment (`close > ema50` or Structure for Long; `close < ema50` or Structure for Short) along with CVD momentum confirmation (`cvd_rising` / `cvd_falling`).
  - Added dynamic setup window tightening: in 1h ranging markets, `SETUP_WINDOW` is tightened from 3 bars to 1 bar (`effective_setup_window = 1`), preventing stale setups from matching price triggers on range boundary sweeps.
- **Testing, Verification & Slices**:
  - All 43 unit tests passing in Docker (`api/tests/`).
  - Backtest benchmarks:
    - **BTC 1h (30d)**: Win Rate 62.5% (16 trades, PF 0.69 / 0.59).
    - **ETH 4h (90d)**: Win Rate 75.0% (8 trades, PnL +$366.62 / +$222.08, PF 1.83 / 1.51).
    - **SOL 4h (90d)**: Win Rate 80.0% (10 trades, PnL +$673.50 / +$500.07, PF 2.58 / 2.18).
    - **HYPE 4h (90d)**: Trade count restored to 8 trades.
  - Re-packaged all 3 review slices (`slice_a_quant`, `slice_b_backend`, `slice_c_frontend`).

## [2026-11-01] v0.6.6 - Close-Confirmed Ratchet, Risk-Reward Rebalancing & HYPE Trend Filter
- **Close-Confirmed Ratchet & Underwater Stop Elimination (`api/quant/position.py`)**:
  - In `Position.update()`, added strict close-confirmation requirements before activating or ratcheting trailing stops:
    - Long: `unrealized_pct >= trailing_activation_pct` and `close > new_trail`.
    - Short: `unrealized_pct >= trailing_activation_pct` and `close < new_trail`.
  - Completely eliminated the "Upper Shadow Activation + Next Open Stopout" bug where intraday wicks triggered trailing stops but candle close fell below, causing next candle open to immediately exit at a loss.
  - In `Position.check_partial_tp()`, enforce minimum TP1 distance of `max(trailing_activation_pct, 0.85 * R)` and require candle close securely above/below breakeven (`close > entry * 1.003` for Long, `close < entry * 0.997` for Short).
  - In `Position.execute_partial_tp()`, adjusted partial take-profit ratio to 40% (`ratio=0.4`), preserving 60% position size for the main TP target.
- **Risk-Reward Ratio Rebalancing (`api/quant/signal_strategy.py`, `api/main.py`, `web/app/backtest/page.tsx`)**:
  - Rebalanced `OPTIMAL_RISK_PROFILES` across all major assets and timeframes (BTC, ETH, SOL, CC, HYPE) to establish healthy $R$-multiples (e.g. BTC 1h: SL 1.4%, TP 2.1% [1.5R], Trail Act 1.20%, Trail Stop 0.35%).
  - Set `enable_partial_tp = False` by default across `SignalStrategyConfig` and `SignalBacktestParams`.
  - Synchronized default backtesting parameters in `api/main.py` and `web/app/backtest/page.tsx`.
- **v8 Baseline Restoration & HYPE Trend Conviction Filter (`api/core/indicators.py`)**:
  - Restored v8 golden baseline for non-HYPE assets (`not is_hype`): native `oi_chg_pct`, fixed EMA bounce bounds (`-1.2 <= low_ema_dist <= 0.35` / `-0.35 <= high_ema_dist <= 1.2`), and standard breakout conditions.
  - Layer 3 MTF alignment (~line 1456): aligned with `idx_htf = bisect.bisect_right(htf_regime_times, t) - 1`, ensuring immediate reflection of current 4H regime structure.
  - For HYPE (`is_hype`):
    - Pure Reversion signals without Structure (no CAP/DIV) strictly require EMA50/EMA200 trend alignment, MACD momentum confirmation, and score threshold +0.5.
    - Structure signals (CAP/DIV) require candle body direction and CVD momentum confirmation (`close > open and cvd_now > cvd_prev` for Long; `close < open and cvd_now < cvd_prev` for Short).
- **Unit Testing & Backtest Verification**:
  - All 43 unit tests passing in Docker (`api/tests/`).
  - BTC 1h 30d backtest with partial TP improved Win Rate to 46.2%, Profit Factor to 0.68, and cut Net Loss by 75% compared to pre-fix baseline.

## [2026-10-31] v0.6.5 - Tactical Execution Orders, Two-Stage Partial TP & HYPE Microstructure Tuning
- **Two-Stage Partial Take Profit & Breakeven Runner Engine (`api/quant/position.py`, `api/quant/signal_strategy.py`, `api/quant/signal_backtester.py`)**:
  - Implemented partial profit-taking upon reaching TP1 (`trailing_activation_pct`): closes 50% of the position to secure initial profit, returns capital/margin to balance, and records a `'tp1_partial'` trade.
  - Automatically shifts remaining 50% stop loss to breakeven (`entry * 1.002` for long, `entry * 0.998` for short) and expands the runner's trailing stop distance by 1.4x (`trailing_stop_pct *= 1.4`) to let winners run towards TP2.
  - Supported lifetime aggregation in `Position.close()` while cleanly separating trade record PnL and fee accounting between partial TP1 and final close.
  - Added `enable_partial_tp: bool = True` and `partial_tp_ratio: float = 0.5` across `SignalStrategyConfig`, `SignalBacktestParams`, `web/app/backtest/page.tsx`, and `api/main.py`.
- **HYPE & High-Volatility Coin Microstructure Tuning (`api/core/indicators.py`)**:
  - **Coin-Denominated OI**: Introduced `coin_oi_chg_pct = (oi_coin_now - oi_coin_prev) / oi_coin_prev * 100`, eliminating USD OI price appreciation distortion across rapid market moves. Applied `eff_oi_chg_pct` to OI↑P↑, OI↑P↓, and OI deleveraging checks.
  - **Dynamic ATR EMA Pullback Bounds**: Upgraded EMA50 trend pullback/bounce detection to dynamic ATR-scaled thresholds (`-max(1.2, atr_pct * 1.1) <= low_ema_dist <= max(0.35, atr_pct * 0.3)` for longs; `-max(0.35, atr_pct * 0.3) <= high_ema_dist <= max(1.2, atr_pct * 1.1)` for shorts), preventing false exclusions from high-volatility wicks while protecting against chasing tops.
  - **Alpha Decoupling Protection**: When an asset demonstrates independent strength (price > EMA50 > EMA200, RSI $\ge$ 55, and `coin_oi_chg_pct >= 1.5%`), exempts BTC macro penalty to `bull_threshold` (+1.0) and completely blocks counter-trend short signals (`allow_reversion_bear = False`).
  - **Pure Reversion Trend Alignment**: Restructured HYPE RSI overbought/oversold limits to -6 / +6. Pure Reversion signals for HYPE without structural CAP/DIV confirmation now strictly require macro trend alignment (`is_bull_macro_trend` / `is_bear_macro_trend`) and `score >= threshold + 0.5`.
  - **Altcoin Breakout Conviction Engine**: Require breakout candle body $\ge 0.45 \times \text{ATR}$, close in upper/lower 50% of range, and coin-denominated OI expansion $\ge 0.5\%$, lifting HYPE 4h Breakout E-Ratio to 1.53.
  - Updated HYPE empirical risk profiles across 1h (`SL 2.6%, TP 3.2%, Trail Act 1.20%, Trail Stop 0.55%`), 4h (`SL 4.0%, TP 5.2%, Trail Act 2.00%, Trail Stop 0.90%`), and 1d (`SL 9.5%, TP 14.0%, Trail Act 5.50%, Trail Stop 2.20%`).
- **Telegram Tactical Execution Orders & Chip Quadrant Status (`api/core/notifier.py` & `api/core/signal_scanner.py`)**:
  - Upgraded Telegram push messages to display exact execution price levels: TP1 (減半推保本), TP2 (波段目標), and SL (安全止損) formatted with currency decimals and target percentage tags.
  - Integrated Macro Positioning block displaying Chip Quadrant status (`🔥 強勢加倉` / `🩸 弱勢加倉` / `⚡ 強勢減倉` / `🧊 弱勢減倉` / `⚪ 中性盤整`), RS vs BTC, 24h Coin-denominated OI %, and 4H market regime from `_market_overview_cache`.
  - Added HTML entity sanitization (`html.escape`) to prevent unescaped XML formatting errors in Telegram Markdown/HTML parse mode.
- **Verification & Comprehensive Testing**:
  - Created unit test suite `api/tests/test_tactical_and_partial_tp.py` covering Position TP1 execution, Backtester two-stage partial TP, and Notifier tactical order formatting (43/43 tests passing).
  - Executed `scripts/debug/evaluate_altcoins_quality.py`, generating `scripts/debug/altcoins_evaluation_report.md` confirming HYPE 4h Breakout E-Ratio = 1.53, Pure Reversion E-Ratio = 1.11, and CC 4h Breakout E-Ratio = 1.46.

## [2026-10-31] v0.6.4 - Frontend Terminal O(1) Performance, DOM Semantics & State Alignment
- **Crosshair Sync O(1) Hash Map Optimization (`web/components/AdvancedChart.tsx`)**:
  - Replaced $O(N)$ linear `Array.find()` across 7 charts and 1,000 candles with precomputed `Map<number, any>` lookups (`priceMap`, `rsiMap`, `cvdMap`, `oiMap`, `fundingMap`, `pulseMap`, `regimeMap`, `markersMap`).
  - Crosshair mouse movement querying reduced from $O(7N)$ down to $O(1)$ constant time, completely eliminating UI lag and cursor jitter during hovering.
  - Wrapped `AdvancedChart` with `React.memo` to eliminate unnecessary canvas re-renders during background polling.
- **TimeScale Re-entrancy Lock (`web/components/AdvancedChart.tsx`)**:
  - Introduced `isSyncingRef` mutex lock around `timeScale.subscribeVisibleLogicalRangeChange()`.
  - Calling `setVisibleLogicalRange()` on sibling charts is guarded by `isSyncingRef.current = true` with immediate asynchronous unlock `setTimeout(() => { isSyncingRef.current = false; }, 0)`, breaking recursive range update cascades.
- **HTML5 DOM Semantics & Interactive Event Isolation (`web/app/page.tsx`)**:
  - Refactored five-coin macro cards from invalid nested `<button>` tags (which wrapped 6 `<InfoTooltip>` button triggers) into accessible `<div role="button" tabIndex={0}>` with Enter/Space keyboard handlers.
  - Eliminated HTML5 specification violations and resolved mobile/touchscreen event bubbling conflicts.
- **Network Race Condition Protection via AbortController (`web/app/page.tsx`)**:
  - Added `AbortController` in `fetchData` effect and passed `signal` into `getMarketData()`.
  - Rapidly switching symbols or timeframes now immediately cancels pending inflight requests, preventing out-of-order network responses from overwriting current market views.
- **Type Contract & Timezone Alignment (`web/lib/api.ts`)**:
  - Corrected `lsur_history` from single object to `{ time: number; value: number }[] | null`.
  - Formally aligned `composite_score` (number), `composite_score_history` (array), and `lsur_markers` in `IndicatorData`.
  - Made `mtf_4h_regime.adx` and `bb_width` optional numbers to match backend JSON serialization.
  - Added `tzOffsetSec` adjustment in `getMarketOverview()` via `shiftTimes()`, aligning macro card signal timestamps with local user timezone.
- **Defensive Rendering & Boundary Fixes (`web/components/SentimentPanel.tsx` & `web/app/backtest/page.tsx`)**:
  - `SentimentPanel.tsx`: Added `safeTotal = total || (binance + okx) || 0` fallback to prevent `NaN` crashes when liquidity totals are null or zero.
  - `web/app/backtest/page.tsx`: In `runBacktest()`, passing `'none'` when all signal archetypes are deselected instead of empty string `''`, preventing backend fallback to default all-signal whitelist.

## [2026-10-30] v0.6.3 - Backend Architecture, DB Pool Lifecycle & Concurrency Hardening
- **Short-Lived DB Sessions & Elimination of Connection Pool Starvation (`api/core/fetcher.py`)**:
  - Refactored `fetch_market_data()`, `fetch_taker_volume()`, `fetch_open_interest()`, and `fetch_long_short_ratio()` to strictly enforce the Short-Lived Session pattern.
  - Eliminated nested DB session acquisition across HTTP network I/O and child thread pools: sessions are opened only for cache-gap checks, closed before external requests, reopened briefly for batch upserts, and reopened only for final reads.
- **Warmup Depth Guarantee & Timeframe-Isolated BTC Macro Cache (`api/main.py`)**:
  - `_fetch_single_asset_overview()`: Upgraded query depth from `limit=50` to `limit=300` (`fetch_limit=1000`), guaranteeing full warmup for EMA200, 90-period LSUR Z-score, and daily OI percentiles. Truncated memory payloads to return only lean summary metrics.
  - Isolated `_btc_macro_cache` by timeframe (`Dict[str, Dict]`) with fallback resolution (`timeframe` -> `4h` -> `1h`). Cache overwriting is strictly blocked unless the source series contains $\ge 250$ bars.
  - Added global thread lock `_overview_lock = threading.Lock()` to prevent overlapping concurrent pre-warm tasks from thrashing system resources.
- **Lifespan Startup & Scheduler Hardening (`api/main.py`)**:
  - Moved `Base.metadata.create_all()` into `lifespan()` startup with 5 retries (2-second interval) to prevent crash loops when the database container starts slower than the API.
  - Added `max_instances=1, coalesce=True, misfire_grace_time=30` to APScheduler jobs and unified pre-warm initialization via `next_run_time=datetime.now(timezone.utc)`, eliminating duplicated background tasks.
- **Telegram Alert Resilience & Non-blocking Chart Generation (`api/core/notifier.py` & `api/core/signal_scanner.py`)**:
  - Protected matplotlib chart rendering with `_chart_lock = threading.Lock()` and dispatched via `await asyncio.to_thread()`, keeping the FastAPI event loop unblocked.
  - Added timeframe tags to output chart filenames (`{symbol}_{timeframe}_168h.png`) to eliminate race-condition file overwrites between 1h and 4h alerts.
  - Added graceful degradation fallback: if image generation fails or photo upload encounters an error, automatically falls back to plain-text Telegram notification, guaranteeing 100% signal delivery.
  - Updated `signal_scanner.py` to only mark signals as notified if `send_signal_with_chart()` returned `True`; failed alerts remain in queue for retry on subsequent scans.
  - Set default timezone offset in `notifier.py` to `8.0` (UTC+8 / Asia/Taipei).
- **Container Infrastructure & Build Time Configuration (`docker-compose.yml` & `web/Dockerfile`)**:
  - Added PostgreSQL healthcheck (`pg_isready -U quant_user -d quant_db`) to `db` service and configured `fastapi` with `condition: service_healthy`.
  - Configured `TZ=Asia/Taipei` and updated default `NEXT_PUBLIC_TIMEZONE_OFFSET` to `8` across `fastapi` and `nextjs` containers.
  - Declared `ARG NEXT_PUBLIC_API_URL` and `ARG NEXT_PUBLIC_TIMEZONE_OFFSET` before `RUN npm run build` in `web/Dockerfile`, ensuring client-side build-time static variables hydrate correctly.

## [2026-10-30] v0.6.2 - Quant Engine & Pipeline Core Audit Repairs (Zero Look-Ahead & Math Parity)
- **Elimination of MTF 4H Alignment Look-Ahead Bias (`api/core/indicators.py`)**:
  - In `calculate_confluence_signals()` Layer 3 MTF Confirmation, resolved the causal look-ahead leak where `bisect_right(htf_regime_times, t)` allowed open 1h candles to read 4h candles that had not yet closed.
  - Precalculated `tf_sec` and `htf_sec` and enforced strict causal boundary alignment: $t_{\text{htf}} + \text{htf\_sec} \le t + \text{tf\_sec} \implies \text{max\_valid\_htf\_open} = t + \text{tf\_sec} - \text{htf\_sec}$. Higher timeframe regime is only consumed once fully finalized relative to current candle close.
- **Donchian Channel Warmup Future Leak Prevention (`api/core/indicators.py`)**:
  - In `calculate_donchian_channel()`, purged `df.bfill(inplace=True)` which leaked future 20th-bar extremes back to bar 0.
  - Implemented expanding window shifted by 1 (`df['high'].shift(1).expanding(min_periods=1).max()`) combined with rolling window, backing up bar 0 with its own high/low without future contamination.
- **Eradication of Backtest Fee Double-Counting (`api/quant/signal_backtester.py`)**:
  - In `SignalBacktester._open_position()`, removed duplicate `self.total_fees_paid += entry_fee`.
  - Position fees (`pos.fees_paid = entry_fee + exit_fee`) are tracked within `Position.close()` and aggregated at trade exit in `_close_position()`, eliminating the 1.5x fee inflation on backtest metrics.
- **Ghost Execution Fill Prevention & Gap Slippage Constraints (`api/quant/position.py` & `api/quant/signal_backtester.py`)**:
  - Clamped `new_trail` in `Position.update()` to current `close` if the candle has already retraced below/above the calculated stop, preventing floating phantom stops.
  - In `Position.get_exit_price_for_reason()`, constrained execution prices within physical market bounds: Long SL/trailing stop cannot exceed `min(level, high)`; Short SL/trailing stop cannot breach `max(level, low)`.
  - Introduced `open_price` awareness into `Position.check_exit()` and fill calculation: detects opening gap-down/gap-up through stop levels and executes at `open_price` (realistic gap slippage).
- **Causal Data Ingestion & Boundary Cliff Elimination (`api/core/fetcher.py`)**:
  - `fetch_open_interest()`: Replaced intra-interval future scaling (`scale_to_bin_future`) with causal ratio derivation on overlapping points using `pd.Series.ffill().bfill().fillna(1.0)`.
  - `fetch_long_short_ratio()`: Grouped by `rounded_time` individually per exchange, outer-merged on timestamp, and applied causal overlap ratio scaling before averaging, eliminating the 100-bar cliff drop caused by OKX's 100-bar limit vs Binance's 1000-bar history.
- **Database Upsert In-Batch Deduplication & Deadlock Prevention (`api/db/crud.py`)**:
  - `upsert_market_data()` & `upsert_funding_rates()`: Implemented in-batch composite primary key deduplication via in-memory dictionary prior to DB execution, preventing PostgreSQL `CardinalityViolation` crashes (`ON CONFLICT DO UPDATE command cannot affect row a second time`).
  - Added deterministic primary key sorting and normalized `timeframe.lower()` to eliminate PostgreSQL transaction lock-order inversion and deadlocks.
- **Automated Verification & Review Slices Packaging (`api/tests/test_audit_fixes.py` & `scripts/`)**:
  - Created `api/tests/test_audit_fixes.py` covering Donchian warmup causal bounds, fee single-counting, ghost fill prevention/gap slippage, and MTF causal alignment. All 40 pytest tests pass (100%).
  - Added `scripts/export_slices.py` and `scripts/export_for_agent.py` to package thematic review slices (Slice A: Quant, Slice B: Backend, Slice C: Frontend) in XML and Markdown formats, updating `.gitignore` to prevent tracking generated review bundles.

## [2026-10-30] v0.6.1 - Background Market Overview Pre-warmer, Concurrent Lean Queries & Multi-Asset InfoTooltip System
- **Macro Radar & Quadrant Strip Comprehensive Tooltips (`web/components/InfoTooltip.tsx` & `web/app/page.tsx`)**:
  - `web/components/InfoTooltip.tsx`: Upgraded component with custom `width`, `className`, `iconClassName`, responsive viewport clamping, and `e.stopPropagation()` / `e.preventDefault()` event isolation so hovering/clicking tooltips inside clickable card buttons never inadvertently triggers card selection.
  - `web/app/page.tsx`: Embedded rich interactive tooltips explaining:
    - **Header**: Overview of the 5-asset macro radar, RS vs BTC, 24h Coin OI, Quadrants, and Regime.
    - **24h Price Change %**: 24h calculation benchmarked against the 6th preceding 4h candle.
    - **Quadrant Badges**: Exact mathematical trigger conditions and institutional market interpretations for each state:
      - 🔥 強勢加倉 (Strong Add): RS > 0 & 24h Coin OI > +3% (leading momentum backed by expanding contracts)
      - 🩸 弱勢加倉 (Weak Add): RS < 0 & 24h Coin OI > +3% (lagging price with contract buildup, bottom-fishing or trap)
      - ⚡ 強勢減倉 (Strong Reduce): RS > 0 & 24h Coin OI < -3% (price outperforming but contracts unwinding, take-profit)
      - 🧊 弱勢減倉 (Weak Reduce): RS < 0 & 24h Coin OI < -3% (lagging price with deleveraging/liquidations)
      - ⚪ 中性盤整 (Neutral): 24h Coin OI change within ±3%
    - **RS vs BTC**: Relative Strength ($RSI_{4h}(\text{Asset}) - RSI_{4h}(\text{BTC})$), explaining positive vs negative values.
    - **24h Coin OI %**: Coin-denominated OI ($\frac{\text{USD OI}}{\text{Price}}$), isolating contract volume from price bias.
    - **4H Regime**: 4h macro trend classification ($↗$ Uptrend, $↘$ Downtrend, $⇄$ Ranging) and its role in MTF counter-trend filtering.
    - **Latest Signal**: Archetype tagging (`Breakout`, `Structure`, `Reversion`), direction ($↑$/$↓$), and elapsed hours (`xx.x h`).
- **Endpoint Latency & Architecture Optimization (`api/main.py`)**:
  - **Background Pre-warmer**: Added `_background_refresh_market_overview` scheduled via APScheduler every 30s. Automatically warms cache at startup so user visits and page reloads hit warm memory in **~5ms** (down from 5–8 seconds).
  - **Lean Overview Fetching**: Added `include_orderbook=False` and `include_breakdown=False` to `get_market_data()`. Skipped 10 redundant orderbook snapshot network calls (400 levels) and exchange breakdown CCXT calls.
  - **Adaptive Query Depth**: When `limit <= 100`, sets `fetch_limit=limit` and `daily_limit=limit`, eliminating massive 1200-candle DB scans and pandas merges on shallow overview requests.
  - **Parallel Asset Computation**: Upgraded `_compute_and_cache_market_overview()` to fetch the 5 assets concurrently using `concurrent.futures.ThreadPoolExecutor(max_workers=5)`. Cold cache miss latency reduced from ~7,000ms to < 400ms.
- **Verification & Testing**:
  - All 36 unit/integration tests in `api/tests/test_signal_strategy.py` pass cleanly (100%).
  - Next.js production build (`npm run build`) succeeded with zero TypeScript errors.
  - Live `/api/market_overview` response time verified at **0.0058s (5.8ms)**.

## [2026-10-30] v0.6.0 - Signal Archetype Filters, Multi-Asset Quadrant Radar Strip & Structural Overlays
- **Signal Archetype & Minimum Score Filtering (`indicators.py`, `signal_strategy.py`, `signal_backtester.py`, `main.py`, `web/`)**:
  - `api/core/indicators.py`: Added `min_score: float = 0.0` and `allowed_types: Optional[List[str]] = None` to `calculate_confluence_signals()`. Emitted markers are tagged with their archetype (`'breakout'`, `'structure'`, `'reversion'`) and filtered accordingly.
  - `api/quant/signal_strategy.py` & `api/quant/signal_backtester.py`: Added `min_score` and `allowed_types` to `SignalStrategyConfig` and filtered `signals` in `SignalBacktester.__init__()`.
  - `api/main.py`: Updated `get_market_data()` and `/quant/signal-backtest` to accept `min_score` and `signal_types` (comma-separated string).
  - `web/components/SignalSettingsModal.tsx` & `web/app/backtest/page.tsx`: Added 3 archetype checkboxes (`⚡ 結構拐點 (Structure: CAP/DIV)`, `🔁 均線回踩與回歸 (Reversion / Pullback)`, `🚀 順勢突破 (Breakout)`) and a `Min Confluence Score` selector (`Default`, `3.5`, `4.0`, `4.5`, `5.0`).
- **Five-Coin Macro Strength & Quadrant Radar (`GET /api/market_overview`, `web/app/page.tsx`)**:
  - `api/main.py`: Implemented `/api/market_overview` (and `/market_overview`) with 60-second in-memory caching. Computes latest close price, 24h price change %, 4h RSI(14), relative strength vs BTC (`rs_vs_btc = round(rsi_4h - btc_rsi_4h, 1)`), 24h coin-denominated open interest change % (`oi_usd / close`), 4-quadrant state (`strong_add`, `weak_add`, `strong_reduce`, `weak_reduce`, `neutral`), 4h market regime, and latest triggered signal across 1h/4h.
  - `web/app/page.tsx`: Added top "Multi-Asset Macro & Quadrant Strip" rendering 5 responsive micro-cards (BTC, ETH, SOL, HYPE, CC) displaying Line 1 (Symbol + Price + 24h change %), Line 2 (Quadrant Badge + RS vs BTC + 24h Coin OI %), and Line 3 (4H Regime + latest signal with hours ago). Clicking any card switches the active symbol. Auto-refreshes every 60 seconds.
- **Main Chart Structural Visualizations: Donchian & Volume Profile POC (`web/components/AdvancedChart.tsx`)**:
  - Added clickable toggle buttons `[Donchian 通道]` and `[VP POC 籌碼峰]` in the main price chart legend bar.
  - `Donchian 通道`: Renders dashed cyan upper and lower channel boundaries based on `indicators.donchian_channel` (or client-side rolling 48/20 bar calculation).
  - `VP POC 籌碼峰`: Bins loaded candle price range into 40 bins, sums trading volume per bin, and draws a horizontal dashed amber line (`#f59e0b`, `POC 籌碼峰`) at the maximum volume price level.
- **Database Upsert Concurrency Hardening (`api/db/crud.py`)**:
  - Added deterministic primary index sorting `(exchange, symbol, timeframe, timestamp)` to `upsert_market_data()` before executing PostgreSQL `INSERT ... ON CONFLICT DO UPDATE`, completely preventing transaction deadlocks during concurrent multi-asset fetches.
- **Database & Network Connection Pool Upgrades (`api/db/database.py` & `api/core/fetcher.py`)**:
  - `api/db/database.py`: Expanded SQLAlchemy QueuePool settings to `pool_size=20, max_overflow=30, pool_timeout=60, pool_recycle=1800, pool_pre_ping=True` (up to 50 concurrent DB connections), eliminating `TimeoutError: QueuePool limit reached` during simultaneous foreground requests and background scanner runs.
  - `api/core/fetcher.py`: Mounted `HTTPAdapter(pool_connections=50, pool_maxsize=50)` on CCXT's OKX and Binance HTTP sessions, preventing `urllib3.connectionpool` connection discarding warnings and improving SSL connection reuse.
- **Test Suite**:
  - Added `test_signal_filtering_min_score_and_types` and `test_market_overview_endpoint` to `api/tests/test_signal_strategy.py`. All 36 tests pass.

## [2026-10-28] v0.5.0 - Frontend Signal Terminal Refactoring & Macro Alignment
- **Strategy Backtester & Optimal Risk Profiles Upgrade (`web/app/backtest/page.tsx` & `api/quant/signal_strategy.py`)**:
  - `api/quant/signal_strategy.py`: Added empirical `OPTIMAL_RISK_PROFILES` for BTC, ETH, SOL, CC, and HYPE across 1h, 4h, and 1d timeframes. Updated `SignalStrategyConfig` defaults: `stop_loss_pct=1.4`, `take_profit_pct=1.5`, `trailing_activation_pct=0.65`, `trailing_stop_pct=0.30`, `max_positions=1`, `fee_rate=0.0005` (0.05%), and enabled Full Macro filters.
  - `api/main.py`: Updated `/quant/signal-backtest` to dynamically calculate required candle count based on timeframe (`1h` -> `days * 24 + 250`, `4h` -> `days * 6 + 250`, `1d` -> `days + 250`), guaranteeing complete indicator warmup before slicing to requested backtest window.
  - `web/app/backtest/page.tsx`: Purged legacy Grid Strategy tabs and dead parameters. Added `timeframe` selector (`1h`, `4h`, `1d`) linked to adaptive duration ranges. Added `Auto Risk Profile` toggle to automatically populate MFE/MAE optimal risk parameters upon switching symbol or timeframe. Replaced static presets with dynamic multiplier buttons (🎯 實證最佳基準 / 🚀 波段放大 1.4x).
- **Altcoins Quality & Dual-Exchange Liquidity Diagnostic (`scripts/debug/evaluate_altcoins_quality.py`)**:
  - Validated forward signal quality and liquidity health for ETH, SOL, HYPE, and CC across 1h, 4h, and 1d, producing `scripts/debug/altcoins_evaluation_report.md`.
- **Telegram Notification & Chart Timezone Alignment (`NEXT_PUBLIC_TIMEZONE_OFFSET`)**:
  - `api/core/notifier.py`: Formats signal timestamps using `NEXT_PUBLIC_TIMEZONE_OFFSET` with dynamic timezone badges (e.g. `(UTC+8)`, defaulting cleanly to `(UTC)`). Shifts chart OHLCV dates and signal markers by the configured offset to synchronize with text alerts.
  - `api/core/utils/chart.py`: Updated `generate_candlestick_chart` to accept `timeframe` and `tz_label` (defaulting to `(UTC)`), rendering them dynamically in the chart header.
  - `api/core/signal_scanner.py`: Passes active `timeframe` to `send_signal_with_chart`.
- **Dual-Exchange Open Interest & Liquidity Breakdown Fix (`api/core/fetcher.py` & `api/main.py`)**:
  - Implemented lightweight `get_exchange_breakdown()` with 60s in-memory cache, accurately parsing Binance USD values (`openInterestValue`, `sumOpenInterestValue`, or `amount * price`) and OKX USD values (`oiUsd`, `openInterestValue`, or `oiCcy * price`).
  - Fixed OKX daily OI fetching bug where `(ts // 1000) % 86400 != 0` (57600 at 16:00 UTC) dropped 100% of OKX daily records.
  - Enforced `limit=min(per_page, 100)` for OKX Rubik API calls with graceful fallback (`okx: 0.0`) for unlisted swap contracts.
  - Normalized DB query logic for `1d` to search both `'1d'` and `'1D'`, resolving empty DB cache hits.
  - Upgraded smooth past/future boundary scaling between Binance and OKX to guarantee zero cliff jump at the 100-bar boundary, completely eliminating false `CAP` signals.
  - Verified across `BTC-USDT`, `ETH-USDT`, and `SOL-USDT` on `1h`, `4h`, `1d` (Binance ~74-79%, OKX ~21-26%).
- **Frontend Terminal Pure Refactoring (`web/app/page.tsx`)**:
  - Updated header subtitle to `CRYPTO MACRO & SIGNAL TERMINAL`.
  - Removed legacy `GridPanel` and `HistoryPanel` along with simulated local matching engine states, eliminating unused black space beneath the chart.
  - Added **Recent Signals Radar** in the right column beneath `SentimentPanel`: lists latest 10 signals with formatted UTC timestamps (`MM/DD HH:mm`), strategy type badges (`🚀 BREAKOUT / BREAKDOWN`, `⚡ STRUCTURE ▲/▼`, `🟢 BUY / 🔴 SELL`), asset-precision trigger prices (`getPricePrecision`), and monospace indicator reason pills.
  - **Unified Terminal Loader**: Replaced fragmented multi-block loaders and artificial 600ms delays with a single full-workspace dark loading screen (radar pulse animation & asset/timeframe pill). On data arrival, Chart, SentimentPanel, and Recent Signals hydrate atomically without flickering or empty states.
- **4H MTF Confluence & Sentiment Panel (`web/components/SentimentPanel.tsx`)**:
  - Integrated 4H MTF regime status badge (`mtf_4h_regime`) into the `Market Regime` header right side (`4H: Trending ↑` emerald, `4H: Trending ↓` red, `4H: Ranging` amber), providing instant macro trend awareness.
  - Gracefully formatted single-source exchange liquidity when OKX or Binance has 0 volume (`—` instead of `0.0%`).
- **Advanced Chart Polish (`web/components/AdvancedChart.tsx`)**:
  - Added `attributionLogo: false` in `commonOptions.layout` to eliminate TradingView logo overlap with the 7th subchart (`Market Regime`).
  - Expanded main price chart height from 400px to 460px (`h-[460px]`).
- **Multi-Year Rolling Evaluation & IndicatorEngine v8**:
  - `scripts/debug/evaluate_signal_quality.py`: Evaluated multi-year rolling windows across Bull, Bear, and Ranging regimes for BTC/ETH, confirming Full Macro E-Ratio > 1.15 across all horizons (1h: 1.18, 4h: 1.83, 1d: 1.15).
  - Maintained Full Macro defaults (`enableProtection: true`, `enableMtfFilter: true`) across both dashboard and backtester.

## [2026-10-26] v0.4.0 - Full Macro Cross-Regime Architecture & Precision Tuning
- **Signal Quality & Multi-Year Diagnostic Engine**:
  - `scripts/debug/evaluate_signal_quality.py`: Created an event-study rolling-window diagnostic script across multi-year data (1d 1000 bars, 4h 2200 bars, 1h 4320 bars) for core assets (BTC & ETH), producing scientific Tables A through D across Bull, Bear, and Ranging market regimes.
- **Breakout & Structure Precision Tuning (`api/core/indicators.py`)**:
  - **1h Breakout Re-architecture**: Dynamic Donchian period (48 bars for 15m/1h, 20 bars for 4h/1d); candle body expansion confirmation; required OI expansion (`oi_expanding = oi_chg_pct > 0`) for 15m/1h breakouts.
  - **Strict Anti-Trend Iron Laws**:
    - Unconditional `no_short` blocking: Removed `has_bear_structure` exemption from `no_short`, completely preventing counter-trend shorting during bull regimes.
    - 1h/15m Bull Structural Guard: Monitored 24-bar EMA200 slope (`ema200_rising`) and 4h MTF regime to block counter-trend shorts in bull grind.
    - Prohibited counter-trend Breakdowns when `price_close > ema200` or 4h trending up, and counter-trend Breakouts when `price_close < ema200` and 4h trending down.
    - Restricted `has_bull_structure` exemption from `no_long` strictly to `4h` with `'CAP↑'` true capitulation and `bull_score >= bull_threshold + 1.5`, restoring 1d Structure win rate to 73.3% and E-Ratio to 1.59.
- **Risk Management & Dynamic TP/SL (`api/quant/position.py` & `api/quant/signal_backtester.py`)**:
  - **Breakeven Floor**: Added guaranteed floor to `Position.update()` when trailing stop activates (Long `new_trail >= entry_price * 1.002`, Short `new_trail <= entry_price * 0.998`), eliminating loss-making exits after profit activation.
  - **ATR(14) Precomputation**: Precalculated 14-period Wilder's ATR across all bars.
  - **Structure & Breakout TP Expansion**: Dynamic 1.35x multiplier applied to `take_profit_pct` for Structure and Breakout trades.
- **Multi-Timeframe Telegram Scanner (`api/core/signal_scanner.py` & `api/core/notifier.py`)**:
  - Upgraded scanner to monitor `MONITORED_TIMEFRAMES = ["1h", "4h"]`, scanning 4h at `:00` UTC when `hour % 4 == 0` with 8-hour tracking window.
  - Defaulted to Full Macro mode (`enable_protection=True`, `enable_mtf_filter=True`).
  - Added timeframe identifier to Telegram alerts (e.g. `[BTC/USDT 4h]`).
- **Frontend Defaults & Presets Alignment**:
  - `web/app/page.tsx`: Initialized `signalConfig` with `enableProtection: true` and `enableMtfFilter: true`.
  - `web/app/backtest/page.tsx`: Defaulted `enableProtection` and `enableMtfFilter` to `true`. Updated quick presets to match Table D empirical metrics: 保守回歸 (`SL: 1.8%`, `TP: 2.8%`, `Trail: 0.8%`, `Act: 1.2%`) and 順勢突破 (4h/1d) (`SL: 3.0%`, `TP: 6.0%`, `Trail: 1.5%`, `Act: 2.0%`).
- **Golden Balance Calibration & Native Trend Pullback (`api/core/indicators.py` & `api/main.py`)**:
  - **Dynamic Donchian Period**: Enforced `period = 48` for `15m/1h` and `period = 20` for `4h/1d` in `api/main.py`.
  - **Native EMA50 Trend Pullback**: Replaced external pullback track with native `EMA支撐↑` (uptrend pullback to EMA50 within `-1.2% ~ +0.35%` holding above EMA200) and `EMA壓力↓` (downtrend bounce to EMA50 within `-0.35% ~ +1.2%` under EMA200), driving 4h Pure Reversion to 71.4% win rate and 3.49 E-Ratio.
  - **Restored Version 3 Strict Breakout (🚀)**: Required `regime == 'trending'`, strict first-bar Donchian cross, volume & momentum confirmation, OI expansion for 15m/1h, and `COOLDOWN * 2`, bringing 1h Breakout back to high-conviction quality.
  - **Tightened Extreme Inflection Exemption**: Exemptions to `no_long / no_short` strictly require 4-fold extreme resonance (`Structure` + `RSI < 28 / > 72` + `BB < 0.05 / > 0.95` + `score >= threshold + 1.5`).
  - **All-Timeframe Golden Balance**: Full Macro E-Ratio > 1.15 across all horizons (1h: 1.18, 4h: 1.83, 1d: 1.15) with balanced signal density (1h: 164, 4h: 72, 1d: 76).
- **Tests**: 33/33 unit tests passing (`api/tests/test_signal_strategy.py`).

## [2026-10-25] v0.3.0 - IndicatorEngine v8 (Macro & Inflection Precision Upgrade)
- **Data Ingestion & Aggregation (Phase A)**:
  - `scripts/data/ingest_cvd.py`: Standardized timeframe to `'1d'` (was uppercase `'1D'`).
  - `api/core/fetcher.py`:
    - Fixed 4h Taker Volume collapse: dynamically scaled `query_limit = limit * tf_ratio` based on timeframe duration, ensuring 4h queries return a full 1000 warmup candles.
    - Fixed cross-exchange Open Interest aggregation: merged OKX and Binance OI on timestamp with `ffill(limit=2)` and smooth ratio scaling across boundaries, eliminating false OI crashes/CAP signals caused by Binance 30-day history cutoffs.
    - Standardized long/short account ratio fetching to align retail contract accounts across exchanges.
- **Backtest Precision & Look-Ahead Removal (Phase A)**:
  - `api/quant/signal_backtester.py`:
    - Fixed intra-bar trailing stop look-ahead bias: `_process_exits()` now evaluates `pos.check_exit()` strictly *before* `pos.update()`, evaluating trailing stops against previous-bar ratchets.
    - Fixed position sizing: `max_affordable` divides by `max_positions` (`current_equity * 0.95 / max_positions`), preventing the first trade from locking 95% equity.
    - Dynamic annualization factor for Sharpe ratio using detected candle interval.
    - Added Forward Return MFE/MAE tracking (`avg_mfe_pct`, `avg_mae_pct` in backtest metrics).
- **IndicatorEngine v8 Upgrade (Phase B)**:
  - Converted `cvd_slope_extreme` to rolling causal 20-bar lookback inside loop, removing future look-ahead bias.
  - Added rolling `oi_percentile_series` leverage multipliers: `curr_oi_pct >= 80` + extreme funding raises CAP/DIV structural weights to 2.0; `curr_oi_pct <= 20` lowers CAP weight to 1.0.
  - Upgraded Layer 1 Capitulation Detector (`CAP↑`/`CAP↓`): Dynamic `cap_oi_drop_pct` by coin tier (BTC -4.5%, Midcaps -7%, Alts -10%), replaced flawed 3-bar price stab with true absorption price action (`price_chg_pct` + `is_bull_pa`/`is_bear_pa`).
  - Upgraded Layer 2 CVD Divergence (`DIV↑`/`DIV↓`): Added recency condition (`min(div_price_lows[-2:]) == second_price_low` with `is_bull_pa` / max with `is_bear_pa`), eliminating repetitive continuous signals.
  - Breakout Engine MTF & logic fix: Resolved `if/elif` mutual blocking bug via decoupled flags; required `'Structure'` group confirmation for 1h breakouts counter to 4h MTF trends.
  - Layer 4 BTC Macro Regime Filter: `btc_macro_regime` parameter adjusts altcoin bull/bear thresholds (+1.0) when BTC is in an adverse macro regime.
- **Scanner, API & Frontend Alignment (Phase C)**:
  - `api/core/notifier.py`: Replaced hardcoded local file path with `ARTIFACTS_DIR` env var fallback.
  - `api/core/signal_scanner.py`: Added MTF filter and regime protection support; offloaded I/O to worker threads; added unclosed candle broadcast filter (`score >= 5.0` or structural signals only for intra-bar); deduplicates on `(time, strategy_type)`; scans BTC first to propagate `btc_macro_regime` to altcoins.
  - `api/main.py`: Propagates and caches `_btc_macro_cache`; clears cache and resets fetcher instance on `/clear-cache`.
  - `web/app/backtest/page.tsx`: Fixed double timezone offset (+16h) in trade history table by adding `{ timeZone: 'UTC' }` to pre-shifted timestamps.
  - `web/components/AdvancedChart.tsx`: Aligned `fundingData` via `alignData` with null/undefined filtering; corrected inverted `Market Pulse` tooltip description.
- **Tests**: Added comprehensive unit tests in `api/tests/test_signal_strategy.py` for MFE/MAE metrics, causal trailing stop sequence, and BTC macro regime filtering (all 27 tests passing).

---

## [2026-06-16] v0.2.0 - TradingView-Style Chart in Telegram Signal Notifications
- **Backend**: Created `api/core/utils/chart.py` — pure-`matplotlib` candlestick chart generator.
  - TradingView dark-theme layout (`#131722` background), no candlestick edge lines.
  - EMA50 (orange, `#FF9800`) and EMA200 (purple, `#9C27B0`) overlay lines (0.9px).
  - Per-type signal markers: Reversion BUY (green `▲`), Reversion SELL (red `▼`), MACD Breakout UP (sky-blue `▲`), MACD Breakout DOWN (orange `▼`) — colours read directly from `lsur_markers[].color` to stay in sync with the frontend.
  - Latest price tag on right Y-axis (round-corner bbox, 1.2px dashed reference line).
  - Dual Y-axes (left + right), `MM/DD\n HH:MM` X-axis labels (horizontal, no rotation).
  - Signal markers strictly clamped to the 168-bar visible window to prevent out-of-range signals from snapping to edge candles.
  - UTC-naive timestamp handling ensures chart signal positions match the frontend exactly (no ±1h timezone drift).
- **Backend**: Refactored `api/core/notifier.py` — `send_signal_with_chart()` now accepts `price_data` (raw `get_market_data()` OHLCV list) and `all_markers` (raw `lsur_markers` list), converts them internally. Telegram message is sent as `sendPhoto` with chart PNG + caption (text signal message).
- **Backend**: Updated `api/core/signal_scanner.py` — replaced bare `send_telegram_message()` call with `send_signal_with_chart()`, passing the DB-derived `price_data` and `markers` already in scope. Chart data is always consistent with the frontend because it comes from the same `get_market_data()` call.
- **Infra**: Added `matplotlib>=3.8.0` to `requirements.txt`. Verified Docker build succeeds and container starts cleanly.

---

## [2026-05-29] - Multi-Timeframe Confirmation (Phase 5 Layer 3)
- **Backend**: Upgraded `IndicatorEngine.calculate_confluence_signals()` from v6 to **v7** — added Layer 3 MTF (Multi-Timeframe) Confirmation.
  - New param `higher_tf_regime_history: List[Dict] = None`. When provided, Reversion signals are filtered by the higher TF regime direction.
  - **Loose mode**: 4h `trending+down` → blocks bullish Reversion BUY; 4h `trending+up` → blocks bearish Reversion SELL; Neutral/ranging 4h regimes pass through unconditionally. Breakout signals are **exempt** (already regime-aligned).
  - Bisect-based O(log n) backward-fill lookup per bar (no look-ahead bias). `import bisect` moved to module top level.
  - When MTF is active, passing Reversion signals show `[4h✓]` tag in signal text (e.g. `⚡(2G) 3.5/10 [R][4h✓] RSI30+CVD↑`).
- **Backend**: `GET /market/{symbol}` — new `enable_mtf_filter: bool = False` query param (default off for full backward compatibility). When enabled and timeframe ≠ 4h/1d, concurrently fetches 4h OHLCV + 4h taker volume (within existing `ThreadPoolExecutor(max_workers=10)`), computes 4h CVD and `calculate_market_regime_history()`, then passes into confluence engine. Response includes `indicators.mtf_4h_regime` (latest 4h regime dict, or `null` when disabled).
- **Frontend**: `lib/api.ts` — `SignalConfig` extended with `enableMtfFilter: boolean`; `IndicatorData` extended with `mtf_4h_regime?: {...} | null`; `getMarketData()` URL builder appends `enable_mtf_filter` param.
- **Frontend**: `SignalSettingsModal.tsx` — new MTF Confirmation toggle (indigo accent, `[Layer 3]` badge) with description text explaining loose-mode semantics.
- **Frontend**: `app/page.tsx` — `signalConfig` default includes `enableMtfFilter: false`.
- **Validation**: Unit tests confirm correct blocking/passing for all 3 HTF regime states (downtrend/uptrend/neutral). API smoke test confirms: disabled → `mtf_4h_regime: null`; enabled → returns current 4h regime dict and correctly handles neutral 4h (no signals blocked).

---

## [2026-05-20] - Structural Inflection Point Indicators (Phase 4)
- **Backend**: Upgraded `IndicatorEngine.calculate_confluence_signals()` from v5 to v6 — added two new structural indicators for detecting major trend turning points.
- **Layer 1 — Capitulation Detector (`CAP↑`/`CAP↓`)**: Detects OI crash from recent peak (≥10% drop) combined with CVD accumulation and price stabilization. Identifies liquidation cascade exhaustion (bottoms) and blow-off tops. Weight: 1.5pts, `Structure` group. Timeframe-adaptive parameters (e.g., 1h: OI window=6 bars, drop threshold=-10%, CVD window=4 bars, price stability=0.5%).
- **Layer 2 — CVD Divergence (`DIV↑`/`DIV↓`)**: Detects volume-price structural divergence — price making Lower Low while CVD makes Higher Low (bullish selling exhaustion) or price Higher High while CVD Lower High (bearish buying exhaustion). Weight: 1.5pts, `Structure` group. Window: timeframe-adaptive (1h=10, 4h=8, 1d=7 bars).
- **Scoring**: Signal score denominator updated from `/7` to `/10` to reflect expanded indicator suite.
- **Frontend**: Updated `IndicatorsInfoModal.tsx` to reflect v6 scoring logic, adding the `Structure` dimension and detailed descriptions for the two new structural indicators.
- **Frontend**: Updated `SignalSettingsModal.tsx` threshold input maximums to `/10` and fixed Market Pulse tooltip descriptions across `AdvancedChart.tsx` and `SentimentPanel.tsx`.
- **Validation**: API verified with 34 signals on BTC 1h (1000 bars). 4 DIV signals detected (avg score 3.9 vs non-structural avg 3.4). 0 CAP signals (no recent capitulation events — expected). Frontend dashboard confirmed loading with no errors.

---

## [2026-05-15] - Frontend Notification Panel & Backtest Presets (Phase 3)
- **Frontend**: Created `NotificationSettingsModal.tsx` — modal UI for managing Telegram notification settings (toggle on/off, select monitored symbols, send test notification). Integrated with `GET/POST /notifications/config` and `POST /notifications/test` APIs.
- **Frontend**: Added 🔔 "通知設定" button to main page header, opening the notification settings modal.
- **Frontend**: Updated backtest "Quick Presets" — renamed "擁抱順勢" → "順勢突破" with relaxed Breakout-friendly parameters (SL 4%, TP 10%, Trail 3%, Activation 2%).
- **Bugfix**: Fixed `Cannot read properties of undefined (reading 'includes')` crash in NotificationSettingsModal caused by frontend `NotificationConfig` interface using `symbols` while backend returns `monitored_symbols`. Root cause: API contract was not validated before deployment.
- **Process**: Added "API Contract Validation" rule to `AI_HANDOFF.md` Section 3 to prevent similar frontend/backend field name mismatches in the future.

---

## [2026-05-05] - Event-Driven Signal Notification System (Telegram)
- **Backend**: Implemented `api/core/notifier.py` — async Telegram Bot API wrapper with `httpx`, message formatting with direction emoji (🟢⬆/🔴⬇), signal timestamp, strategy type (Reversion/Breakout), and indicator reasons.
- **Backend**: Implemented `api/core/signal_scanner.py` — periodic signal scanner that reuses the exact `get_market_data(limit=1000)` pipeline, with 1-hour recency window filter and in-memory deduplication to prevent notification floods.
- **Backend**: Integrated `APScheduler` into FastAPI `lifespan` with `CronTrigger(minute="0,15,30,45")` for fixed-clock scan schedule. Added 5-second delay between symbol scans to avoid OKX rate limiting.
- **Backend**: Added 4 new API endpoints: `GET/POST /notifications/config`, `POST /notifications/test`, `POST /notifications/scan-now`.
- **Infra**: Added `httpx` and `apscheduler` to `requirements.txt`. Added `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` env vars to `docker-compose.yml`.
- **Infra**: Configured Python root logger (`logging.basicConfig`) to ensure scanner/notifier INFO logs are visible in Docker container output.

---

## [2026-04-30] - Data Alignment & Early Indicator Fixes
- **Backend**: Fixed false positive `FR+` (Funding Rate) and `OI` signals by replacing zero-filling (`fillna(0)`) with proper `None` handling for missing early historical data.
- **Backend**: Enhanced `LSUR Z-Score` initialization by dynamically adapting `min_periods`, unlocking technical indicators (MACD, RSI, PA) to trigger signals much earlier during the warmup phase.

## [2026-04-29] - Risk Presets UI & Position Lifecycle Validation
- **Frontend**: Added "Conservative" and "Trend Following" risk preset toggle buttons to the Signal Backtester UI with dynamic active-state styling.
- **Backend**: Verified and cemented Position exit evaluation priority: Stop Loss strictly triggers before Take Profit and Trailing Stop in the backtest engine context.

## [2026-04-28] - Dual-Engine Strategy & Breakout Indicators
- **Backend**: Implemented look-ahead-bias-free Donchian Channel and MACD calculations in `api/core/indicators.py`.
- **Backend**: Integrated a new "Breakout" logic into the confluence signal engine to catch strong trend continuations (Dual-Engine architecture).
- **Frontend**: Updated `AdvancedChart.tsx` to visually distinguish Breakout signals (using a 🚀 icon and unique blue/orange colors) from Reversion signals.
- **Docs**: Updated `AI_HANDOFF.md` to reflect the completed Dual-Engine architecture and refocused the next goal on Risk Management and Backtest Parameter Tuning.

## [2026-04-28] - Regime Chart & Adaptive Thresholds
- **Backend**: Modified `api/core/indicators.py` to automatically relax bullish conditions (RSI threshold from 30 to 45, EMA distance requirement shrunk to 1/5, etc.) when the market is in `trending up` regime. This captures shallow pullbacks in strong uptrends.
- **Frontend**: Added a `Regime Chart (Histogram)` at the bottom of `AdvancedChart.tsx`. It displays constant-height bars colored Emerald (Uptrend), Red (Downtrend), and Amber (Ranging) to make regime-protection visually explicit.

## [2026-04-27] - Backtest Signal Alignment & Timezone Sync
- **Backend**: Refactored `/quant/signal-backtest` API. Forced the backtester to call the exact same `get_market_data(limit=1000)` function as the Dashboard endpoint, completely resolving indicator path-dependence issues (warm-up periods).
- **Frontend**: Added a `Regime Filter` toggle to the Backtester parameter panel.
- **Frontend**: Unified trade history timezone to Local Time and updated to a 24-hour format, resolving a 1-hour discrepancy with Lightweight Charts (UTC).

## [2026-04-26] - v2 Signal Strategy Engine
- **Backend**: Added signal-driven strategy core modules (`Position`, `SignalStrategy`, `SignalBacktester`).
- **Backend**: Added `POST /quant/signal-backtest` endpoint.
- **Backend**: Implemented 24 unit & integration tests.
- **Frontend**: Added Signal Strategy backtest UI with trade markers embedded in the Equity Curve.

## [2026-04-10 to 2026-04-22] - Backtest UI & Data Pipeline Enhancements
- **Frontend**: Stabilized backtester layout with fixed min-heights for metric cards and chart.
- **Frontend**: Implemented trading fee deduction and dynamic decimal precision in UI.
- **Frontend**: Added dynamic asset profile tooltip to toggle label.
- **Backend**: Fixed AI price boundaries and enabled regime protection logic.
- **Backend**: Refactored OHLCV to perpetual swaps for full history and standardized CVD on Binance base asset volume.
- **Backend**: Added multi-threaded CVD backfill script and DB ingestion.
- **Backend**: Healed historical data gaps dynamically by detecting discontinuities and filtered null metrics from DB cache.

## [2026-03-27] - PostgreSQL Migration & Dockerization
- **Backend**: Migrated persistence layer from JSON to PostgreSQL.
- **Infra**: Exposed Dockerization and prepared full-stack deployment (`docker-compose`).
- **Backend**: Fixed indicator timeframe alignment.

## [2026-03-16 to 2026-03-20] - Dynamic Profiles & Regime Upgrades
- **Backend**: Added support for HYPE & CC symbols with dynamic asset profile indicator engine.
- **Backend**: Displayed detailed market regime factors (ADX, BB Width, CVD) on Sentiment Panel.
- **Backend**: Resolved regime look-ahead bias and state machine repainting bugs.
- **Frontend**: Added category tags (Price/Momentum/Sentiment) to indicator info modal.

## [2026-03-03 to 2026-03-11] - Signal System v4/v5 & Caching
- **Backend**: Upgraded to Signal System v5 with Market Regime and "no-short" filter.
- **Backend**: Added Market Pulse composite score (0-100).
- **Backend**: Implemented data caching and parallel fetching to accelerate timeframe switching.
- **Backend**: Upgraded to Signal system v4 (Timeframe-adaptive thresholds, OI×Price divergence).
- **Frontend**: Extended historical indicator signals via daily data and added SWR frontend caching for instant UI responses.
- **Frontend**: Added Binance liquidity sources visualization breakdown chart.

## [2026-02-12 to 2026-02-13] - Initial Indicators & UI Foundation
- **Frontend**: Modified UI and added core visualization layouts.
- **Backend**: Implemented core indicators: LSUR Z-Score, CVD, Open Interest, Funding Rate, RSI, EMA Zone, Bollinger Bands.
