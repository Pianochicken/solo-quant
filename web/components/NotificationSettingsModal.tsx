import { useState, useEffect, useCallback } from 'react';
import { X, BellRing, Send, Loader2, RefreshCw, Database, NotebookTabs, ArrowUpRight, ArrowDownRight, CheckCircle2, AlertCircle } from 'lucide-react';
import {
    NotificationConfig,
    SignalLedgerResponse,
    getNotificationConfig,
    updateNotificationConfig,
    getNotificationLedger,
    sendTestNotification,
} from '@/lib/api';
import { getPricePrecision } from '@/lib/utils';

interface NotificationSettingsModalProps {
    isOpen: boolean;
    onClose: () => void;
    initialTab?: 'settings' | 'ledger';
}

const AVAILABLE_SYMBOLS = ['BTC/USDT', 'ETH/USDT', 'SOL/USDT', 'HYPE/USDT', 'CC/USDT'];

function formatLocalSignalTime(timeSec: number, isMacro: boolean): string {
    const d = new Date(timeSec * 1000);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    if (isMacro) {
        return `${y}/${m}/${day}`;
    }
    const h = String(d.getHours()).padStart(2, '0');
    const min = String(d.getMinutes()).padStart(2, '0');
    return `${m}/${day} ${h}:${min}`;
}

function formatSignedPct(val?: number | null): string {
    if (val === null || val === undefined || !Number.isFinite(val)) return '—';
    const prefix = val > 0 ? '+' : '';
    return `${prefix}${val.toFixed(2)}%`;
}

function pctToneClass(val?: number | null): string {
    if (val === null || val === undefined || !Number.isFinite(val)) return 'text-zinc-500';
    if (val > 0) return 'text-emerald-400';
    if (val < 0) return 'text-rose-400';
    return 'text-zinc-300';
}

export function NotificationSettingsModal({ isOpen, onClose, initialTab = 'settings' }: NotificationSettingsModalProps) {
    const [activeTab, setActiveTab] = useState<'settings' | 'ledger'>(initialTab);
    const [config, setConfig] = useState<NotificationConfig | null>(null);
    const [isLoading, setIsLoading] = useState(false);
    const [isSaving, setIsSaving] = useState(false);
    const [isTesting, setIsTesting] = useState(false);
    const [error, setError] = useState<string | null>(null);

    const [ledger, setLedger] = useState<SignalLedgerResponse | null>(null);
    const [ledgerLoading, setLedgerLoading] = useState(false);
    const [ledgerError, setLedgerError] = useState<string | null>(null);
    const [ledgerModeFilter, setLedgerModeFilter] = useState<'all' | 'legacy_v8' | 'macro_cycle'>('all');
    const [ledgerSymbolFilter, setLedgerSymbolFilter] = useState<string>('all');
    const [testDialog, setTestDialog] = useState<{ status: 'success' | 'error'; title: string; message: string } | null>(null);

    const fetchConfig = useCallback(async () => {
        setIsLoading(true);
        setError(null);
        try {
            const data = await getNotificationConfig();
            setConfig(data);
        } catch (err: any) {
            setError(err.message || 'Failed to load config');
        } finally {
            setIsLoading(false);
        }
    }, []);

    const fetchLedger = useCallback(async () => {
        setLedgerLoading(true);
        setLedgerError(null);
        try {
            const res = await getNotificationLedger({
                strategy_mode: ledgerModeFilter === 'all' ? undefined : ledgerModeFilter,
                symbol: ledgerSymbolFilter === 'all' ? undefined : ledgerSymbolFilter,
                limit: 100,
            });
            setLedger(res);
        } catch (err: any) {
            setLedgerError(err.message || 'Failed to load live signal ledger');
        } finally {
            setLedgerLoading(false);
        }
    }, [ledgerModeFilter, ledgerSymbolFilter]);

    useEffect(() => {
        if (isOpen) {
            setActiveTab(initialTab);
            setTestDialog(null);
            fetchConfig();
        } else {
            setTestDialog(null);
        }
    }, [isOpen, initialTab, fetchConfig]);

    useEffect(() => {
        if (!testDialog) return;
        const onKeyDown = (e: KeyboardEvent) => {
            if (e.key === 'Escape') {
                setTestDialog(null);
            }
        };
        window.addEventListener('keydown', onKeyDown);
        return () => window.removeEventListener('keydown', onKeyDown);
    }, [testDialog]);

    useEffect(() => {
        if (isOpen && activeTab === 'ledger') {
            fetchLedger();
        }
    }, [isOpen, activeTab, fetchLedger]);

    const handleSave = async () => {
        if (!config) return;
        setIsSaving(true);
        setError(null);
        try {
            const updated = await updateNotificationConfig(config);
            setConfig(updated);
            onClose();
        } catch (err: any) {
            setError(err.message || 'Failed to save config');
        } finally {
            setIsSaving(false);
        }
    };

    const handleTestNotification = async () => {
        setIsTesting(true);
        setError(null);
        try {
            const res = await sendTestNotification();
            if (res.status === 'success') {
                setTestDialog({
                    status: 'success',
                    title: '測試通知已發送',
                    message: '已成功送出測試訊息至 Telegram，請查看您的聊天室確認接收狀態。',
                });
            } else {
                setTestDialog({
                    status: 'error',
                    title: '測試通知發送失敗',
                    message: res.message || '無法送出測試通知，請確認 TELEGRAM_BOT_TOKEN 與 TELEGRAM_CHAT_ID 設定。',
                });
            }
        } catch (err: any) {
            setTestDialog({
                status: 'error',
                title: '測試通知發送失敗',
                message: err?.message || '無法送出測試通知，請確認 TELEGRAM_BOT_TOKEN 與 TELEGRAM_CHAT_ID 設定。',
            });
        } finally {
            setIsTesting(false);
        }
    };

    const toggleSymbol = (symbol: string) => {
        if (!config) return;
        const newSymbols = config.monitored_symbols.includes(symbol)
            ? config.monitored_symbols.filter(s => s !== symbol)
            : [...config.monitored_symbols, symbol];
        setConfig({ ...config, monitored_symbols: newSymbols });
    };

    if (!isOpen) return null;

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm">
            <div
                className={`bg-zinc-900 border border-zinc-800 rounded-2xl w-full ${
                    activeTab === 'ledger' ? 'max-w-4xl' : 'max-w-md'
                } max-h-[90vh] shadow-2xl flex flex-col transition-all`}
            >
                <div className="px-6 py-4 border-b border-zinc-800 flex items-center justify-between gap-3 bg-zinc-900/90 rounded-t-2xl shrink-0">
                    <div className="flex items-center gap-3 flex-wrap">
                        <BellRing className="w-5 h-5 text-blue-400" />
                        <h2 className="text-lg font-bold text-zinc-100">通知中心與實盤帳本</h2>
                        <div className="flex bg-zinc-950/90 rounded-lg p-0.5 border border-zinc-800 ml-1">
                            <button
                                onClick={() => setActiveTab('settings')}
                                className={`px-3 py-1 rounded-md text-xs font-medium transition-colors ${
                                    activeTab === 'settings'
                                        ? 'bg-blue-600/20 text-blue-300 border border-blue-500/30'
                                        : 'text-zinc-400 hover:text-zinc-200'
                                }`}
                            >
                                推播設定
                            </button>
                            <button
                                onClick={() => setActiveTab('ledger')}
                                className={`px-3 py-1 rounded-md text-xs font-medium transition-colors flex items-center gap-1.5 ${
                                    activeTab === 'ledger'
                                        ? 'bg-purple-600/20 text-purple-300 border border-purple-500/30'
                                        : 'text-zinc-400 hover:text-zinc-200'
                                }`}
                            >
                                <NotebookTabs className="w-3.5 h-3.5" />
                                實盤推播帳本
                            </button>
                        </div>
                    </div>
                    <button onClick={onClose} className="p-1 rounded-md text-zinc-400 hover:text-white hover:bg-zinc-800 transition-colors">
                        <X className="w-5 h-5" />
                    </button>
                </div>

                {activeTab === 'settings' ? (
                    <>
                        <div className="p-6 space-y-5 overflow-y-auto">
                            {error && (
                                <div className="p-3 rounded-lg bg-red-900/30 border border-red-900/50 text-red-400 text-sm">
                                    {error}
                                </div>
                            )}

                            {isLoading || !config ? (
                                <div className="flex justify-center py-8">
                                    <Loader2 className="w-6 h-6 animate-spin text-blue-500" />
                                </div>
                            ) : (
                                <>
                                    {config.persisted !== false && (
                                        <div className="flex items-center justify-between px-3 py-2 rounded-lg bg-emerald-950/40 border border-emerald-800/40 text-xs text-emerald-300">
                                            <span className="flex items-center gap-1.5 font-medium">
                                                <Database className="w-3.5 h-3.5" />
                                                PostgreSQL 已持久化
                                            </span>
                                            <span className="text-[11px] text-emerald-400/80 font-mono">重啟保留開關與去重紀錄</span>
                                        </div>
                                    )}

                                    <div className="flex items-center justify-between gap-4">
                                        <div>
                                            <h3 className="text-sm font-medium text-zinc-200">Enable Telegram Alerts</h3>
                                            <p className="text-xs text-zinc-500 mt-1">Receive v8 &amp; 1D Macro Cycle signals via Telegram.</p>
                                        </div>
                                        <label className="relative inline-flex items-center cursor-pointer shrink-0">
                                            <input
                                                type="checkbox"
                                                className="sr-only peer"
                                                checked={config.enabled}
                                                onChange={(e) => setConfig({ ...config, enabled: e.target.checked })}
                                            />
                                            <div className="w-11 h-6 bg-zinc-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-blue-600"></div>
                                        </label>
                                    </div>

                                    <div className="pt-4 border-t border-zinc-800 flex items-center justify-between gap-4">
                                        <div>
                                            <h3 className="text-sm font-medium text-sky-300 flex items-center gap-1.5">
                                                🌊 每日 1D 大週期拐點推播 (Macro Cycle 1D)
                                            </h3>
                                            <p className="text-xs text-zinc-500 mt-1">
                                                每日日線收盤後（00:05 UTC / 08:05 UTC+8）自動檢查 Phase 1.6 大底、主升啟動、逃頂／轉熊防禦，含獨立現貨高檔大熱警戒與逃頂提醒。
                                            </p>
                                        </div>
                                        <label className="relative inline-flex items-center cursor-pointer shrink-0">
                                            <input
                                                type="checkbox"
                                                className="sr-only peer"
                                                checked={config.enable_macro_cycle_alerts ?? true}
                                                onChange={(e) => setConfig({ ...config, enable_macro_cycle_alerts: e.target.checked })}
                                            />
                                            <div className="w-11 h-6 bg-zinc-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-sky-600"></div>
                                        </label>
                                    </div>

                                    <div className="pt-4 border-t border-zinc-800 flex items-center justify-between gap-4">
                                        <div>
                                            <h3 className="text-sm font-medium text-purple-300 flex items-center gap-1.5">
                                                ⚡ v8 短波段推播 (1h / 4h)
                                            </h3>
                                            <p className="text-xs text-zinc-500 mt-1">
                                                每小時掃描 1h/4h 短波段買賣訊號；若只想專注 1D 大週期與現貨大熱賣出提醒，可直接關閉此項保持安靜。
                                            </p>
                                        </div>
                                        <label className="relative inline-flex items-center cursor-pointer shrink-0">
                                            <input
                                                type="checkbox"
                                                className="sr-only peer"
                                                checked={config.enable_v8_alerts ?? true}
                                                onChange={(e) => setConfig({ ...config, enable_v8_alerts: e.target.checked })}
                                            />
                                            <div className="w-11 h-6 bg-zinc-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-purple-600"></div>
                                        </label>
                                    </div>

                                    <div className={`pt-4 border-t border-zinc-800 space-y-3 transition-opacity ${
                                        (config.enable_v8_alerts ?? true) ? '' : 'opacity-50 pointer-events-none'
                                    }`}>
                                        <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-400">v8 掃描過濾與重繪保護</h3>

                                        <label className="flex items-center justify-between gap-3 cursor-pointer p-2.5 rounded-lg bg-zinc-950/60 border border-zinc-800/70">
                                            <div>
                                                <div className="text-xs font-medium text-zinc-200">4h MTF 趨勢共振過濾</div>
                                                <div className="text-[11px] text-zinc-500">1h 訊號需順應 4h 結構方向才推送</div>
                                            </div>
                                            <input
                                                type="checkbox"
                                                checked={config.enable_mtf_filter ?? true}
                                                onChange={(e) => setConfig({ ...config, enable_mtf_filter: e.target.checked })}
                                                className="w-4 h-4 rounded border-zinc-700 bg-zinc-900 text-blue-500 focus:ring-blue-500 focus:ring-offset-zinc-900"
                                            />
                                        </label>

                                        <label className="flex items-center justify-between gap-3 cursor-pointer p-2.5 rounded-lg bg-zinc-950/60 border border-zinc-800/70">
                                            <div>
                                                <div className="text-xs font-medium text-zinc-200">Full Macro 防禦過濾</div>
                                                <div className="text-[11px] text-zinc-500">套用跨幣與風險狀態保護，避免高風險逆勢訊號</div>
                                            </div>
                                            <input
                                                type="checkbox"
                                                checked={config.enable_protection ?? true}
                                                onChange={(e) => setConfig({ ...config, enable_protection: e.target.checked })}
                                                className="w-4 h-4 rounded border-zinc-700 bg-zinc-900 text-blue-500 focus:ring-blue-500 focus:ring-offset-zinc-900"
                                            />
                                        </label>

                                        <label className="flex items-center justify-between gap-3 cursor-pointer p-2.5 rounded-lg bg-zinc-950/60 border border-zinc-800/70">
                                            <div>
                                                <div className="text-xs font-medium text-amber-300">盤中預警模式 (未收盤搶先推播)</div>
                                                <div className="text-[11px] text-zinc-500">預設關閉防重繪；開啟後僅高強度 CAP/DIV 或 Score ≥ 5 才預警</div>
                                            </div>
                                            <input
                                                type="checkbox"
                                                checked={config.allow_intraday_prealert ?? false}
                                                onChange={(e) => setConfig({ ...config, allow_intraday_prealert: e.target.checked })}
                                                className="w-4 h-4 rounded border-zinc-700 bg-zinc-900 text-amber-500 focus:ring-amber-500 focus:ring-offset-zinc-900"
                                            />
                                        </label>
                                    </div>

                                    <div className="pt-4 border-t border-zinc-800">
                                        <h3 className="text-sm font-medium text-zinc-200 mb-3">Monitored Symbols</h3>
                                        <div className="grid grid-cols-2 gap-3">
                                            {AVAILABLE_SYMBOLS.map(sym => (
                                                <label key={sym} className="flex items-center gap-3 cursor-pointer p-2 rounded-lg hover:bg-zinc-800/50 transition-colors">
                                                    <input
                                                        type="checkbox"
                                                        checked={config.monitored_symbols.includes(sym)}
                                                        onChange={() => toggleSymbol(sym)}
                                                        className="w-4 h-4 rounded border-zinc-700 bg-zinc-900 text-blue-500 focus:ring-blue-500 focus:ring-offset-zinc-900"
                                                    />
                                                    <span className="text-sm font-medium text-zinc-300">{sym}</span>
                                                </label>
                                            ))}
                                        </div>
                                        <p className="text-xs text-zinc-500 mt-3 leading-relaxed">
                                            • <strong>v8 短波段 (1h / 4h)</strong>：每小時 :00, :15, :30, :45 掃描（嚴守收盤確認）。<br />
                                            • <strong>Macro Cycle (1D 大週期)</strong>：每日 00:05 UTC（08:05 UTC+8）日線收盤後掃描。
                                        </p>
                                    </div>

                                    <div className="pt-4 border-t border-zinc-800">
                                        <button
                                            onClick={handleTestNotification}
                                            disabled={isTesting}
                                            className="w-full flex items-center justify-center gap-2 px-4 py-2 rounded-lg bg-zinc-800 hover:bg-zinc-700 text-zinc-300 transition-colors text-sm font-medium disabled:opacity-50"
                                        >
                                            {isTesting ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
                                            Send Test Notification
                                        </button>
                                    </div>
                                </>
                            )}
                        </div>

                        <div className="p-4 border-t border-zinc-800 flex justify-end gap-3 rounded-b-2xl bg-zinc-950/50 shrink-0">
                            <button
                                onClick={onClose}
                                className="px-4 py-2 text-sm font-medium text-zinc-300 bg-zinc-800 hover:bg-zinc-700 rounded-lg transition-colors"
                            >
                                Cancel
                            </button>
                            <button
                                onClick={handleSave}
                                disabled={isSaving || isLoading || !config}
                                className="flex items-center gap-2 px-4 py-2 text-sm font-medium text-white bg-blue-600 hover:bg-blue-500 rounded-lg transition-colors shadow-lg shadow-blue-900/20 disabled:opacity-50"
                            >
                                {isSaving && <Loader2 className="w-4 h-4 animate-spin" />}
                                Save Settings
                            </button>
                        </div>
                    </>
                ) : (
                    <div className="p-6 space-y-4 overflow-y-auto flex-1">
                        {/* Filter Bar */}
                        <div className="flex flex-wrap items-center justify-between gap-3">
                            <div className="flex items-center gap-2 flex-wrap">
                                <div className="flex bg-zinc-950 rounded-lg p-1 border border-zinc-800">
                                    <button
                                        onClick={() => setLedgerModeFilter('all')}
                                        className={`px-3 py-1 rounded text-xs font-medium transition-colors ${
                                            ledgerModeFilter === 'all' ? 'bg-zinc-800 text-white' : 'text-zinc-400 hover:text-zinc-200'
                                        }`}
                                    >
                                        全部
                                    </button>
                                    <button
                                        onClick={() => setLedgerModeFilter('legacy_v8')}
                                        className={`px-3 py-1 rounded text-xs font-medium transition-colors ${
                                            ledgerModeFilter === 'legacy_v8' ? 'bg-purple-900/40 text-purple-300' : 'text-zinc-400 hover:text-zinc-200'
                                        }`}
                                    >
                                        ⚡ v8 短波段
                                    </button>
                                    <button
                                        onClick={() => setLedgerModeFilter('macro_cycle')}
                                        className={`px-3 py-1 rounded text-xs font-medium transition-colors ${
                                            ledgerModeFilter === 'macro_cycle' ? 'bg-sky-900/40 text-sky-300' : 'text-zinc-400 hover:text-zinc-200'
                                        }`}
                                    >
                                        🌊 大週期 1D
                                    </button>
                                </div>

                                <select
                                    value={ledgerSymbolFilter}
                                    onChange={(e) => setLedgerSymbolFilter(e.target.value)}
                                    className="bg-zinc-950 border border-zinc-800 text-xs font-medium text-zinc-200 rounded-lg px-2.5 py-1.5 outline-none focus:border-zinc-600"
                                >
                                    <option value="all">全部幣種</option>
                                    {AVAILABLE_SYMBOLS.map((s) => (
                                        <option key={s} value={s}>{s}</option>
                                    ))}
                                </select>
                            </div>

                            <button
                                onClick={fetchLedger}
                                disabled={ledgerLoading}
                                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-zinc-800 hover:bg-zinc-700 text-zinc-200 text-xs font-medium transition-colors disabled:opacity-50"
                            >
                                <RefreshCw className={`w-3.5 h-3.5 ${ledgerLoading ? 'animate-spin' : ''}`} />
                                重新整理
                            </button>
                        </div>

                        {ledgerError && (
                            <div className="p-3 rounded-lg bg-red-900/30 border border-red-900/50 text-red-400 text-sm">
                                {ledgerError}
                            </div>
                        )}

                        {/* KPI Summary Cards */}
                        {ledger && (
                            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                                <div className="p-3 rounded-xl bg-zinc-950/70 border border-zinc-800/80">
                                    <div className="text-[11px] text-zinc-500">實盤進場訊號</div>
                                    <div className="text-lg font-mono font-bold text-zinc-100 mt-1">
                                        {ledger.summary.entry_signals}
                                        <span className="text-xs font-normal text-zinc-500 ml-1.5">
                                            / {ledger.summary.total_signals} 總計
                                        </span>
                                    </div>
                                    <div className="text-[10px] text-zinc-500 mt-0.5 font-mono">
                                        出場 {ledger.summary.exit_events} · 預警 {ledger.summary.prealert_signals}
                                    </div>
                                </div>

                                <div className="p-3 rounded-xl bg-zinc-950/70 border border-zinc-800/80">
                                    <div className="text-[11px] text-zinc-500">24h 勝率 &amp; 均報酬</div>
                                    <div className="text-lg font-mono font-bold text-zinc-100 mt-1">
                                        {ledger.summary.win_rate_24h_pct !== null && ledger.summary.win_rate_24h_pct !== undefined
                                            ? `${ledger.summary.win_rate_24h_pct.toFixed(1)}%`
                                            : '—'}
                                    </div>
                                    <div className={`text-[11px] font-mono mt-0.5 ${pctToneClass(ledger.summary.avg_return_24h_pct)}`}>
                                        均 {formatSignedPct(ledger.summary.avg_return_24h_pct)} ({ledger.summary.count_24h} 筆)
                                    </div>
                                </div>

                                <div className="p-3 rounded-xl bg-zinc-950/70 border border-zinc-800/80">
                                    <div className="text-[11px] text-zinc-500">72h / 7d 均報酬</div>
                                    <div className={`text-base font-mono font-bold mt-1 ${pctToneClass(ledger.summary.avg_return_72h_pct)}`}>
                                        72h: {formatSignedPct(ledger.summary.avg_return_72h_pct)}
                                    </div>
                                    <div className={`text-[11px] font-mono mt-0.5 ${pctToneClass(ledger.summary.avg_return_7d_pct)}`}>
                                        7d: {formatSignedPct(ledger.summary.avg_return_7d_pct)} ({ledger.summary.count_7d} 筆)
                                    </div>
                                </div>

                                <div className="p-3 rounded-xl bg-zinc-950/70 border border-zinc-800/80">
                                    <div className="text-[11px] text-zinc-500">平均 MFE / MAE</div>
                                    <div className="text-base font-mono font-bold text-emerald-400 mt-1">
                                        MFE {formatSignedPct(ledger.summary.avg_mfe_pct)}
                                    </div>
                                    <div className="text-[11px] font-mono text-rose-400 mt-0.5">
                                        MAE {formatSignedPct(ledger.summary.avg_mae_pct)}
                                    </div>
                                </div>
                            </div>
                        )}

                        {/* Ledger Table */}
                        {ledgerLoading && !ledger ? (
                            <div className="flex justify-center py-12">
                                <Loader2 className="w-6 h-6 animate-spin text-purple-400" />
                            </div>
                        ) : !ledger || ledger.items.length === 0 ? (
                            <div className="text-center py-12 px-4 rounded-xl bg-zinc-950/50 border border-zinc-800/70">
                                <NotebookTabs className="w-8 h-8 text-zinc-600 mx-auto mb-2" />
                                <div className="text-sm font-medium text-zinc-300">尚無已推播的實盤訊號紀錄</div>
                                <p className="text-xs text-zinc-500 mt-1 max-w-md mx-auto">
                                    每當系統成功透過 Telegram 送出 v8 短波段或 1D 大週期訊號時，會自動寫入 PostgreSQL 帳本並追蹤 24h / 72h / 7d 前向績效與 MFE/MAE。
                                </p>
                            </div>
                        ) : (
                            <div className="overflow-x-auto rounded-xl border border-zinc-800 bg-zinc-950/60">
                                <table className="w-full text-left border-collapse text-xs">
                                    <thead>
                                        <tr className="border-b border-zinc-800 text-[11px] font-mono uppercase text-zinc-500 bg-zinc-900/60">
                                            <th className="py-2.5 px-3">時間</th>
                                            <th className="py-2.5 px-3">幣種 / 模式</th>
                                            <th className="py-2.5 px-3">方向 / 類型</th>
                                            <th className="py-2.5 px-3 text-right">觸發價 → 現價</th>
                                            <th className="py-2.5 px-3 text-right">即時浮盈</th>
                                            <th className="py-2.5 px-3 text-right">24h</th>
                                            <th className="py-2.5 px-3 text-right">72h</th>
                                            <th className="py-2.5 px-3 text-right">7d</th>
                                            <th className="py-2.5 px-3 text-right">MFE / MAE</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-zinc-800/60 font-mono">
                                        {ledger.items.map((item) => {
                                            const prec = getPricePrecision(item.entry_price, item.symbol).precision;
                                            const isBull = item.direction === 'bullish';
                                            return (
                                                <tr key={item.dedup_key} className="hover:bg-zinc-900/50 transition-colors">
                                                    <td className="py-2.5 px-3 text-zinc-400 whitespace-nowrap">
                                                        {formatLocalSignalTime(item.signal_time, item.strategy_mode === 'macro_cycle')}
                                                    </td>
                                                    <td className="py-2.5 px-3 whitespace-nowrap">
                                                        <div className="font-semibold text-zinc-200">{item.symbol}</div>
                                                        <div className="flex items-center gap-1 mt-0.5">
                                                            <span
                                                                className={`px-1.5 py-0.2 rounded text-[10px] ${
                                                                    item.strategy_mode === 'macro_cycle'
                                                                        ? 'bg-sky-950/80 text-sky-300 border border-sky-700/40'
                                                                        : 'bg-purple-950/80 text-purple-300 border border-purple-700/40'
                                                                }`}
                                                            >
                                                                {item.strategy_mode === 'macro_cycle' ? '1D 大週期' : `v8 ${item.timeframe}`}
                                                            </span>
                                                        </div>
                                                    </td>
                                                    <td className="py-2.5 px-3">
                                                        <div className="flex items-center gap-1 flex-wrap">
                                                            <span
                                                                className={`inline-flex items-center gap-0.5 font-semibold ${
                                                                    item.is_exit_event
                                                                        ? 'text-amber-300'
                                                                        : isBull
                                                                        ? 'text-emerald-400'
                                                                        : 'text-rose-400'
                                                                }`}
                                                            >
                                                                {isBull ? (
                                                                    <ArrowUpRight className="w-3.5 h-3.5" />
                                                                ) : (
                                                                    <ArrowDownRight className="w-3.5 h-3.5" />
                                                                )}
                                                                {item.signal_type}
                                                            </span>
                                                            {item.is_prealert && (
                                                                <span className="px-1.5 py-0.2 rounded text-[10px] bg-amber-950/70 border border-amber-600/40 text-amber-300">
                                                                    預警
                                                                </span>
                                                            )}
                                                            {item.is_exit_event && (
                                                                <span className="px-1.5 py-0.2 rounded text-[10px] bg-amber-950/70 border border-amber-600/40 text-amber-300">
                                                                    出場事件
                                                                </span>
                                                            )}
                                                        </div>
                                                        {item.signal_text && (
                                                            <div className="text-[10px] text-zinc-500 truncate max-w-[200px]" title={item.signal_text}>
                                                                {item.signal_text}
                                                            </div>
                                                        )}
                                                    </td>
                                                    <td className="py-2.5 px-3 text-right whitespace-nowrap text-zinc-300">
                                                        <div>{item.entry_price.toFixed(prec)}</div>
                                                        <div className="text-[10px] text-zinc-500">→ {item.current_price.toFixed(prec)}</div>
                                                    </td>
                                                    <td className="py-2.5 px-3 text-right whitespace-nowrap">
                                                        {item.is_exit_event ? (
                                                            <div>
                                                                <div className="text-zinc-300">
                                                                    現價 {formatSignedPct(item.mark_to_market_pct)}
                                                                </div>
                                                                {item.realized_pnl_pct !== null && item.realized_pnl_pct !== undefined && (
                                                                    <div className={`text-[10px] ${pctToneClass(item.realized_pnl_pct)}`}>
                                                                        已實現 {formatSignedPct(item.realized_pnl_pct)}
                                                                    </div>
                                                                )}
                                                            </div>
                                                        ) : (
                                                            <span className={`font-semibold ${pctToneClass(item.mark_to_market_pct)}`}>
                                                                {formatSignedPct(item.mark_to_market_pct)}
                                                            </span>
                                                        )}
                                                    </td>
                                                    <td className={`py-2.5 px-3 text-right whitespace-nowrap ${pctToneClass(item.pnl_24h_pct)}`}>
                                                        {formatSignedPct(item.pnl_24h_pct)}
                                                    </td>
                                                    <td className={`py-2.5 px-3 text-right whitespace-nowrap ${pctToneClass(item.pnl_72h_pct)}`}>
                                                        {formatSignedPct(item.pnl_72h_pct)}
                                                    </td>
                                                    <td className={`py-2.5 px-3 text-right whitespace-nowrap ${pctToneClass(item.pnl_7d_pct)}`}>
                                                        {formatSignedPct(item.pnl_7d_pct)}
                                                    </td>
                                                    <td className="py-2.5 px-3 text-right whitespace-nowrap">
                                                        {item.is_exit_event ? (
                                                            <span className="text-zinc-600">—</span>
                                                        ) : (
                                                            <div>
                                                                <div className="text-emerald-400">{formatSignedPct(item.mfe_pct)}</div>
                                                                <div className="text-[10px] text-rose-400">{formatSignedPct(item.mae_pct)}</div>
                                                            </div>
                                                        )}
                                                    </td>
                                                </tr>
                                            );
                                        })}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>
                )}
            </div>

            {testDialog && (
                <div
                    className="fixed inset-0 z-[60] flex items-center justify-center p-4 bg-black/65 backdrop-blur-sm animate-in fade-in duration-150"
                    onClick={() => setTestDialog(null)}
                >
                    <div
                        role="dialog"
                        aria-modal="true"
                        aria-labelledby="test-notif-dialog-title"
                        onClick={(e) => e.stopPropagation()}
                        className="bg-zinc-900 border border-zinc-700/80 rounded-2xl max-w-sm w-full shadow-2xl p-6 flex flex-col items-center text-center"
                    >
                        <div
                            className={`w-12 h-12 rounded-full flex items-center justify-center mb-4 border ${
                                testDialog.status === 'success'
                                    ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-400 shadow-[0_0_24px_rgba(16,185,129,0.2)]'
                                    : 'bg-rose-500/10 border-rose-500/30 text-rose-400 shadow-[0_0_24px_rgba(244,63,94,0.2)]'
                            }`}
                        >
                            {testDialog.status === 'success' ? (
                                <CheckCircle2 className="w-6 h-6" />
                            ) : (
                                <AlertCircle className="w-6 h-6" />
                            )}
                        </div>

                        <h3 id="test-notif-dialog-title" className="text-base font-bold text-zinc-100">
                            {testDialog.title}
                        </h3>
                        <p className="text-xs text-zinc-400 mt-2 leading-relaxed">
                            {testDialog.message}
                        </p>

                        <button
                            type="button"
                            onClick={() => setTestDialog(null)}
                            className={`mt-6 w-full py-2.5 px-4 rounded-xl text-sm font-medium text-white transition-colors shadow-lg ${
                                testDialog.status === 'success'
                                    ? 'bg-blue-600 hover:bg-blue-500 shadow-blue-900/25'
                                    : 'bg-zinc-800 hover:bg-zinc-700 border border-zinc-700'
                            }`}
                        >
                            確定
                        </button>
                    </div>
                </div>
            )}
        </div>
    );
}
