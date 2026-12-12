
import React, { useEffect, useRef } from 'react';
import { createChart, ColorType, IChartApi, ISeriesApi, CandlestickSeries, HistogramSeries, LineSeries, Time, CrosshairMode, createSeriesMarkers, LineStyle } from 'lightweight-charts';
import { InfoTooltip } from './InfoTooltip';
import { getThresholds } from '@/lib/thresholds';
import { getPricePrecision } from '@/lib/utils';
import { MacroCycleState, MacroCycleZonePoint, StrategyMode } from '@/lib/api';

const EMPTY_GRID_LINES: number[] = [];

interface CrosshairMaps {
    priceMap: Map<number, any>;
    rsiMap: Map<number, any>;
    cvdMap: Map<number, any>;
    oiMap: Map<number, any>;
    topLsMap: Map<number, any>;
    lsurMap: Map<number, any>;
    lsurZMap: Map<number, any>;
    fundingMap: Map<number, any>;
    pulseMap: Map<number, any>;
    regimeMap: Map<number, any>;
    markersMap: Map<number, any>;
    zoneMap: Map<number, MacroCycleZonePoint>;
}

const createEmptyCrosshairMaps = (): CrosshairMaps => ({
    priceMap: new Map(),
    rsiMap: new Map(),
    cvdMap: new Map(),
    oiMap: new Map(),
    topLsMap: new Map(),
    lsurMap: new Map(),
    lsurZMap: new Map(),
    fundingMap: new Map(),
    pulseMap: new Map(),
    regimeMap: new Map(),
    markersMap: new Map(),
    zoneMap: new Map(),
});

const alignSeriesWithMap = (
    priceTimes: Time[],
    rawArray: any[] | null | undefined,
    mapFn: (item: any, i: number, arr: any[]) => any
) => {
    const map = new Map<number, any>();
    if (!Array.isArray(rawArray) || rawArray.length === 0) {
        return { series: [] as any[], map };
    }
    const rawMap = new Map<number, any>();
    for (let i = 0; i < rawArray.length; i++) {
        const mapped = mapFn(rawArray[i], i, rawArray);
        rawMap.set(mapped.time as number, mapped);
    }
    const series = new Array(priceTimes.length);
    for (let i = 0; i < priceTimes.length; i++) {
        const t = priceTimes[i];
        const pt = rawMap.get(t as number);
        if (pt !== undefined) {
            series[i] = pt;
            map.set(t as number, pt);
        } else {
            series[i] = { time: t };
        }
    }
    return { series, map };
};

interface AdvancedChartProps {
    symbol: string;
    timeframe?: string;
    strategyMode?: StrategyMode;
    data: {
        price: any[];
        funding: any[];
    } | null;
    indicators: {
        lsur_z_score: number;
        lsur_ratio?: number | null;
        lsur_history: { time: number; value: number }[] | null;
        lsur_z_history?: { time: number; value: number; signal?: string | null }[];
        top_ls_ratio?: number | null;
        top_ls_z_score?: number;
        top_ls_history?: { time: number; value: number }[];
        top_ls_z_history?: { time: number; value: number; signal?: string | null }[];
        lsur_markers?: {
            time: number;
            position: string;
            color: string;
            shape: string;
            text: string;
            size?: number;
            short_label?: string;
        }[];
        cvd_history: { time: number; value: number }[];
        open_interest: { time: number; value: number }[];
        ema_20?: { time: number; value: number }[];
        ema_fast?: { time: number; value: number }[];
        ema_slow?: { time: number; value: number }[];
        trend_state?: 'uptrend' | 'downtrend' | 'neutral';
        rsi_history?: { time: number; value: number }[];
        composite_score?: number;
        composite_score_history?: { time: number; value: number }[];
        funding_history?: { time: number; value: number }[];
        market_regime_history?: { time: number; regime: string; direction: string }[];
        donchian_channel?: { time: number; upper: number; lower: number; middle?: number }[];
        macro_cycle_zones?: MacroCycleZonePoint[];
        macro_cycle_state?: MacroCycleState | null;
    } | null;
    gridLines?: number[];
}

function AdvancedChart({ symbol, timeframe = '1h', strategyMode = 'legacy_v8', data, indicators, gridLines = EMPTY_GRID_LINES }: AdvancedChartProps) {
    const T = getThresholds(timeframe);
    const isSyncingRef = useRef(false);
    const crosshairMapsRef = useRef<CrosshairMaps>(createEmptyCrosshairMaps());
    const lastCoreDataSigRef = useRef<string>('');
    // Container Refs
    const chartContainerRef = useRef<HTMLDivElement>(null);
    const rsiContainerRef = useRef<HTMLDivElement>(null);
    const cvdContainerRef = useRef<HTMLDivElement>(null);
    const oiContainerRef = useRef<HTMLDivElement>(null);
    const fundingContainerRef = useRef<HTMLDivElement>(null);
    const pulseContainerRef = useRef<HTMLDivElement>(null);
    const regimeContainerRef = useRef<HTMLDivElement>(null);

    // Chart Instance Refs
    const chartRef = useRef<IChartApi | null>(null);
    const rsiChartRef = useRef<IChartApi | null>(null);
    const cvdChartRef = useRef<IChartApi | null>(null);
    const oiChartRef = useRef<IChartApi | null>(null);
    const fundingChartRef = useRef<IChartApi | null>(null);
    const pulseChartRef = useRef<IChartApi | null>(null);
    const regimeChartRef = useRef<IChartApi | null>(null);

    // Series Refs
    const mainSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
    const rsiSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const cvdSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const oiSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
    const fundingSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
    const pulseSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const regimeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);

    // Overlay Refs & Toggles
    const [showDonchian, setShowDonchian] = React.useState(false);
    const [showPoc, setShowPoc] = React.useState(false);
    const [showCycleZones, setShowCycleZones] = React.useState(true);
    const [showWhaleRatio, setShowWhaleRatio] = React.useState(true);
    const [showRetailRatio, setShowRetailRatio] = React.useState(true);
    const gridLinesRef = useRef<any[]>([]);
    const markersPluginRef = useRef<any>(null);
    const cycleZoneSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
    const ema20SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const emaFastSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const emaSlowSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const donchianUpperSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const donchianLowerSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const pocLineRef = useRef<any>(null);
    const topLsSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
    const lsurSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);

    // Legend State
    const [mayerLegendValue, setMayerLegendValue] = React.useState<number | null>(null);
    const [cycleZoneLegend, setCycleZoneLegend] = React.useState<string | null>(null);
    const [rsiLegendValue, setRsiLegendValue] = React.useState<number | null>(null);
    const [cvdLegendValue, setCvdLegendValue] = React.useState<number | null>(null);
    const [oiLegendValue, setOiLegendValue] = React.useState<number | null>(null);
    const [topLsLegendValue, setTopLsLegendValue] = React.useState<number | null>(null);
    const [lsurLegendValue, setLsurLegendValue] = React.useState<number | null>(null);
    const [lsurZLegendValue, setLsurZLegendValue] = React.useState<number | null>(null);
    const [fundingLegendValue, setFundingLegendValue] = React.useState<number | null>(null);
    const [pulseLegendValue, setPulseLegendValue] = React.useState<number | null>(null);
    const [regimeLegendValue, setRegimeLegendValue] = React.useState<{regime: string, direction: string} | null>(null);

    // Marker Tooltip State
    const [hoveredMarker, setHoveredMarker] = React.useState<{ x: number; y: number; text: string; color: string } | null>(null);

    // 1. INITIALIZATION
    useEffect(() => {
        if (!chartContainerRef.current || !rsiContainerRef.current || !cvdContainerRef.current || !oiContainerRef.current || !fundingContainerRef.current || !pulseContainerRef.current || !regimeContainerRef.current) return;

        // Utility: Abbreviate large numbers
        const abbreviateNumber = (value: number): string => {
            const abs = Math.abs(value);
            if (abs >= 1e9) return (value / 1e9).toFixed(2) + 'B';
            if (abs >= 1e6) return (value / 1e6).toFixed(2) + 'M';
            if (abs >= 1e3) return (value / 1e3).toFixed(1) + 'K';
            return value.toFixed(2);
        };

        const commonOptions = {
            layout: { background: { type: ColorType.Solid, color: 'transparent' }, textColor: '#d1d5db', attributionLogo: false },
            grid: { vertLines: { color: '#27272a' }, horzLines: { color: '#27272a' } },
            timeScale: { visible: false, timeVisible: true, secondsVisible: false },
            crosshair: { mode: CrosshairMode.Normal },
            rightPriceScale: { visible: true, minimumWidth: 120 },
        };

        // --- Main Price Chart ---
        const chart = createChart(chartContainerRef.current, {
            ...commonOptions,
            width: chartContainerRef.current.clientWidth,
            height: 460,
            timeScale: { visible: true, timeVisible: true, secondsVisible: false },
        });
        chartRef.current = chart;

        const priceData = data?.price || [];
        const currentPrice = priceData.length ? priceData[priceData.length - 1].close : 0;
        const { precision, minMove } = getPricePrecision(currentPrice, symbol);

        // Background Macro Cycle Left-Side Risk Zones (added before Candlesticks so bands render behind)
        cycleZoneSeriesRef.current = chart.addSeries(HistogramSeries, {
            priceScaleId: 'cycle-zones',
            priceLineVisible: false,
            lastValueVisible: false,
            base: 0,
        });
        chart.priceScale('cycle-zones').applyOptions({
            visible: false,
            scaleMargins: { top: 0, bottom: 0 },
        });
        
        mainSeriesRef.current = chart.addSeries(CandlestickSeries, {
            upColor: '#26a69a', downColor: '#ef5350', borderVisible: false, wickUpColor: '#26a69a', wickDownColor: '#ef5350',
            priceFormat: { type: 'price', precision, minMove },
        });

        // EMA Lines on Price Chart
        ema20SeriesRef.current = chart.addSeries(LineSeries, {
            color: '#22d3ee',  // Cyan for EMA20 (macro_cycle mode)
            lineWidth: 1,
            crosshairMarkerVisible: false,
            priceLineVisible: false,
            lastValueVisible: false,
        });
        emaFastSeriesRef.current = chart.addSeries(LineSeries, {
            color: '#f97316',  // Orange for EMA50
            lineWidth: 1,
            crosshairMarkerVisible: false,
            priceLineVisible: false,
            lastValueVisible: false,
        });
        emaSlowSeriesRef.current = chart.addSeries(LineSeries, {
            color: '#a855f7',  // Purple for EMA200
            lineWidth: 1,
            crosshairMarkerVisible: false,
            priceLineVisible: false,
            lastValueVisible: false,
        });

        // Donchian Bands on Price Chart
        donchianUpperSeriesRef.current = chart.addSeries(LineSeries, {
            color: '#06b6d4', // Cyan
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            crosshairMarkerVisible: false,
            priceLineVisible: false,
            lastValueVisible: false,
        });
        donchianLowerSeriesRef.current = chart.addSeries(LineSeries, {
            color: '#06b6d4', // Cyan
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            crosshairMarkerVisible: false,
            priceLineVisible: false,
            lastValueVisible: false,
        });

        // --- RSI Chart (Line, 0-100) ---
        const rsiChart = createChart(rsiContainerRef.current, {
            ...commonOptions,
            width: rsiContainerRef.current.clientWidth,
            height: 80,
            rightPriceScale: { visible: true, minimumWidth: 120, scaleMargins: { top: 0.05, bottom: 0.05 } },
        });
        rsiChartRef.current = rsiChart;
        rsiSeriesRef.current = rsiChart.addSeries(LineSeries, {
            color: '#a78bfa',  // Purple
            lineWidth: 2,
            priceFormat: { type: 'custom', formatter: (price: number) => price.toFixed(0) },
        });

        // --- CVD Chart (Line) ---
        const cvdChart = createChart(cvdContainerRef.current, {
            ...commonOptions,
            width: cvdContainerRef.current.clientWidth,
            height: 100,
            localization: {
                priceFormatter: abbreviateNumber,
            },
        });
        cvdChartRef.current = cvdChart;
        cvdSeriesRef.current = cvdChart.addSeries(LineSeries, {
            color: '#eab308', // Yellow
            lineWidth: 2,
            priceFormat: { type: 'custom', formatter: abbreviateNumber },
        });

        // --- OI Chart (Histogram) + Dual-Axis L/S Positioning Overlay ---
        const oiChart = createChart(oiContainerRef.current, {
            ...commonOptions,
            width: oiContainerRef.current.clientWidth,
            height: 120,
            // Keep leftPriceScale hidden so plot width remains 100% aligned with the other 6 charts
            leftPriceScale: {
                visible: false,
                scaleMargins: { top: 0.1, bottom: 0.15 },
            },
            rightPriceScale: {
                visible: true,
                minimumWidth: 120,
                scaleMargins: { top: 0.25, bottom: 0.02 },
            },
        });
        oiChartRef.current = oiChart;
        oiSeriesRef.current = oiChart.addSeries(HistogramSeries, {
            color: '#2962ff',
            priceFormat: { type: 'volume' },
        });
        topLsSeriesRef.current = oiChart.addSeries(LineSeries, {
            color: '#38bdf8',
            lineWidth: 2,
            priceScaleId: 'left',
            crosshairMarkerVisible: true,
            priceLineVisible: false,
            lastValueVisible: false,
        });
        topLsSeriesRef.current.createPriceLine({
            price: 1.0,
            color: 'rgba(161, 161, 170, 0.35)',
            lineWidth: 1,
            lineStyle: LineStyle.Dotted,
            axisLabelVisible: false,
        });
        lsurSeriesRef.current = oiChart.addSeries(LineSeries, {
            color: '#e879f9',
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            priceScaleId: 'left',
            crosshairMarkerVisible: true,
            priceLineVisible: false,
            lastValueVisible: false,
        });

        // --- Funding Rate Chart (Histogram) ---
        const fundingChart = createChart(fundingContainerRef.current, {
            ...commonOptions,
            width: fundingContainerRef.current.clientWidth,
            height: 100,
            timeScale: { visible: false, timeVisible: true, secondsVisible: false },
            rightPriceScale: { visible: true, minimumWidth: 120, scaleMargins: { top: 0.1, bottom: 0.1 } },
        });
        fundingChartRef.current = fundingChart;
        fundingSeriesRef.current = fundingChart.addSeries(HistogramSeries, {
            color: '#fbbf24',
            priceFormat: { type: 'custom', formatter: (price: number) => `${price.toFixed(4)}%` },
        });

        // --- Market Pulse Chart (Line) ---
        const pulseChart = createChart(pulseContainerRef.current, {
            ...commonOptions,
            width: pulseContainerRef.current.clientWidth,
            height: 100,
            timeScale: { visible: false, timeVisible: true, secondsVisible: false },
            rightPriceScale: { visible: true, minimumWidth: 120, scaleMargins: { top: 0.1, bottom: 0.1 } },
        });
        pulseChartRef.current = pulseChart;
        pulseSeriesRef.current = pulseChart.addSeries(LineSeries, {
            color: '#a8a29e', // base gray
            lineWidth: 2,
            priceFormat: { type: 'custom', formatter: (price: number) => price.toFixed(1) },
        });

        // Add 20 and 80 grid lines for Pulse
        pulseSeriesRef.current.createPriceLine({ price: 80, color: '#ef4444', lineWidth: 1, lineStyle: 2, axisLabelVisible: false });
        pulseSeriesRef.current.createPriceLine({ price: 20, color: '#10b981', lineWidth: 1, lineStyle: 2, axisLabelVisible: false });

        // --- Regime Chart (Histogram) ---
        const regimeChart = createChart(regimeContainerRef.current, {
            ...commonOptions,
            width: regimeContainerRef.current.clientWidth,
            height: 60,
            timeScale: { visible: true, timeVisible: true, secondsVisible: false }, // Bottom-most chart shows time
            rightPriceScale: { visible: true, minimumWidth: 120, scaleMargins: { top: 0.1, bottom: 0.1 } },
        });
        regimeChartRef.current = regimeChart;
        regimeSeriesRef.current = regimeChart.addSeries(HistogramSeries, {
            color: '#52525b',
            priceFormat: { type: 'custom', formatter: () => '' }, // Hide price axis numbers for this boolean chart
            priceScaleId: '', // Prevents price scale from displaying values
        });
        
        // Hide right price scale since it's just a constant height
        regimeChart.priceScale('').applyOptions({
            visible: false,
        });

        // --- Synchronization Loop ---
        const charts = [chart, rsiChart, cvdChart, oiChart, fundingChart, pulseChart, regimeChart];

        // Sync TimeScales
        charts.forEach((c1, i) => {
            const timeScale = c1.timeScale();
            timeScale.subscribeVisibleLogicalRangeChange((range) => {
                if (isSyncingRef.current || !range) return;
                isSyncingRef.current = true;
                charts.forEach((c2, j) => {
                    if (i !== j) c2.timeScale().setVisibleLogicalRange(range);
                });
                setTimeout(() => {
                    isSyncingRef.current = false;
                }, 0);
            });
        });

        // Sync Crosshair (attached once; reads live maps from crosshairMapsRef.current)
        const syncTargets = [
            { api: chart, series: mainSeriesRef.current, key: 'priceMap' as const },
            { api: rsiChart, series: rsiSeriesRef.current, key: 'rsiMap' as const },
            { api: cvdChart, series: cvdSeriesRef.current, key: 'cvdMap' as const },
            { api: oiChart, series: oiSeriesRef.current, key: 'oiMap' as const },
            { api: fundingChart, series: fundingSeriesRef.current, key: 'fundingMap' as const },
            { api: pulseChart, series: pulseSeriesRef.current, key: 'pulseMap' as const },
            { api: regimeChart, series: regimeSeriesRef.current, key: 'regimeMap' as const },
        ];

        const syncCrosshairHandler = (sourceChartApi: IChartApi, param: any) => {
            const maps = crosshairMapsRef.current;

            // Handle Marker Tooltip (show when hovering over a marker time)
            if (param.time && param.point && maps.markersMap.size > 0 && sourceChartApi === chart) {
                const marker = maps.markersMap.get(param.time as number);
                if (marker && marker.text) {
                    setHoveredMarker({
                        x: param.point.x,
                        y: param.point.y,
                        text: marker.text,
                        color: marker.color
                    });
                } else {
                    setHoveredMarker(null);
                }
            } else if (!param.time) {
                setHoveredMarker(null);
            }

            if (!param.time) {
                syncTargets.forEach(c => {
                    if (c.api !== sourceChartApi) {
                        c.api.clearCrosshairPosition();
                    }
                });
                setMayerLegendValue(null);
                setCycleZoneLegend(null);
                setRsiLegendValue(null);
                setCvdLegendValue(null);
                setOiLegendValue(null);
                setTopLsLegendValue(null);
                setLsurLegendValue(null);
                setLsurZLegendValue(null);
                setFundingLegendValue(null);
                setPulseLegendValue(null);
                setRegimeLegendValue(null);
                return;
            }

            // Update Positioning Overlay & Macro Zone Legends on hover (O(1) Map lookups)
            const tHover = param.time as number;
            const zonePt = maps.zoneMap.get(tHover);
            setMayerLegendValue(typeof zonePt?.mayer === 'number' ? zonePt.mayer : null);
            setCycleZoneLegend(zonePt?.zone && zonePt.zone !== 'neutral' ? zonePt.zone : null);
            const topLsPt = maps.topLsMap.get(tHover);
            const lsurPt = maps.lsurMap.get(tHover);
            const lsurZPt = maps.lsurZMap.get(tHover);
            setTopLsLegendValue(typeof topLsPt?.value === 'number' ? topLsPt.value : null);
            setLsurLegendValue(typeof lsurPt?.value === 'number' ? lsurPt.value : null);
            setLsurZLegendValue(typeof lsurZPt?.value === 'number' ? lsurZPt.value : null);

            syncTargets.forEach(c => {
                if (!c.series) return;
                const pointData = maps[c.key].get(tHover);

                if (c.api === rsiChart) setRsiLegendValue(typeof pointData?.value === 'number' ? pointData.value : null);
                if (c.api === cvdChart) setCvdLegendValue(typeof pointData?.value === 'number' ? pointData.value : null);
                if (c.api === oiChart) setOiLegendValue(typeof pointData?.value === 'number' ? pointData.value : null);
                if (c.api === fundingChart) setFundingLegendValue(typeof pointData?.value === 'number' ? pointData.value : null);
                if (c.api === pulseChart) setPulseLegendValue(typeof pointData?.value === 'number' ? pointData.value : null);
                if (c.api === regimeChart) setRegimeLegendValue(pointData?.regime ? { regime: pointData.regime, direction: pointData.direction } : null);

                if (c.api !== sourceChartApi && pointData) {
                    let crosshairValue = pointData.value;
                    if (crosshairValue === undefined && pointData.close !== undefined) {
                        crosshairValue = pointData.close;
                    }
                    if (crosshairValue !== undefined && !isNaN(crosshairValue)) {
                        c.api.setCrosshairPosition(crosshairValue, param.time, c.series as any);
                    }
                }
            });
        };

        const unsubscribeCrosshairHandlers: (() => void)[] = [];
        syncTargets.forEach(c => {
            const handler = (param: any) => syncCrosshairHandler(c.api, param);
            c.api.subscribeCrosshairMove(handler);
            unsubscribeCrosshairHandlers.push(() => {
                c.api.unsubscribeCrosshairMove(handler);
            });
        });


        // Resize Handler
        const handleResize = () => {
            const w = chartContainerRef.current?.clientWidth || 0;
            if (w > 0) {
                charts.forEach(c => {
                    c.applyOptions({ width: w });
                    c.timeScale().fitContent();
                });
            }
        };

        window.addEventListener('resize', handleResize);

        // Initial fit
        setTimeout(() => {
            charts.forEach(c => c.timeScale().fitContent());
        }, 100);

        return () => {
            window.removeEventListener('resize', handleResize);
            unsubscribeCrosshairHandlers.forEach(unsub => unsub());
            charts.forEach(c => c.remove());
        };
    }, []);

    useEffect(() => {
        if (!mainSeriesRef.current) return;

        const priceData = data?.price || [];
        const currentPrice = priceData.length ? priceData[priceData.length - 1].close : 0;
        const { precision, minMove } = getPricePrecision(currentPrice, symbol);

        mainSeriesRef.current.applyOptions({
            priceFormat: { type: 'price', precision, minMove },
        });
    }, [symbol, data?.price]);

    // 2. CORE DATA UPDATE (guarded by O(1) payload signature; leaves overlays & listeners untouched)
    useEffect(() => {
        if (!mainSeriesRef.current || !data) {
            lastCoreDataSigRef.current = '';
            return;
        }

        const pArr = data.price || [];
        const lastP = pArr.length ? pArr[pArr.length - 1] : null;
        const mkArr = indicators?.lsur_markers || [];
        const lastMk = mkArr.length ? mkArr[mkArr.length - 1] : null;
        const oiArr = indicators?.open_interest || [];
        const lastOi = oiArr.length ? oiArr[oiArr.length - 1] : null;
        const cvdArr = indicators?.cvd_history || [];
        const lastCvd = cvdArr.length ? cvdArr[cvdArr.length - 1] : null;
        const fundArr = data.funding || [];
        const lastFund = fundArr.length ? fundArr[fundArr.length - 1] : null;
        const pulseArr = (indicators as any)?.composite_score_history || [];
        const lastPulse = pulseArr.length ? pulseArr[pulseArr.length - 1] : null;
        const rsiArr = indicators?.rsi_history || [];
        const lastRsi = rsiArr.length ? rsiArr[rsiArr.length - 1] : null;
        const topLsArr = indicators?.top_ls_history || [];
        const lastTopLs = topLsArr.length ? topLsArr[topLsArr.length - 1] : null;
        const lsurArr = indicators?.lsur_history || [];
        const lastLsur = lsurArr.length ? lsurArr[lsurArr.length - 1] : null;
        const zoneArr = indicators?.macro_cycle_zones || [];
        const lastZone = zoneArr.length ? zoneArr[zoneArr.length - 1] : null;
        const regArr = indicators?.market_regime_history || [];
        const lastReg = regArr.length ? regArr[regArr.length - 1] : null;

        const coreSig = [
            symbol, timeframe, strategyMode,
            pArr.length, pArr[0]?.time, lastP?.time, lastP?.open, lastP?.high, lastP?.low, lastP?.close, lastP?.volume,
            mkArr.length, lastMk?.time, lastMk?.text,
            oiArr.length, lastOi?.time, lastOi?.value,
            cvdArr.length, lastCvd?.value,
            fundArr.length, lastFund?.value,
            pulseArr.length, lastPulse?.value,
            rsiArr.length, lastRsi?.value,
            topLsArr.length, lastTopLs?.time, lastTopLs?.value,
            lsurArr.length, lastLsur?.time, lastLsur?.value,
            indicators?.lsur_z_history?.length ?? 0,
            indicators?.ema_20?.length ?? 0,
            indicators?.ema_fast?.length ?? 0,
            zoneArr.length, lastZone?.zone, lastZone?.mayer,
            regArr.length, lastReg?.regime, lastReg?.direction,
        ].join('|');

        if (coreSig === lastCoreDataSigRef.current) {
            return;
        }
        lastCoreDataSigRef.current = coreSig;

        // Update Price
        mainSeriesRef.current.setData(pArr);

        // Update LSUR Z-Score / Macro Cycle Markers on Price Chart
        if (mkArr.length > 0) {
            const markers = mkArr
                .filter(m => m.time && m.position && m.color && (m.shape === 'arrowUp' || m.shape === 'arrowDown'))
                .map(m => {
                    const markerData: any = {
                        time: m.time as Time,
                        position: m.position as 'aboveBar' | 'belowBar',
                        color: m.color,
                        shape: m.shape as 'arrowDown' | 'arrowUp',
                        size: strategyMode === 'macro_cycle' ? (m.size ?? 2) : 1,
                    };
                    if (strategyMode === 'macro_cycle' && m.short_label) {
                        markerData.text = m.short_label;
                    }
                    return markerData;
                })
                .sort((a, b) => (a.time as number) - (b.time as number));

            if (markersPluginRef.current) {
                markersPluginRef.current.setMarkers(markers);
            } else {
                markersPluginRef.current = createSeriesMarkers(mainSeriesRef.current, markers);
            }
        } else if (markersPluginRef.current) {
            markersPluginRef.current.setMarkers([]);
        }

        // Update EMA Lines
        if (ema20SeriesRef.current) {
            if (strategyMode === 'macro_cycle' && indicators?.ema_20 && indicators.ema_20.length > 0) {
                ema20SeriesRef.current.setData(
                    indicators.ema_20.map(item => ({ time: item.time as Time, value: item.value }))
                );
            } else {
                ema20SeriesRef.current.setData([]);
            }
        }
        if (emaFastSeriesRef.current && indicators?.ema_fast) {
            emaFastSeriesRef.current.setData(
                indicators.ema_fast.map(item => ({ time: item.time as Time, value: item.value }))
            );
        }
        if (emaSlowSeriesRef.current && indicators?.ema_slow) {
            emaSlowSeriesRef.current.setData(
                indicators.ema_slow.map(item => ({ time: item.time as Time, value: item.value }))
            );
        }

        const priceTimes = pArr.map(p => p.time as Time);

        // Update RSI + Map in single pass
        let rsiMap = new Map<number, any>();
        if (rsiSeriesRef.current && indicators?.rsi_history) {
            const aligned = alignSeriesWithMap(priceTimes, indicators.rsi_history, item => ({
                time: item.time as Time,
                value: item.value
            }));
            rsiMap = aligned.map;
            rsiSeriesRef.current.setData(aligned.series);
        }

        // Update CVD + Map in single pass
        let cvdMap = new Map<number, any>();
        if (cvdSeriesRef.current && indicators?.cvd_history) {
            const aligned = alignSeriesWithMap(priceTimes, indicators.cvd_history, item => ({
                time: item.time as Time,
                value: item.value
            }));
            cvdMap = aligned.map;
            cvdSeriesRef.current.setData(aligned.series);
        }

        // Update OI + Map in single pass
        let oiMap = new Map<number, any>();
        if (oiSeriesRef.current && indicators?.open_interest) {
            const aligned = alignSeriesWithMap(priceTimes, indicators.open_interest, (item, index, arr) => {
                const prev = arr[index - 1]?.value || item.value;
                const color = item.value >= prev ? 'rgba(38, 166, 154, 0.6)' : 'rgba(239, 83, 80, 0.6)';
                return {
                    time: item.time as Time,
                    value: item.value,
                    color: color
                };
            });
            oiMap = aligned.map;
            oiSeriesRef.current.setData(aligned.series);
        }

        // Update Funding + Map in single pass
        let fundingMap = new Map<number, any>();
        if (fundingSeriesRef.current && data.funding) {
            const validFunding = data.funding.filter(
                (item: any) => item && item.value !== null && item.value !== undefined
            );
            const aligned = alignSeriesWithMap(priceTimes, validFunding, item => {
                const color = item.value >= 0 ? '#10b981' : '#ef4444';
                return {
                    time: item.time as Time,
                    value: item.value,
                    color: color
                };
            });
            fundingMap = aligned.map;
            fundingSeriesRef.current.setData(aligned.series);
        }

        // Update Market Pulse + Map in single pass
        let pulseMap = new Map<number, any>();
        if (pulseSeriesRef.current && (indicators as any)?.composite_score_history) {
            const aligned = alignSeriesWithMap(priceTimes, (indicators as any).composite_score_history, item => {
                let color = '#a8a29e';
                if (item.value >= 80) color = '#ef4444';
                else if (item.value <= 20) color = '#10b981';
                return {
                    time: item.time as Time,
                    value: item.value,
                    color: color
                };
            });
            pulseMap = aligned.map;
            pulseSeriesRef.current.setData(aligned.series);
        }

        // Update Regime Chart + Map in single pass
        let regimeMap = new Map<number, any>();
        if (regimeSeriesRef.current && indicators?.market_regime_history) {
            const aligned = alignSeriesWithMap(priceTimes, indicators.market_regime_history, item => {
                let color = '#f59e0b';
                if (item.regime === 'trending') {
                    if (item.direction === 'up') color = '#10b981';
                    else if (item.direction === 'down') color = '#ef4444';
                }
                return {
                    time: item.time as Time,
                    value: 1,
                    color: color,
                    regime: item.regime,
                    direction: item.direction
                };
            });
            regimeMap = aligned.map;
            regimeSeriesRef.current.setData(aligned.series);
        }

        const priceMap = new Map<number, any>();
        for (let i = 0; i < pArr.length; i++) {
            priceMap.set(pArr[i].time as number, pArr[i]);
        }

        const topLsMap = new Map<number, any>();
        for (let i = 0; i < topLsArr.length; i++) {
            topLsMap.set(topLsArr[i].time, topLsArr[i]);
        }

        const lsurMap = new Map<number, any>();
        for (let i = 0; i < lsurArr.length; i++) {
            lsurMap.set(lsurArr[i].time, lsurArr[i]);
        }

        const lsurZMap = new Map<number, any>();
        const zHistArr = indicators?.lsur_z_history || [];
        for (let i = 0; i < zHistArr.length; i++) {
            lsurZMap.set(zHistArr[i].time, zHistArr[i]);
        }

        const markersMap = new Map<number, any>();
        for (let i = 0; i < mkArr.length; i++) {
            markersMap.set(mkArr[i].time, mkArr[i]);
        }

        const zoneMap = new Map<number, MacroCycleZonePoint>();
        for (let i = 0; i < zoneArr.length; i++) {
            zoneMap.set(zoneArr[i].time, zoneArr[i]);
        }

        crosshairMapsRef.current = {
            priceMap,
            rsiMap,
            cvdMap,
            oiMap,
            topLsMap,
            lsurMap,
            lsurZMap,
            fundingMap,
            pulseMap,
            regimeMap,
            markersMap,
            zoneMap,
        };
    }, [symbol, timeframe, strategyMode, data, indicators]);

    // 2B. DECOUPLED OVERLAYS: Macro Cycle Background Risk Zones
    useEffect(() => {
        if (!cycleZoneSeriesRef.current) return;
        if (strategyMode === 'macro_cycle' && showCycleZones && indicators?.macro_cycle_zones && indicators.macro_cycle_zones.length > 0) {
            const zoneColorMap: Record<string, string> = {
                euphoria_top: 'rgba(245, 158, 11, 0.18)',
                bear_capitulation: 'rgba(168, 85, 247, 0.20)',
                bear_value: 'rgba(16, 185, 129, 0.14)',
                regional_value: 'rgba(16, 185, 129, 0.12)',
            };
            cycleZoneSeriesRef.current.setData(
                indicators.macro_cycle_zones.map(z => {
                    const col = zoneColorMap[z.zone];
                    return col
                        ? { time: z.time as Time, value: 1, color: col }
                        : { time: z.time as Time, value: 0, color: 'rgba(0, 0, 0, 0)' };
                })
            );
        } else {
            cycleZoneSeriesRef.current.setData([]);
        }
    }, [strategyMode, showCycleZones, indicators?.macro_cycle_zones]);

    // 2C. DECOUPLED OVERLAYS: Donchian Channel Bands
    useEffect(() => {
        if (!donchianUpperSeriesRef.current || !donchianLowerSeriesRef.current) return;
        if (showDonchian && data?.price && data.price.length > 0) {
            let donchianList = (indicators as any)?.donchian_channel;
            if (!donchianList || donchianList.length === 0) {
                const period = (timeframe === '15m' || timeframe === '1h') ? 48 : 20;
                donchianList = [];
                const pLen = data.price.length;
                for (let i = 0; i < pLen; i++) {
                    if (i < 1) continue;
                    const start = Math.max(0, i - period);
                    let maxH = -Infinity;
                    let minL = Infinity;
                    for (let j = start; j < i; j++) {
                        if (data.price[j].high > maxH) maxH = data.price[j].high;
                        if (data.price[j].low < minL) minL = data.price[j].low;
                    }
                    if (maxH !== -Infinity && minL !== Infinity) {
                        donchianList.push({ time: data.price[i].time, upper: maxH, lower: minL });
                    }
                }
            }
            donchianUpperSeriesRef.current.setData(
                donchianList.map((d: any) => ({ time: d.time as Time, value: d.upper }))
            );
            donchianLowerSeriesRef.current.setData(
                donchianList.map((d: any) => ({ time: d.time as Time, value: d.lower }))
            );
        } else {
            donchianUpperSeriesRef.current.setData([]);
            donchianLowerSeriesRef.current.setData([]);
        }
    }, [showDonchian, data?.price, indicators?.donchian_channel, timeframe]);

    // 2D. DECOUPLED OVERLAYS: Volume Profile POC Line
    useEffect(() => {
        const series = mainSeriesRef.current;
        if (!series) return;
        if (pocLineRef.current) {
            series.removePriceLine(pocLineRef.current);
            pocLineRef.current = null;
        }
        if (showPoc && data?.price && data.price.length > 0) {
            let minPrice = Infinity;
            let maxPrice = -Infinity;
            for (const p of data.price) {
                if (p.low < minPrice) minPrice = p.low;
                if (p.high > maxPrice) maxPrice = p.high;
            }
            if (minPrice < maxPrice) {
                const binCount = 40;
                const binSize = (maxPrice - minPrice) / binCount;
                const bins = new Float64Array(binCount);
                for (const p of data.price) {
                    const mid = (p.high + p.low) / 2;
                    const vol = p.volume || 1;
                    const binIdx = Math.min(binCount - 1, Math.max(0, Math.floor((mid - minPrice) / binSize)));
                    bins[binIdx] += vol;
                }
                let maxVol = -1;
                let pocBin = 0;
                for (let b = 0; b < binCount; b++) {
                    if (bins[b] > maxVol) {
                        maxVol = bins[b];
                        pocBin = b;
                    }
                }
                const pocPrice = minPrice + (pocBin + 0.5) * binSize;
                pocLineRef.current = series.createPriceLine({
                    price: pocPrice,
                    color: '#f59e0b',
                    lineWidth: 2,
                    lineStyle: LineStyle.Dashed,
                    axisLabelVisible: true,
                    title: 'POC 籌碼峰',
                });
            }
        }
    }, [showPoc, data?.price]);

    // 2E. DECOUPLED OVERLAYS: Whale & Retail Positioning Ratios on OI Chart
    useEffect(() => {
        const pArr = data?.price;
        if (!pArr || pArr.length === 0) {
            if (topLsSeriesRef.current) topLsSeriesRef.current.setData([]);
            if (lsurSeriesRef.current) lsurSeriesRef.current.setData([]);
            return;
        }
        const priceTimes = pArr.map(p => p.time as Time);
        if (topLsSeriesRef.current) {
            if (showWhaleRatio && indicators?.top_ls_history && indicators.top_ls_history.length > 0) {
                const aligned = alignSeriesWithMap(priceTimes, indicators.top_ls_history, item => ({
                    time: item.time as Time,
                    value: item.value
                }));
                topLsSeriesRef.current.setData(aligned.series);
            } else {
                topLsSeriesRef.current.setData([]);
            }
        }
        if (lsurSeriesRef.current) {
            if (showRetailRatio && indicators?.lsur_history && indicators.lsur_history.length > 0) {
                const aligned = alignSeriesWithMap(priceTimes, indicators.lsur_history, item => ({
                    time: item.time as Time,
                    value: item.value
                }));
                lsurSeriesRef.current.setData(aligned.series);
            } else {
                lsurSeriesRef.current.setData([]);
            }
        }
    }, [showWhaleRatio, showRetailRatio, data?.price, indicators?.top_ls_history, indicators?.lsur_history]);

    // 2F. DECOUPLED OVERLAYS: Grid Lines on Price Chart
    useEffect(() => {
        const series = mainSeriesRef.current;
        if (!series) return;
        gridLinesRef.current.forEach(l => series.removePriceLine(l));
        gridLinesRef.current = [];

        gridLines.filter(p => !isNaN(p) && p > 0).forEach((price) => {
            const line = series.createPriceLine({
                price: price,
                color: '#eab308',
                lineWidth: 1,
                lineStyle: 3,
                axisLabelVisible: false
            });
            gridLinesRef.current.push(line);
        });
    }, [gridLines]);

    return (
        <div className="w-full flex flex-col gap-1 bg-zinc-900 border border-zinc-800 rounded-xl overflow-hidden shadow-lg p-1">
            {/* 1. Main Chart */}
            <div
                className="relative w-full h-[460px]"
                onMouseLeave={() => setHoveredMarker(null)}
            >
                {/* Marker Hover Tooltip */}
                {hoveredMarker && hoveredMarker.text && (
                    <div
                        className="absolute z-50 px-2 py-1 bg-zinc-800/90 backdrop-blur-sm border border-zinc-700 rounded text-xs pointer-events-none whitespace-nowrap shadow-xl font-mono"
                        style={{
                            left: hoveredMarker.x + 10,
                            top: Math.max(10, hoveredMarker.y - 30),
                            color: hoveredMarker.color
                        }}
                    >
                        {hoveredMarker.text}
                    </div>
                )}

                <div className="absolute top-2 left-2 z-10 bg-black/50 px-2 py-1 rounded text-xs text-zinc-400 flex flex-wrap items-center gap-3">
                    <span className="flex items-center">Price<InfoTooltip text={strategyMode === 'macro_cycle' ? "1D 大週期 K 線圖：青色線 = EMA20，橙色線 = EMA50，紫色線 = EMA200。三色背景帶只標記關鍵位置（紫=低檔超跌觀察・綠=止跌築底觀察・橘=高檔大熱準備賣出；空頭下跌期維持乾淨黑底），箭頭為右側買賣點。" : "K線圖：顯示價格走勢。綠色為上漲，紅色為下跌。箭頭標記為多指標匯合信號。橙色線 = EMA50，紫色線 = EMA200"} /></span>
                    {strategyMode === 'macro_cycle' && (
                        <span className="flex items-center gap-1"><span className="w-3 h-0.5 bg-cyan-400 inline-block"></span><span className="text-[10px]">EMA20</span></span>
                    )}
                    <span className="flex items-center gap-1"><span className="w-3 h-0.5 bg-orange-500 inline-block"></span><span className="text-[10px]">EMA50</span></span>
                    <span className="flex items-center gap-1"><span className="w-3 h-0.5 bg-purple-500 inline-block"></span><span className="text-[10px]">EMA200</span></span>

                    {strategyMode === 'macro_cycle' && (
                        <button
                            type="button"
                            onClick={() => setShowCycleZones(prev => !prev)}
                            className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-medium transition-colors border ${
                                showCycleZones
                                    ? 'bg-emerald-950/80 text-emerald-300 border-emerald-500/50 shadow-sm'
                                    : 'bg-zinc-800/80 text-zinc-400 border-zinc-700 hover:text-zinc-200'
                            }`}
                            title="開關三色關鍵背景帶（紫=低檔超跌觀察・綠=止跌築底觀察・橘=高檔大熱準備賣出；平時維持乾淨黑底）"
                        >
                            {showCycleZones ? '✓ 三色週期帶' : '三色週期帶'}
                        </button>
                    )}

                    {strategyMode === 'macro_cycle' && (typeof mayerLegendValue === 'number' || typeof indicators?.macro_cycle_state?.mayer_multiple === 'number') && (() => {
                        const mVal = mayerLegendValue !== null ? mayerLegendValue : indicators?.macro_cycle_state?.mayer_multiple;
                        const zLabelMap: Record<string, string> = {
                            bear_capitulation: '🟣 低檔超跌觀察',
                            bear_value: '🟢 止跌築底觀察',
                            regional_value: '🟢 牛市回調觀察',
                            euphoria_top: '🟠 高檔大熱（準備賣出）',
                        };
                        const zClassMap: Record<string, string> = {
                            bear_capitulation: 'bg-purple-950/80 border-purple-500/50 text-purple-200',
                            bear_value: 'bg-emerald-950/80 border-emerald-500/50 text-emerald-200',
                            regional_value: 'bg-emerald-950/70 border-emerald-500/40 text-emerald-200',
                            euphoria_top: 'bg-amber-950/80 border-amber-500/50 text-amber-200',
                        };
                        return (
                            <span className="flex items-center gap-1.5 text-[10px] font-mono text-sky-300">
                                <span>Mayer {typeof mVal === 'number' ? `${mVal.toFixed(2)}x` : '—'}</span>
                                {cycleZoneLegend && zLabelMap[cycleZoneLegend] && (
                                    <span className={`px-1.5 py-0.5 rounded border ${zClassMap[cycleZoneLegend] || 'bg-zinc-900/90 border-zinc-700 text-zinc-200'}`}>
                                        {zLabelMap[cycleZoneLegend]}
                                    </span>
                                )}
                            </span>
                        );
                    })()}

                    {/* Donchian & Volume Profile POC Overlays */}
                    <button
                        type="button"
                        onClick={() => setShowDonchian(prev => !prev)}
                        className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-medium transition-colors border ${
                            showDonchian
                                ? 'bg-cyan-950/80 text-cyan-300 border-cyan-500/50 shadow-sm'
                                : 'bg-zinc-800/80 text-zinc-400 border-zinc-700 hover:text-zinc-200'
                        }`}
                        title="開關唐奇安通道上下軌 (Donchian Channels)"
                    >
                        {showDonchian ? '✓ Donchian 通道' : 'Donchian 通道'}
                    </button>
                    <button
                        type="button"
                        onClick={() => setShowPoc(prev => !prev)}
                        className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-medium transition-colors border ${
                            showPoc
                                ? 'bg-amber-950/80 text-amber-300 border-amber-500/50 shadow-sm'
                                : 'bg-zinc-800/80 text-zinc-400 border-zinc-700 hover:text-zinc-200'
                        }`}
                        title="開關最大籌碼密集峰水平線 (Volume Profile POC)"
                    >
                        {showPoc ? '✓ VP POC 籌碼峰' : 'VP POC 籌碼峰'}
                    </button>
                </div>
                <div ref={chartContainerRef} className="w-full h-full" />
                <div className="absolute top-2 right-2 z-10 flex gap-2">
                    <div className="bg-black/50 px-2 py-1 rounded text-xs text-zinc-500">
                        {symbol}
                    </div>
                </div>
            </div>

            {/* 2. Market Pulse Chart */}
            <div className="relative w-full h-[100px] border-t border-zinc-800">
                <div className="absolute top-1 left-2 z-10 bg-black/50 px-2 py-0.5 rounded text-[10px] text-zinc-400 flex gap-2">
                    <span className="font-bold text-zinc-300">Market Pulse</span><InfoTooltip text="綜合情緒指數 (0-100)：匯總所有核心指標的得分。越接近 100 代表市場越看跌（多頭擁擠／超買），越接近 0 代表市場越看漲（空頭擁擠／超賣）。" />
                    {typeof pulseLegendValue === 'number' && (
                        <span className={`font-mono font-bold ${pulseLegendValue >= 80 ? 'text-red-400' : pulseLegendValue <= 20 ? 'text-emerald-400' : 'text-zinc-400'}`}>
                            {pulseLegendValue.toFixed(1)}
                        </span>
                    )}
                </div>
                <div ref={pulseContainerRef} className="w-full h-full" />
            </div>

            {/* 3. RSI Chart */}
            <div className="relative w-full h-[80px] border-t border-zinc-800">
                <div className="absolute top-1 left-2 z-10 bg-black/50 px-2 py-0.5 rounded text-[10px] text-zinc-400 flex gap-2">
                    <span className="font-bold text-purple-400">RSI (14)</span><InfoTooltip text={`相對強弱指數：衡量價格動能的振盪指標。RSI > ${T.rsi_bear} = 超買（可能回落），RSI < ${T.rsi_bull} = 超賣（可能反彈）。門檻會隨週期動態調整`} />
                    <span className="text-zinc-600 text-[9px]">{T.rsi_bull}</span>
                    <span className="text-zinc-600 text-[9px]">{T.rsi_bear}</span>
                    {typeof rsiLegendValue === 'number' && (
                        <span className={`font-mono ${rsiLegendValue > T.rsi_bear ? 'text-red-400' : rsiLegendValue < T.rsi_bull ? 'text-emerald-400' : 'text-zinc-200'}`}>
                            {rsiLegendValue.toFixed(0)}
                        </span>
                    )}
                </div>
                <div ref={rsiContainerRef} className="w-full h-full" />
            </div>

            {/* 4. CVD Chart */}
            <div className="relative w-full h-[100px] border-t border-zinc-800">
                <div className="absolute top-1 left-2 z-10 bg-black/50 px-2 py-0.5 rounded text-[10px] text-zinc-400 flex gap-2">
                    <span className="font-bold text-yellow-500">CVD (Volume Delta)</span><InfoTooltip text="累積成交量差值：追蹤主動買入與賣出的淨差額。上升 = 買方主導，下降 = 賣方主導。反映真實資金流向" />
                    {typeof cvdLegendValue === 'number' && (
                        <span className="text-zinc-200">{cvdLegendValue.toLocaleString()}</span>
                    )}
                </div>
                <div ref={cvdContainerRef} className="w-full h-full" />
            </div>

            {/* 5. OI Chart + L/S Positioning Dual-Axis Overlay */}
            <div className="relative w-full h-[120px] border-t border-zinc-800">
                <div className="absolute top-1 left-2 z-10 bg-black/50 px-2 py-0.5 rounded text-[10px] text-zinc-400 flex flex-wrap items-center gap-2">
                    <span className="font-bold text-blue-400">Open Interest</span>
                    <InfoTooltip text="未平倉合約量與多空偏向雙軸疊加圖：下方柱體為全網合約總 OI（綠增紅減）；上方曲線可切換疊加獨立左軸的「🐋 大戶持倉多空比（實線，Binance 前 20% 倉位）」與「👥 散戶帳戶多空比（虛線，Binance+OKX）」，灰色點線為 1.0 多空均衡基準。" />
                    <button
                        type="button"
                        aria-pressed={showWhaleRatio}
                        onClick={() => setShowWhaleRatio(prev => !prev)}
                        className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-medium transition-colors border ${
                            showWhaleRatio
                                ? 'bg-sky-950/80 text-sky-300 border-sky-500/50 shadow-sm'
                                : 'bg-zinc-800/80 text-zinc-400 border-zinc-700 hover:text-zinc-200'
                        }`}
                    >
                        {showWhaleRatio ? '✓ 🐋 大戶持倉比' : '🐋 大戶持倉比'}
                    </button>
                    <button
                        type="button"
                        aria-pressed={showRetailRatio}
                        onClick={() => setShowRetailRatio(prev => !prev)}
                        className={`px-1.5 py-0.5 rounded text-[10px] font-mono font-medium transition-colors border ${
                            showRetailRatio
                                ? 'bg-fuchsia-950/80 text-fuchsia-300 border-fuchsia-500/50 shadow-sm'
                                : 'bg-zinc-800/80 text-zinc-400 border-zinc-700 hover:text-zinc-200'
                        }`}
                    >
                        {showRetailRatio ? '✓ 👥 散戶多空比' : '👥 散戶多空比'}
                    </button>
                    {typeof oiLegendValue === 'number' && (
                        <span className="font-mono text-zinc-200">{oiLegendValue.toLocaleString()}</span>
                    )}
                    {(() => {
                        const dispWhale = topLsLegendValue !== null
                            ? topLsLegendValue
                            : (typeof indicators?.top_ls_ratio === 'number' ? indicators.top_ls_ratio : null);
                        const dispRetail = lsurLegendValue !== null
                            ? lsurLegendValue
                            : (typeof indicators?.lsur_ratio === 'number' ? indicators.lsur_ratio : null);
                        const dispRetailZ = lsurZLegendValue !== null
                            ? lsurZLegendValue
                            : (typeof indicators?.lsur_z_score === 'number' ? indicators.lsur_z_score : null);
                        return (
                            <>
                                {showWhaleRatio && typeof dispWhale === 'number' && dispWhale > 0 && (
                                    <span className="font-mono text-sky-400">
                                        🐋 {dispWhale.toFixed(2)} (多{((dispWhale / (1 + dispWhale)) * 100).toFixed(1)}%)
                                    </span>
                                )}
                                {showRetailRatio && typeof dispRetail === 'number' && dispRetail > 0 && (
                                    <span className="font-mono text-fuchsia-400">
                                        👥 {dispRetail.toFixed(2)}{typeof dispRetailZ === 'number' ? ` (Z:${dispRetailZ >= 0 ? '+' : ''}${dispRetailZ.toFixed(2)})` : ''}
                                    </span>
                                )}
                            </>
                        );
                    })()}
                </div>
                <div ref={oiContainerRef} className="w-full h-full" />
            </div>

            {/* 6. Funding Chart */}
            <div className="relative w-full h-[100px] border-t border-zinc-800">
                <div className="absolute top-1 left-2 z-10 bg-black/50 px-2 py-0.5 rounded text-[10px] text-zinc-400 flex gap-2">
                    <span className="font-bold text-emerald-400">Funding Rate</span><InfoTooltip text={`資金費率：多空之間定期支付的費用。FR > ${T.fr_bear}% = 多頭過多（看跌），FR < ${T.fr_bull}% = 空頭過多（看漲）。門檻會隨週期動態調整`} />
                    {typeof fundingLegendValue === 'number' && (
                        <span className={`${fundingLegendValue >= 0 ? 'text-emerald-400' : 'text-red-400'}`}>
                            {fundingLegendValue.toFixed(4)}%
                        </span>
                    )}
                </div>
                <div ref={fundingContainerRef} className="w-full h-full" />
            </div>

            {/* 7. Regime Chart */}
            <div className="relative w-full h-[60px] border-t border-zinc-800">
                <div className="absolute top-1 left-2 z-10 bg-black/50 px-2 py-0.5 rounded text-[10px] text-zinc-400 flex gap-2">
                    <span className="font-bold text-zinc-300">Market Regime</span><InfoTooltip text="市場趨勢狀態：+1 為強勢多頭 (Uptrend)，-1 為強勢空頭 (Downtrend)，0 為盤整 (Ranging)。趨勢確認時，系統會自動放寬同方向的進場條件。" />
                    {regimeLegendValue && (
                        <span className={`font-bold ${regimeLegendValue.regime === 'trending' ? (regimeLegendValue.direction === 'up' ? 'text-emerald-400' : 'text-red-400') : 'text-zinc-400'}`}>
                            {regimeLegendValue.regime === 'trending' ? (regimeLegendValue.direction === 'up' ? 'Uptrend' : 'Downtrend') : 'Ranging'}
                        </span>
                    )}
                </div>
                <div ref={regimeContainerRef} className="w-full h-full" />
            </div>
        </div>
    );
}

export default React.memo(AdvancedChart);
