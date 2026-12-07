import { useEffect, useState } from 'react';
import {
  fetchMarketStatus,
  fetchQuotes,
  searchSymbols,
  syncWatchlist,
  type QuoteItem,
  type SymbolSearchItem,
} from '../api/edgeApi';

const WATCHLIST_STORAGE_KEY = 'swiftbolt_desktop_watchlist_v1';
const DEFAULT_WATCHLIST = ['AAPL', 'NVDA', 'TSLA', 'CRWD', 'MU', 'PLTR', 'AMD', 'GOOG'];

interface WatchlistSidebarProps {
  selectedSymbol: string;
  onSelectSymbol: (symbol: string) => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
}

export function WatchlistSidebar({
  selectedSymbol,
  onSelectSymbol,
  collapsed,
  onToggleCollapse,
}: WatchlistSidebarProps) {
  const [watchlist, setWatchlist] = useState<string[]>(() => {
    try {
      const saved = localStorage.getItem(WATCHLIST_STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        if (Array.isArray(parsed) && parsed.length > 0) return parsed;
      }
    } catch {
      // ignore storage errors
    }
    return DEFAULT_WATCHLIST;
  });

  const [quotes, setQuotes] = useState<Record<string, QuoteItem>>({});
  const [marketOpen, setMarketOpen] = useState<boolean | null>(null);
  const [query, setQuery] = useState('');
  const [searchResults, setSearchResults] = useState<SymbolSearchItem[]>([]);
  const [searching, setSearching] = useState(false);

  // Persist watchlist locally and sync to Supabase watchlist_items so scheduled
  // ML & data pipelines dynamically track added/removed symbols.
  useEffect(() => {
    try {
      localStorage.setItem(WATCHLIST_STORAGE_KEY, JSON.stringify(watchlist));
    } catch {
      // ignore storage errors
    }

    const timer = setTimeout(() => {
      syncWatchlist(watchlist).catch(() => {
        // non-fatal when offline
      });
    }, 400);

    return () => clearTimeout(timer);
  }, [watchlist]);

  // Fetch market status & quotes
  useEffect(() => {
    let active = true;

    const loadStatusAndQuotes = async () => {
      try {
        const [statusRes, quotesRes] = await Promise.allSettled([
          fetchMarketStatus(),
          fetchQuotes(watchlist),
        ]);
        if (!active) return;
        if (statusRes.status === 'fulfilled') {
          setMarketOpen(statusRes.value.market?.isOpen ?? null);
        }
        if (quotesRes.status === 'fulfilled') {
          setQuotes(quotesRes.value);
        }
      } catch {
        // non-fatal
      }
    };

    loadStatusAndQuotes();
    const timer = setInterval(loadStatusAndQuotes, 60_000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [watchlist]);

  // Debounced symbol search
  useEffect(() => {
    const trimmed = query.trim();
    if (trimmed.length < 1) {
      setSearchResults([]);
      return;
    }

    let cancelled = false;
    const handle = setTimeout(async () => {
      setSearching(true);
      try {
        const results = await searchSymbols(trimmed);
        if (!cancelled) setSearchResults(results.slice(0, 8));
      } catch {
        if (!cancelled) setSearchResults([]);
      } finally {
        if (!cancelled) setSearching(false);
      }
    }, 250);

    return () => {
      cancelled = true;
      clearTimeout(handle);
    };
  }, [query]);

  const addSymbol = (ticker: string) => {
    const clean = ticker.trim().toUpperCase().replace(/[^A-Z0-9./-]/g, '');
    if (!clean) return;
    if (!watchlist.includes(clean)) {
      setWatchlist((prev) => [clean, ...prev]);
    }
    onSelectSymbol(clean);
    setQuery('');
    setSearchResults([]);
  };

  const removeSymbol = (ticker: string) => {
    setWatchlist((prev) => prev.filter((s) => s !== ticker));
  };

  if (collapsed) {
    return (
      <aside className="w-12 shrink-0 border-r border-gray-800 bg-gray-900/80 flex flex-col items-center py-3 gap-3">
        <button
          onClick={onToggleCollapse}
          title="Expand Watchlist"
          className="w-8 h-8 rounded bg-gray-800 hover:bg-gray-700 text-gray-300 text-xs font-bold border border-gray-700"
        >
          »
        </button>
        <div
          title={marketOpen === null ? 'Market status unknown' : marketOpen ? 'Market Open' : 'Market Closed'}
          className={`w-2.5 h-2.5 rounded-full ${
            marketOpen === true ? 'bg-green-400' : marketOpen === false ? 'bg-gray-500' : 'bg-yellow-500'
          }`}
        />
        <div className="flex flex-col gap-1.5 overflow-y-auto">
          {watchlist.slice(0, 10).map((sym) => (
            <button
              key={sym}
              onClick={() => onSelectSymbol(sym)}
              className={`w-9 py-1 text-[10px] font-mono rounded border ${
                selectedSymbol === sym
                  ? 'bg-blue-600/30 border-blue-500 text-blue-300 font-bold'
                  : 'bg-gray-800/60 border-gray-800 text-gray-400 hover:text-white'
              }`}
            >
              {sym.slice(0, 4)}
            </button>
          ))}
        </div>
      </aside>
    );
  }

  return (
    <aside className="w-60 shrink-0 border-r border-gray-800 bg-gray-900/80 flex flex-col h-screen sticky top-0">
      {/* Sidebar Header */}
      <div className="px-3 py-3 border-b border-gray-800 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="text-xs font-bold uppercase tracking-wider text-gray-300">
            Watchlist
          </span>
          {marketOpen !== null && (
            <span
              className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-medium ${
                marketOpen
                  ? 'bg-green-900/50 text-green-300 border border-green-700/60'
                  : 'bg-gray-800 text-gray-400 border border-gray-700'
              }`}
            >
              <span className={`w-1.5 h-1.5 rounded-full ${marketOpen ? 'bg-green-400' : 'bg-gray-500'}`} />
              {marketOpen ? 'Open' : 'Closed'}
            </span>
          )}
        </div>
        <button
          onClick={onToggleCollapse}
          title="Collapse Watchlist"
          className="px-1.5 py-0.5 rounded bg-gray-800 hover:bg-gray-700 text-gray-400 hover:text-white text-xs border border-gray-700"
        >
          «
        </button>
      </div>

      {/* Symbol Search */}
      <div className="p-2.5 border-b border-gray-800 relative">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (query.trim()) addSymbol(query);
          }}
        >
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search or add ticker..."
            aria-label="Search symbols"
            className="w-full rounded bg-gray-950 px-2.5 py-1.5 text-xs text-white border border-gray-700 placeholder-gray-500 focus:border-blue-500 focus:outline-none"
          />
        </form>

        {(searching || searchResults.length > 0) && (
          <div className="absolute left-2.5 right-2.5 top-11 z-40 rounded border border-gray-700 bg-gray-950 shadow-xl max-h-60 overflow-y-auto">
            {searching && (
              <div className="px-2.5 py-2 text-xs text-gray-400">Searching...</div>
            )}
            {!searching &&
              searchResults.map((item) => (
                <button
                  key={`${item.id}-${item.ticker}`}
                  onClick={() => addSymbol(item.ticker)}
                  className="w-full text-left px-2.5 py-1.5 hover:bg-gray-800 flex items-center justify-between gap-2 border-b border-gray-800/60 last:border-b-0"
                >
                  <div className="min-w-0">
                    <div className="text-xs font-semibold text-white font-mono">{item.ticker}</div>
                    {item.description && (
                      <div className="text-[10px] text-gray-400 truncate">{item.description}</div>
                    )}
                  </div>
                  <span className="text-[10px] uppercase px-1.5 py-0.5 rounded bg-gray-800 text-gray-400 shrink-0">
                    {item.asset_type}
                  </span>
                </button>
              ))}
          </div>
        )}
      </div>

      {/* Watchlist Items */}
      <div className="flex-1 overflow-y-auto divide-y divide-gray-800/60">
        {watchlist.map((sym) => {
          const q = quotes[sym];
          const price = q?.last ?? q?.price ?? q?.close;
          const pct = q?.changePercent ?? q?.change_pct;
          const isSelected = selectedSymbol === sym;

          return (
            <div
              key={sym}
              onClick={() => onSelectSymbol(sym)}
              className={`group px-3 py-2.5 cursor-pointer flex items-center justify-between transition-colors ${
                isSelected
                  ? 'bg-blue-600/20 border-l-2 border-l-blue-500'
                  : 'hover:bg-gray-800/60 border-l-2 border-l-transparent'
              }`}
            >
              <div>
                <div className={`text-sm font-mono font-semibold ${isSelected ? 'text-blue-300' : 'text-white'}`}>
                  {sym}
                </div>
                {price !== undefined && (
                  <div className="text-[11px] font-mono text-gray-400">
                    ${price.toFixed(2)}
                  </div>
                )}
              </div>

              <div className="flex items-center gap-2">
                {pct !== undefined && (
                  <span
                    className={`text-xs font-mono font-medium ${
                      pct >= 0 ? 'text-green-400' : 'text-red-400'
                    }`}
                  >
                    {pct >= 0 ? '+' : ''}
                    {pct.toFixed(2)}%
                  </span>
                )}
                {watchlist.length > 1 && (
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      removeSymbol(sym);
                    }}
                    title={`Remove ${sym}`}
                    className="opacity-0 group-hover:opacity-100 text-gray-500 hover:text-red-400 text-xs px-1"
                  >
                    ×
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </aside>
  );
}
