import { useCallback, useEffect, useState } from 'react';
import {
  fetchMultiHorizonForecasts,
  type ForecastDirection,
  type HorizonMode,
  type MultiHorizonForecastResponse,
} from '../api/edgeApi';

interface MultiHorizonForecastsPanelProps {
  symbol: string;
}

function directionBadge(direction: ForecastDirection): string {
  switch (direction) {
    case 'BULLISH':
      return 'bg-green-900/50 text-green-300 border-green-700/70';
    case 'BEARISH':
      return 'bg-red-900/50 text-red-300 border-red-700/70';
    default:
      return 'bg-gray-800 text-gray-300 border-gray-700';
  }
}

function formatPrice(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `$${value.toFixed(2)}`;
}

function formatPct(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  const pct = value <= 1 ? value * 100 : value;
  return `${pct.toFixed(1)}%`;
}

export function MultiHorizonForecastsPanel({ symbol }: MultiHorizonForecastsPanelProps) {
  const [mode, setMode] = useState<HorizonMode>('consensus');
  const [data, setData] = useState<MultiHorizonForecastResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchMultiHorizonForecasts(symbol, mode);
      setData(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load forecasts');
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [symbol, mode]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <div className="space-y-6">
      {/* Header Controls */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold text-white">
            Multi-Horizon ML Forecasts <span className="text-blue-400 font-mono">{symbol}</span>
          </h2>
          <p className="text-xs text-gray-400 mt-0.5">
            Ensemble forecasts across intraday and daily horizons
            {data?.asOf ? ` · As of ${new Date(data.asOf).toLocaleString()}` : ''}
          </p>
        </div>

        <div className="flex items-center gap-2">
          {(['consensus', 'timeframe', 'horizon'] as HorizonMode[]).map((m) => (
            <button
              key={m}
              onClick={() => setMode(m)}
              className={`px-3 py-1.5 text-xs font-medium rounded border capitalize transition-colors ${
                mode === m
                  ? 'bg-blue-600 border-blue-500 text-white'
                  : 'bg-gray-800 border-gray-700 text-gray-400 hover:text-white'
              }`}
            >
              {m === 'consensus' ? 'Consensus' : m === 'timeframe' ? 'By Timeframe' : 'By Horizon'}
            </button>
          ))}
          <button
            onClick={load}
            disabled={loading}
            className="px-3 py-1.5 text-xs font-medium rounded border bg-gray-800 border-gray-700 text-gray-300 hover:text-white disabled:opacity-50"
          >
            {loading ? 'Loading...' : 'Refresh'}
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-red-800 bg-red-950/40 p-4 text-sm text-red-300">
          {error}
        </div>
      )}

      {loading && !data && (
        <div className="rounded-lg border border-gray-800 bg-gray-900 p-8 text-center text-sm text-gray-400">
          Loading ML forecasts for {symbol}...
        </div>
      )}

      {/* Consensus View */}
      {!loading && mode === 'consensus' && data?.consensus && (
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
          {data.consensus.length === 0 ? (
            <div className="col-span-full rounded-lg border border-gray-800 bg-gray-900 p-6 text-sm text-gray-400">
              No consensus forecasts available for {symbol}.
            </div>
          ) : (
            data.consensus.map((item) => {
              const confPct = item.confidence <= 1 ? item.confidence * 100 : item.confidence;
              return (
                <div
                  key={item.horizon}
                  className="rounded-lg border border-gray-800 bg-gray-900 p-4 flex flex-col gap-3"
                >
                  <div className="flex items-center justify-between">
                    <span className="text-base font-bold font-mono text-white uppercase">
                      {item.horizon}
                    </span>
                    <span
                      className={`px-2 py-0.5 text-xs font-semibold rounded border ${directionBadge(item.direction)}`}
                    >
                      {item.direction}
                    </span>
                  </div>

                  {/* Confidence Bar */}
                  <div>
                    <div className="flex justify-between text-xs text-gray-400 mb-1">
                      <span>Confidence</span>
                      <span className="font-mono text-white">{confPct.toFixed(1)}%</span>
                    </div>
                    <div className="h-2 rounded-full bg-gray-800 overflow-hidden">
                      <div
                        className={`h-full rounded-full ${
                          item.direction === 'BULLISH'
                            ? 'bg-green-500'
                            : item.direction === 'BEARISH'
                              ? 'bg-red-500'
                              : 'bg-blue-500'
                        }`}
                        style={{ width: `${Math.min(100, Math.max(0, confPct))}%` }}
                      />
                    </div>
                  </div>

                  {/* Target & Bands */}
                  <div className="grid grid-cols-3 gap-2 text-center bg-gray-950/70 rounded p-2 border border-gray-800/80">
                    <div>
                      <div className="text-[10px] text-gray-500 uppercase">Lower</div>
                      <div className="text-xs font-mono text-red-300">{formatPrice(item.lower)}</div>
                    </div>
                    <div>
                      <div className="text-[10px] text-gray-500 uppercase">Target</div>
                      <div className="text-xs font-mono font-bold text-white">
                        {formatPrice(item.target)}
                      </div>
                    </div>
                    <div>
                      <div className="text-[10px] text-gray-500 uppercase">Upper</div>
                      <div className="text-xs font-mono text-green-300">{formatPrice(item.upper)}</div>
                    </div>
                  </div>

                  <div className="flex items-center justify-between text-xs text-gray-400">
                    <span>Agreement: {formatPct(item.agreementScore)}</span>
                    <span className="font-mono">
                      {item.contributingTimeframes?.join(', ') || '—'}
                    </span>
                  </div>
                </div>
              );
            })
          )}
        </div>
      )}

      {/* Timeframe View */}
      {!loading && mode === 'timeframe' && data?.timeframeGroups && (
        <div className="space-y-4">
          {data.timeframeGroups.length === 0 ? (
            <div className="rounded-lg border border-gray-800 bg-gray-900 p-6 text-sm text-gray-400">
              No timeframe forecasts available for {symbol}.
            </div>
          ) : (
            data.timeframeGroups.map((group) => (
              <div
                key={group.timeframe}
                className="rounded-lg border border-gray-800 bg-gray-900 overflow-hidden"
              >
                <div className="px-4 py-2.5 bg-gray-950/70 border-b border-gray-800 flex items-center justify-between">
                  <span className="text-sm font-bold font-mono text-blue-400 uppercase">
                    Timeframe: {group.timeframe}
                  </span>
                  {group.baseHorizon && (
                    <span className="text-xs text-gray-400">
                      Base horizon: <span className="font-mono text-white">{group.baseHorizon}</span>
                    </span>
                  )}
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-xs text-left">
                    <thead className="text-gray-400 border-b border-gray-800 bg-gray-900/50">
                      <tr>
                        <th className="px-4 py-2">Horizon</th>
                        <th className="px-4 py-2">Direction</th>
                        <th className="px-4 py-2">Confidence</th>
                        <th className="px-4 py-2">Target</th>
                        <th className="px-4 py-2">Range (Lower – Upper)</th>
                        <th className="px-4 py-2">Updated</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-800/70">
                      {group.forecasts.map((f) => (
                        <tr key={`${group.timeframe}-${f.horizon}`} className="hover:bg-gray-800/40">
                          <td className="px-4 py-2 font-mono font-semibold text-white">
                            {f.horizon}
                            {f.isBase && (
                              <span className="ml-1.5 px-1 py-0.5 text-[10px] rounded bg-blue-900/50 text-blue-300">
                                base
                              </span>
                            )}
                          </td>
                          <td className="px-4 py-2">
                            <span
                              className={`px-2 py-0.5 rounded border text-[11px] font-medium ${directionBadge(f.direction)}`}
                            >
                              {f.direction}
                            </span>
                          </td>
                          <td className="px-4 py-2 font-mono text-white">
                            {formatPct(f.confidence)}
                          </td>
                          <td className="px-4 py-2 font-mono font-semibold text-white">
                            {formatPrice(f.target)}
                          </td>
                          <td className="px-4 py-2 font-mono text-gray-300">
                            {formatPrice(f.lower)} – {formatPrice(f.upper)}
                          </td>
                          <td className="px-4 py-2 text-gray-400">
                            {f.createdAt ? new Date(f.createdAt).toLocaleString() : '—'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ))
          )}
        </div>
      )}

      {/* Horizon View */}
      {!loading && mode === 'horizon' && data?.horizonGroups && (
        <div className="space-y-4">
          {data.horizonGroups.length === 0 ? (
            <div className="rounded-lg border border-gray-800 bg-gray-900 p-6 text-sm text-gray-400">
              No horizon forecasts available for {symbol}.
            </div>
          ) : (
            data.horizonGroups.map((group) => (
              <div
                key={group.horizon}
                className="rounded-lg border border-gray-800 bg-gray-900 overflow-hidden"
              >
                <div className="px-4 py-2.5 bg-gray-950/70 border-b border-gray-800">
                  <span className="text-sm font-bold font-mono text-blue-400 uppercase">
                    Horizon: {group.horizon}
                  </span>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-xs text-left">
                    <thead className="text-gray-400 border-b border-gray-800">
                      <tr>
                        <th className="px-4 py-2">Timeframe</th>
                        <th className="px-4 py-2">Direction</th>
                        <th className="px-4 py-2">Confidence</th>
                        <th className="px-4 py-2">Target</th>
                        <th className="px-4 py-2">Range</th>
                        <th className="px-4 py-2">Weight</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-800/70">
                      {group.forecasts.map((f) => (
                        <tr key={`${group.horizon}-${f.timeframe}`} className="hover:bg-gray-800/40">
                          <td className="px-4 py-2 font-mono font-semibold text-white uppercase">
                            {f.timeframe}
                          </td>
                          <td className="px-4 py-2">
                            <span
                              className={`px-2 py-0.5 rounded border text-[11px] font-medium ${directionBadge(f.direction)}`}
                            >
                              {f.direction}
                            </span>
                          </td>
                          <td className="px-4 py-2 font-mono text-white">
                            {formatPct(f.confidence)}
                          </td>
                          <td className="px-4 py-2 font-mono font-semibold text-white">
                            {formatPrice(f.target)}
                          </td>
                          <td className="px-4 py-2 font-mono text-gray-300">
                            {formatPrice(f.lower)} – {formatPrice(f.upper)}
                          </td>
                          <td className="px-4 py-2 font-mono text-gray-400">
                            {formatPct(f.consensusWeight)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
}
