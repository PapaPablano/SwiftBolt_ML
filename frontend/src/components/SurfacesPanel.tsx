import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  fetchGreeksSurface,
  type GreeksSurfaceResponse,
} from '../api/edgeApi';

interface SurfacesPanelProps {
  symbol: string;
}

type GreekKey = 'delta' | 'gamma' | 'theta' | 'vega' | 'rho';

function interpolateColor(norm: number): string {
  // Clamp 0..1 -> deep indigo (#1e1b4b) -> blue (#2563eb) -> cyan (#06b6d4) -> emerald (#10b981) -> amber (#f59e0b)
  const t = Math.max(0, Math.min(1, norm));
  const r = Math.round(30 + t * 215);
  const g = Math.round(41 + Math.sin(t * Math.PI) * 160 + t * 60);
  const b = Math.round(140 + (1 - t) * 100 - t * 90);
  return `rgb(${r}, ${Math.min(255, g)}, ${Math.max(20, b)})`;
}

export function SurfacesPanel({ symbol }: SurfacesPanelProps) {
  const [underlyingPrice, setUnderlyingPrice] = useState(200);
  const [volatility, setVolatility] = useState(0.3);
  const [riskFreeRate, setRiskFreeRate] = useState(0.05);
  const [optionType, setOptionType] = useState<'call' | 'put'>('call');
  const [greek, setGreek] = useState<GreekKey>('delta');
  const [surface, setSurface] = useState<GreeksSurfaceResponse | null>(null);
  const [hovered, setHovered] = useState<{
    strike: number;
    time: number;
    value: number;
  } | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchGreeksSurface({
        symbol,
        underlyingPrice,
        volatility,
        riskFreeRate,
        optionType,
        nStrikes: 24,
        nTimes: 18,
      });
      setSurface(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to compute Greeks surface');
      setSurface(null);
    } finally {
      setLoading(false);
    }
  }, [symbol, underlyingPrice, volatility, riskFreeRate, optionType]);

  useEffect(() => {
    load();
  }, [load]);

  const matrixStats = useMemo(() => {
    const grid = surface?.[greek];
    if (!grid || grid.length === 0) return null;
    let min = Infinity;
    let max = -Infinity;
    for (const row of grid) {
      for (const val of row) {
        if (Number.isFinite(val)) {
          if (val < min) min = val;
          if (val > max) max = val;
        }
      }
    }
    if (!Number.isFinite(min) || !Number.isFinite(max)) return null;
    return { grid, min, max, span: max - min || 1 };
  }, [surface, greek]);

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold text-white">
            Greeks & Volatility Surfaces <span className="text-blue-400 font-mono">{symbol}</span>
          </h2>
          <p className="text-xs text-gray-400 mt-0.5">
            Native offline-safe heatmap matrix powered by the greeks-surface Edge Function
          </p>
        </div>

        <button
          onClick={load}
          disabled={loading}
          className="px-3 py-1.5 text-xs font-medium rounded border bg-blue-600 border-blue-500 text-white hover:bg-blue-500 disabled:opacity-50"
        >
          {loading ? 'Computing...' : 'Recompute Surface'}
        </button>
      </div>

      {/* Parameter Controls */}
      <div className="grid grid-cols-2 md:grid-cols-5 gap-3 rounded-lg border border-gray-800 bg-gray-900 p-4">
        <div>
          <label className="block text-[11px] text-gray-400 mb-1">Underlying ($)</label>
          <input
            type="number"
            step="1"
            min="1"
            value={underlyingPrice}
            onChange={(e) => setUnderlyingPrice(Math.max(1, Number(e.target.value) || 100))}
            className="w-full rounded bg-gray-950 border border-gray-700 px-2.5 py-1.5 text-xs font-mono text-white"
          />
        </div>
        <div>
          <label className="block text-[11px] text-gray-400 mb-1">Implied Vol (0.30 = 30%)</label>
          <input
            type="number"
            step="0.05"
            min="0.05"
            max="3"
            value={volatility}
            onChange={(e) => setVolatility(Math.max(0.05, Number(e.target.value) || 0.3))}
            className="w-full rounded bg-gray-950 border border-gray-700 px-2.5 py-1.5 text-xs font-mono text-white"
          />
        </div>
        <div>
          <label className="block text-[11px] text-gray-400 mb-1">Risk-Free Rate</label>
          <input
            type="number"
            step="0.01"
            min="0"
            max="0.2"
            value={riskFreeRate}
            onChange={(e) => setRiskFreeRate(Math.max(0, Number(e.target.value) || 0.05))}
            className="w-full rounded bg-gray-950 border border-gray-700 px-2.5 py-1.5 text-xs font-mono text-white"
          />
        </div>
        <div>
          <label className="block text-[11px] text-gray-400 mb-1">Option Type</label>
          <select
            value={optionType}
            onChange={(e) => setOptionType(e.target.value as 'call' | 'put')}
            className="w-full rounded bg-gray-950 border border-gray-700 px-2.5 py-1.5 text-xs text-white"
          >
            <option value="call">Call</option>
            <option value="put">Put</option>
          </select>
        </div>
        <div>
          <label className="block text-[11px] text-gray-400 mb-1">Greek Surface</label>
          <select
            value={greek}
            onChange={(e) => setGreek(e.target.value as GreekKey)}
            className="w-full rounded bg-gray-950 border border-gray-700 px-2.5 py-1.5 text-xs text-white capitalize"
          >
            <option value="delta">Delta (Δ)</option>
            <option value="gamma">Gamma (Γ)</option>
            <option value="theta">Theta (Θ)</option>
            <option value="vega">Vega (ν)</option>
            <option value="rho">Rho (ρ)</option>
          </select>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-red-800 bg-red-950/40 p-4 text-sm text-red-300">
          {error}
        </div>
      )}

      {/* Heatmap Visualization */}
      {surface && matrixStats && (
        <div className="rounded-lg border border-gray-800 bg-gray-900 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between text-xs text-gray-400">
            <span>
              <strong className="text-white uppercase">{greek}</strong> across Strike (X) vs Time to Expiry in Years (Y)
            </span>
            <span className="font-mono">
              Min: <strong className="text-blue-300">{matrixStats.min.toFixed(4)}</strong> · Max:{' '}
              <strong className="text-amber-300">{matrixStats.max.toFixed(4)}</strong>
            </span>
          </div>

          {hovered && (
            <div className="text-xs font-mono text-blue-300 bg-gray-950 border border-gray-800 rounded px-3 py-1.5 inline-block">
              Strike: ${hovered.strike.toFixed(2)} | Expiry: {(hovered.time * 365).toFixed(0)}d |{' '}
              {greek.toUpperCase()}: {hovered.value.toFixed(4)}
            </div>
          )}

          <div className="overflow-x-auto">
            <div
              className="grid gap-[1px] bg-gray-950 p-1 rounded border border-gray-800 min-w-[600px]"
              style={{
                gridTemplateColumns: `64px repeat(${surface.strikes.length}, minmax(16px, 1fr))`,
              }}
            >
              {matrixStats.grid.map((row, tIdx) => {
                const timeVal = surface.times[tIdx] ?? 0;
                return (
                  <div key={`row-${tIdx}`} className="contents">
                    <div className="text-[10px] font-mono text-gray-400 pr-2 flex items-center justify-end">
                      {(timeVal * 365).toFixed(0)}d
                    </div>
                    {row.map((val, sIdx) => {
                      const norm = (val - matrixStats.min) / matrixStats.span;
                      const strikeVal = surface.strikes[sIdx] ?? 0;
                      return (
                        <div
                          key={`${tIdx}-${sIdx}`}
                          onMouseEnter={() =>
                            setHovered({ strike: strikeVal, time: timeVal, value: val })
                          }
                          style={{ backgroundColor: interpolateColor(norm) }}
                          className="h-5 rounded-[2px] cursor-crosshair transition-transform hover:scale-110 hover:z-10"
                          title={`Strike $${strikeVal.toFixed(2)}, ${(timeVal * 365).toFixed(0)}d: ${val.toFixed(4)}`}
                        />
                      );
                    })}
                  </div>
                );
              })}

              {/* X-axis labels (sampled) */}
              <div className="text-[10px] font-mono text-gray-500 pt-1 text-right pr-2">Strike</div>
              {surface.strikes.map((s, idx) => (
                <div
                  key={`x-${idx}`}
                  className="text-[9px] font-mono text-gray-400 pt-1 text-center truncate"
                >
                  {idx % 4 === 0 ? `$${Math.round(s)}` : ''}
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
