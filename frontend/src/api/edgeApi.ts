/**
 * Unified Supabase Edge Functions API client for the SwiftBolt ML Desktop App.
 *
 * All market data, ML forecasts, options chains, surfaces, and health checks
 * route exclusively through Supabase Edge Functions (never direct vendor APIs).
 */

const SUPABASE_URL = import.meta.env.VITE_SUPABASE_URL || '';
const SUPABASE_ANON_KEY = import.meta.env.VITE_SUPABASE_ANON_KEY || '';

function getFunctionsBaseUrl(): string {
  if (!SUPABASE_URL) {
    throw new Error(
      'VITE_SUPABASE_URL is not configured. Copy frontend/.env.example to frontend/.env and set your Supabase URL.',
    );
  }
  return `${SUPABASE_URL.replace(/\/$/, '')}/functions/v1`;
}

function getHeaders(): Record<string, string> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
  };
  if (SUPABASE_ANON_KEY) {
    headers['apikey'] = SUPABASE_ANON_KEY;
    headers['Authorization'] = `Bearer ${SUPABASE_ANON_KEY}`;
  }
  return headers;
}

async function edgeFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const url = `${getFunctionsBaseUrl()}${path}`;
  const res = await fetch(url, {
    ...init,
    headers: {
      ...getHeaders(),
      ...(init?.headers ?? {}),
    },
  });

  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    try {
      const errBody = await res.json();
      message = errBody.error || errBody.message || message;
    } catch {
      // ignore JSON parse errors
    }
    throw new Error(message);
  }

  return res.json() as Promise<T>;
}

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface SymbolSearchItem {
  id: string;
  ticker: string;
  asset_type: string;
  description: string | null;
  requires_expiry_picker?: boolean;
  root_symbol?: string;
  is_continuous?: boolean;
}

export interface QuoteItem {
  symbol: string;
  last?: number;
  price?: number;
  close?: number;
  change?: number;
  changePercent?: number;
  change_pct?: number;
  volume?: number;
  timestamp?: string;
}

export interface MarketStatusResponse {
  market: {
    isOpen: boolean;
    nextOpen: string | null;
    nextClose: string | null;
    timestamp: string;
  };
  pendingActions?: Array<{
    symbol: string;
    type: string;
    exDate: string;
    ratio?: number;
    cashAmount?: number;
  }>;
}

export type ForecastDirection = 'BULLISH' | 'BEARISH' | 'NEUTRAL';
export type HorizonMode = 'consensus' | 'timeframe' | 'horizon';

export interface MultiHorizonForecastResponse {
  symbol: string;
  asOf: string;
  mode: HorizonMode;
  timeframeGroups?: Array<{
    timeframe: string;
    baseHorizon: string | null;
    forecasts: Array<{
      horizon: string;
      direction: ForecastDirection;
      confidence: number;
      target: number | null;
      upper: number | null;
      lower: number | null;
      isBase: boolean;
      handoffConfidence: number | null;
      consensusWeight: number | null;
      createdAt: string;
    }>;
  }>;
  horizonGroups?: Array<{
    horizon: string;
    forecasts: Array<{
      timeframe: string;
      direction: ForecastDirection;
      confidence: number;
      target: number | null;
      upper: number | null;
      lower: number | null;
      handoffConfidence: number | null;
      consensusWeight: number | null;
      createdAt: string;
    }>;
  }>;
  consensus?: Array<{
    horizon: string;
    direction: ForecastDirection;
    confidence: number;
    target: number | null;
    upper: number | null;
    lower: number | null;
    agreementScore: number | null;
    handoffQuality: number | null;
    contributingTimeframes: string[];
    createdAt: string;
    cascade: Array<{
      source: string;
      direction: ForecastDirection;
      confidence: number;
      target: number | null;
      upper: number | null;
      lower: number | null;
      isConsensus: boolean;
    }>;
  }>;
}

export interface OptionContract {
  symbol: string;
  underlying: string;
  strike: number;
  expiration: number;
  type: 'call' | 'put';
  bid: number;
  ask: number;
  last: number;
  mark: number;
  volume: number;
  openInterest: number;
  delta?: number;
  gamma?: number;
  theta?: number;
  vega?: number;
  rho?: number;
  impliedVolatility?: number;
  changePercent?: number;
}

export interface OptionsChainResponse {
  underlying: string;
  timestamp: number;
  expirations: number[];
  calls: OptionContract[];
  puts: OptionContract[];
}

export interface GreeksSurfaceRequest {
  symbol: string;
  underlyingPrice: number;
  riskFreeRate?: number;
  volatility: number;
  optionType?: 'call' | 'put';
  nStrikes?: number;
  nTimes?: number;
}

export interface GreeksSurfaceResponse {
  symbol: string;
  underlyingPrice: number;
  riskFreeRate: number;
  volatility: number;
  optionType: string;
  strikes: number[];
  times: number[];
  delta: number[][];
  gamma: number[][];
  theta: number[][];
  vega: number[][];
  rho: number[][];
}

export interface DataHealthItem {
  symbol: string;
  timeframe: string;
  coverage: {
    hasCoverage: boolean;
    fromTs: string | null;
    toTs: string | null;
    lastSuccessAt: string | null;
    lastRowsWritten: number | null;
    lastProvider: string | null;
  };
  freshness: {
    isStale: boolean;
    ageHours: number | null;
    slaHours: number;
    lastBarTs: string | null;
  };
  jobs: {
    latestStatus: string | null;
    latestRunAt: string | null;
    pendingJobs: number;
    failedJobsLast24h: number;
  };
  forecast: {
    latestRunAt: string | null;
    isStale: boolean;
    ageHours: number | null;
  };
  options: {
    latestSnapshotAt: string | null;
    isStale: boolean;
    ageHours: number | null;
  };
  market: {
    isOpen: boolean;
    hasPendingSplits: boolean;
    pendingSplitCount: number;
  };
  overallHealth: 'healthy' | 'warning' | 'critical';
  checkedAt: string;
}

// ---------------------------------------------------------------------------
// API Methods
// ---------------------------------------------------------------------------

export async function searchSymbols(query: string): Promise<SymbolSearchItem[]> {
  const q = query.trim();
  if (!q) return [];
  const data = await edgeFetch<{ results?: SymbolSearchItem[] } | SymbolSearchItem[]>(
    `/symbols-search?q=${encodeURIComponent(q)}`,
  );
  if (Array.isArray(data)) return data;
  return data.results ?? [];
}

export async function fetchQuotes(symbols: string[]): Promise<Record<string, QuoteItem>> {
  if (symbols.length === 0) return {};
  const list = symbols.map((s) => s.toUpperCase()).join(',');
  const data = await edgeFetch<
    { quotes?: QuoteItem[] | Record<string, QuoteItem> } | QuoteItem[]
  >(`/quotes?symbols=${encodeURIComponent(list)}`);

  const map: Record<string, QuoteItem> = {};
  const raw = Array.isArray(data) ? data : data.quotes;
  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (item.symbol) map[item.symbol.toUpperCase()] = item;
    }
  } else if (raw && typeof raw === 'object') {
    for (const [key, val] of Object.entries(raw)) {
      map[key.toUpperCase()] = { ...val, symbol: val.symbol || key.toUpperCase() };
    }
  }
  return map;
}

export async function fetchMarketStatus(symbol?: string): Promise<MarketStatusResponse> {
  const qs = symbol ? `?symbol=${encodeURIComponent(symbol.toUpperCase())}` : '';
  return edgeFetch<MarketStatusResponse>(`/market-status${qs}`);
}

export async function fetchMultiHorizonForecasts(
  symbol: string,
  mode: HorizonMode = 'consensus',
): Promise<MultiHorizonForecastResponse> {
  return edgeFetch<MultiHorizonForecastResponse>(
    `/get-multi-horizon-forecasts?symbol=${encodeURIComponent(symbol.toUpperCase())}&mode=${mode}`,
  );
}

export async function fetchOptionsChain(
  underlying: string,
  expiration?: number,
): Promise<OptionsChainResponse> {
  const params = new URLSearchParams({ underlying: underlying.toUpperCase() });
  if (expiration !== undefined) params.set('expiration', String(expiration));
  return edgeFetch<OptionsChainResponse>(`/options-chain?${params.toString()}`);
}

export async function fetchGreeksSurface(
  request: GreeksSurfaceRequest,
): Promise<GreeksSurfaceResponse> {
  return edgeFetch<GreeksSurfaceResponse>('/greeks-surface', {
    method: 'POST',
    body: JSON.stringify(request),
  });
}

export async function fetchDataHealth(
  symbol?: string,
  timeframe?: string,
): Promise<DataHealthItem[]> {
  const params = new URLSearchParams();
  if (symbol) params.set('symbol', symbol.toUpperCase());
  if (timeframe) params.set('timeframe', timeframe);
  const qs = params.toString() ? `?${params.toString()}` : '';
  const data = await edgeFetch<{ results?: DataHealthItem[]; health?: DataHealthItem[] } | DataHealthItem[]>(
    `/data-health${qs}`,
  );
  if (Array.isArray(data)) return data;
  return data.results ?? data.health ?? [];
}

export interface WatchlistSyncResponse {
  watchlist_id: string;
  symbols: string[];
  added?: string[];
  removed?: string[];
}

export async function fetchSyncedWatchlist(): Promise<string[]> {
  const data = await edgeFetch<WatchlistSyncResponse>('/watchlist-sync');
  return Array.isArray(data.symbols) ? data.symbols : [];
}

export async function syncWatchlist(symbols: string[]): Promise<WatchlistSyncResponse> {
  return edgeFetch<WatchlistSyncResponse>('/watchlist-sync', {
    method: 'PUT',
    body: JSON.stringify({ symbols }),
  });
}
