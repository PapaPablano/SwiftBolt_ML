import { useCallback, useEffect, useState } from 'react';
import { fetchDataHealth, type DataHealthItem } from '../api/edgeApi';

interface DataHealthPanelProps {
  symbol: string;
}

function statusPill(health: DataHealthItem['overallHealth']): string {
  switch (health) {
    case 'healthy':
      return 'bg-green-900/50 text-green-300 border-green-700/70';
    case 'warning':
      return 'bg-amber-900/50 text-amber-300 border-amber-700/70';
    default:
      return 'bg-red-900/50 text-red-300 border-red-700/70';
  }
}

export function DataHealthPanel({ symbol }: DataHealthPanelProps) {
  const [scopeAll, setScopeAll] = useState(false);
  const [items, setItems] = useState<DataHealthItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetchDataHealth(scopeAll ? undefined : symbol);
      setItems(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load data health');
      setItems([]);
    } finally {
      setLoading(false);
    }
  }, [symbol, scopeAll]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold text-white">
            Data Pipeline Health{' '}
            <span className="text-blue-400 font-mono">{scopeAll ? 'ALL' : symbol}</span>
          </h2>
          <p className="text-xs text-gray-400 mt-0.5">
            OHLCV freshness SLAs, ML forecast lag, options snapshots, and job status
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button
            onClick={() => setScopeAll(false)}
            className={`px-3 py-1.5 text-xs font-medium rounded border ${
              !scopeAll
                ? 'bg-blue-600 border-blue-500 text-white'
                : 'bg-gray-800 border-gray-700 text-gray-400 hover:text-white'
            }`}
          >
            {symbol} Only
          </button>
          <button
            onClick={() => setScopeAll(true)}
            className={`px-3 py-1.5 text-xs font-medium rounded border ${
              scopeAll
                ? 'bg-blue-600 border-blue-500 text-white'
                : 'bg-gray-800 border-gray-700 text-gray-400 hover:text-white'
            }`}
          >
            All Symbols
          </button>
          <button
            onClick={load}
            disabled={loading}
            className="px-3 py-1.5 text-xs font-medium rounded border bg-gray-800 border-gray-700 text-gray-300 hover:text-white disabled:opacity-50"
          >
            {loading ? 'Checking...' : 'Refresh'}
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-red-800 bg-red-950/40 p-4 text-sm text-red-300">
          {error}
        </div>
      )}

      <div className="rounded-lg border border-gray-800 bg-gray-900 overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-xs text-left">
            <thead className="bg-gray-950 text-gray-400 border-b border-gray-800">
              <tr>
                <th className="px-4 py-2.5">Symbol</th>
                <th className="px-4 py-2.5">TF</th>
                <th className="px-4 py-2.5">Health</th>
                <th className="px-4 py-2.5">Bars Age / SLA</th>
                <th className="px-4 py-2.5">Forecast Age</th>
                <th className="px-4 py-2.5">Options Age</th>
                <th className="px-4 py-2.5">Provider</th>
                <th className="px-4 py-2.5">Failed (24h)</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-800/70">
              {loading && items.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-4 py-8 text-center text-gray-400">
                    Checking data pipeline health...
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-4 py-8 text-center text-gray-400">
                    No health records found.
                  </td>
                </tr>
              ) : (
                items.map((item) => (
                  <tr
                    key={`${item.symbol}-${item.timeframe}`}
                    className="hover:bg-gray-800/40 font-mono"
                  >
                    <td className="px-4 py-2 font-bold text-white">{item.symbol}</td>
                    <td className="px-4 py-2 uppercase text-gray-300">{item.timeframe}</td>
                    <td className="px-4 py-2">
                      <span
                        className={`px-2 py-0.5 rounded border text-[10px] font-bold uppercase ${statusPill(item.overallHealth)}`}
                      >
                        {item.overallHealth}
                      </span>
                    </td>
                    <td className="px-4 py-2">
                      <span className={item.freshness.isStale ? 'text-amber-300' : 'text-green-300'}>
                        {item.freshness.ageHours !== null ? `${item.freshness.ageHours}h` : '—'}
                      </span>
                      <span className="text-gray-500"> / {item.freshness.slaHours}h</span>
                    </td>
                    <td
                      className={`px-4 py-2 ${item.forecast.isStale ? 'text-amber-300' : 'text-gray-300'}`}
                    >
                      {item.forecast.ageHours !== null ? `${item.forecast.ageHours}h` : '—'}
                    </td>
                    <td
                      className={`px-4 py-2 ${item.options.isStale ? 'text-amber-300' : 'text-gray-300'}`}
                    >
                      {item.options.ageHours !== null ? `${item.options.ageHours}h` : '—'}
                    </td>
                    <td className="px-4 py-2 text-gray-400">
                      {item.coverage.lastProvider || '—'}
                    </td>
                    <td
                      className={`px-4 py-2 ${item.jobs.failedJobsLast24h > 0 ? 'text-red-400 font-bold' : 'text-gray-400'}`}
                    >
                      {item.jobs.failedJobsLast24h}
                    </td>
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
