import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  fetchOptionsChain,
  type OptionContract,
  type OptionsChainResponse,
} from '../api/edgeApi';

interface OptionsChainPanelProps {
  symbol: string;
}

type OptionSideFilter = 'all' | 'call' | 'put';
type SortMetric = 'strike' | 'volume' | 'openInterest' | 'impliedVolatility' | 'delta';

function formatExpDate(ts: number): string {
  const ms = ts < 1e12 ? ts * 1000 : ts;
  return new Date(ms).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: '2-digit',
    timeZone: 'UTC',
  });
}

function fmtNum(v: number | undefined, digits = 2): string {
  if (v === undefined || v === null || !Number.isFinite(v)) return '—';
  return v.toFixed(digits);
}

export function OptionsChainPanel({ symbol }: OptionsChainPanelProps) {
  const [chain, setChain] = useState<OptionsChainResponse | null>(null);
  const [selectedExp, setSelectedExp] = useState<number | undefined>(undefined);
  const [side, setSide] = useState<OptionSideFilter>('all');
  const [sortBy, setSortBy] = useState<SortMetric>('strike');
  const [sortAsc, setSortAsc] = useState(true);
  const [minVolume, setMinVolume] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (exp?: number) => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchOptionsChain(symbol, exp);
      setChain(res);
      if (exp === undefined && res.expirations?.length > 0) {
        setSelectedExp(res.expirations[0]);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load options chain');
      setChain(null);
    } finally {
      setLoading(false);
    }
  }, [symbol]);

  useEffect(() => {
    setSelectedExp(undefined);
    load(undefined);
  }, [symbol, load]);

  const contracts = useMemo(() => {
    if (!chain) return [];
    let list: OptionContract[] = [];
    if (side === 'all' || side === 'call') list = list.concat(chain.calls ?? []);
    if (side === 'all' || side === 'put') list = list.concat(chain.puts ?? []);

    if (selectedExp !== undefined) {
      const filteredByExp = list.filter((c) => c.expiration === selectedExp);
      if (filteredByExp.length > 0) list = filteredByExp;
    }

    if (minVolume > 0) {
      list = list.filter((c) => (c.volume ?? 0) >= minVolume);
    }

    return [...list].sort((a, b) => {
      const av = (a[sortBy] ?? 0) as number;
      const bv = (b[sortBy] ?? 0) as number;
      return sortAsc ? av - bv : bv - av;
    });
  }, [chain, side, selectedExp, minVolume, sortBy, sortAsc]);

  const handleSort = (metric: SortMetric) => {
    if (sortBy === metric) {
      setSortAsc((prev) => !prev);
    } else {
      setSortBy(metric);
      setSortAsc(metric === 'strike');
    }
  };

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold text-white">
            Options Chain & Ranker <span className="text-blue-400 font-mono">{symbol}</span>
          </h2>
          <p className="text-xs text-gray-400 mt-0.5">
            Live contracts, Greeks, IV, and liquidity ranking via Supabase Edge Functions
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {(['all', 'call', 'put'] as OptionSideFilter[]).map((s) => (
            <button
              key={s}
              onClick={() => setSide(s)}
              className={`px-3 py-1.5 text-xs font-medium rounded border uppercase ${
                side === s
                  ? s === 'call'
                    ? 'bg-green-700 border-green-500 text-white'
                    : s === 'put'
                      ? 'bg-red-700 border-red-500 text-white'
                      : 'bg-blue-600 border-blue-500 text-white'
                  : 'bg-gray-800 border-gray-700 text-gray-400 hover:text-white'
              }`}
            >
              {s === 'all' ? 'All' : s === 'call' ? 'Calls' : 'Puts'}
            </button>
          ))}

          <label className="flex items-center gap-1.5 text-xs text-gray-400 ml-2">
            Min Vol
            <input
              type="number"
              min={0}
              value={minVolume}
              onChange={(e) => setMinVolume(Math.max(0, Number(e.target.value) || 0))}
              className="w-20 rounded bg-gray-800 border border-gray-700 px-2 py-1 text-white font-mono text-xs"
            />
          </label>

          <button
            onClick={() => load(selectedExp)}
            disabled={loading}
            className="px-3 py-1.5 text-xs font-medium rounded border bg-gray-800 border-gray-700 text-gray-300 hover:text-white disabled:opacity-50"
          >
            {loading ? 'Loading...' : 'Refresh'}
          </button>
        </div>
      </div>

      {/* Expirations Bar */}
      {chain?.expirations && chain.expirations.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {chain.expirations.slice(0, 14).map((exp) => (
            <button
              key={exp}
              onClick={() => {
                setSelectedExp(exp);
                load(exp);
              }}
              className={`px-2.5 py-1 text-xs font-mono rounded border transition-colors ${
                selectedExp === exp
                  ? 'bg-blue-600/30 border-blue-500 text-blue-200 font-semibold'
                  : 'bg-gray-900 border-gray-800 text-gray-400 hover:text-white'
              }`}
            >
              {formatExpDate(exp)}
            </button>
          ))}
        </div>
      )}

      {error && (
        <div className="rounded-lg border border-red-800 bg-red-950/40 p-4 text-sm text-red-300">
          {error}
        </div>
      )}

      {/* Contracts Table */}
      <div className="rounded-lg border border-gray-800 bg-gray-900 overflow-hidden">
        <div className="overflow-x-auto max-h-[65vh]">
          <table className="w-full text-xs text-right font-mono">
            <thead className="sticky top-0 bg-gray-950 text-gray-400 border-b border-gray-800">
              <tr>
                <th className="px-3 py-2.5 text-left">Type</th>
                <th
                  className="px-3 py-2.5 cursor-pointer hover:text-white"
                  onClick={() => handleSort('strike')}
                >
                  Strike {sortBy === 'strike' ? (sortAsc ? '↑' : '↓') : ''}
                </th>
                <th className="px-3 py-2.5">Bid</th>
                <th className="px-3 py-2.5">Ask</th>
                <th className="px-3 py-2.5">Mark</th>
                <th
                  className="px-3 py-2.5 cursor-pointer hover:text-white"
                  onClick={() => handleSort('volume')}
                >
                  Vol {sortBy === 'volume' ? (sortAsc ? '↑' : '↓') : ''}
                </th>
                <th
                  className="px-3 py-2.5 cursor-pointer hover:text-white"
                  onClick={() => handleSort('openInterest')}
                >
                  OI {sortBy === 'openInterest' ? (sortAsc ? '↑' : '↓') : ''}
                </th>
                <th
                  className="px-3 py-2.5 cursor-pointer hover:text-white"
                  onClick={() => handleSort('impliedVolatility')}
                >
                  IV {sortBy === 'impliedVolatility' ? (sortAsc ? '↑' : '↓') : ''}
                </th>
                <th
                  className="px-3 py-2.5 cursor-pointer hover:text-white"
                  onClick={() => handleSort('delta')}
                >
                  Delta {sortBy === 'delta' ? (sortAsc ? '↑' : '↓') : ''}
                </th>
                <th className="px-3 py-2.5">Gamma</th>
                <th className="px-3 py-2.5">Theta</th>
                <th className="px-3 py-2.5">Vega</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-800/60">
              {loading && contracts.length === 0 ? (
                <tr>
                  <td colSpan={12} className="px-4 py-8 text-center text-gray-400 font-sans">
                    Loading options chain for {symbol}...
                  </td>
                </tr>
              ) : contracts.length === 0 ? (
                <tr>
                  <td colSpan={12} className="px-4 py-8 text-center text-gray-400 font-sans">
                    No option contracts match the current filters.
                  </td>
                </tr>
              ) : (
                contracts.map((c) => (
                  <tr key={c.symbol} className="hover:bg-gray-800/40">
                    <td className="px-3 py-2 text-left">
                      <span
                        className={`px-1.5 py-0.5 rounded text-[10px] font-bold uppercase ${
                          c.type === 'call'
                            ? 'bg-green-900/50 text-green-300'
                            : 'bg-red-900/50 text-red-300'
                        }`}
                      >
                        {c.type}
                      </span>
                    </td>
                    <td className="px-3 py-2 font-bold text-white">${c.strike.toFixed(2)}</td>
                    <td className="px-3 py-2 text-gray-300">{fmtNum(c.bid)}</td>
                    <td className="px-3 py-2 text-gray-300">{fmtNum(c.ask)}</td>
                    <td className="px-3 py-2 text-white font-semibold">{fmtNum(c.mark)}</td>
                    <td className="px-3 py-2 text-blue-300">{c.volume?.toLocaleString() ?? 0}</td>
                    <td className="px-3 py-2 text-gray-300">
                      {c.openInterest?.toLocaleString() ?? 0}
                    </td>
                    <td className="px-3 py-2 text-amber-300">
                      {c.impliedVolatility !== undefined
                        ? `${(c.impliedVolatility * 100).toFixed(1)}%`
                        : '—'}
                    </td>
                    <td className="px-3 py-2 text-gray-200">{fmtNum(c.delta, 3)}</td>
                    <td className="px-3 py-2 text-gray-400">{fmtNum(c.gamma, 4)}</td>
                    <td className="px-3 py-2 text-gray-400">{fmtNum(c.theta, 3)}</td>
                    <td className="px-3 py-2 text-gray-400">{fmtNum(c.vega, 3)}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
