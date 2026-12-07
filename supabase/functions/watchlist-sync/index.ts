// Watchlist Sync API: keeps the user's desktop/web watchlist synced to
// public.watchlists + public.watchlist_items so all scheduled ML and data
// pipelines (Daily Data Refresh, Intraday Ingestion, ML Orchestration)
// dynamically track added and removed symbols.
//
// GET /watchlist-sync          -> { symbols: string[] }
// PUT /watchlist-sync          -> { symbols: string[], added: string[], removed: string[] }

import { serve } from "https://deno.land/std@0.208.0/http/server.ts";
import { getCorsHeaders, handlePreflight } from "../_shared/cors.ts";
import { getSupabaseClient } from "../_shared/supabase-client.ts";

const DESKTOP_DEFAULT_WATCHLIST_ID = "00000000-0000-0000-0000-000000000001";
const DESKTOP_DEFAULT_USER_ID = "00000000-0000-0000-0000-000000000001";
const MAX_WATCHLIST_SYMBOLS = 30;

function normalizeTickers(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of raw) {
    if (typeof item !== "string") continue;
    const clean = item.trim().toUpperCase().replace(/[^A-Z0-9./-]/g, "");
    if (!clean || clean.length > 12 || seen.has(clean)) continue;
    seen.add(clean);
    out.push(clean);
    if (out.length >= MAX_WATCHLIST_SYMBOLS) break;
  }
  return out;
}

serve(async (req: Request): Promise<Response> => {
  const origin = req.headers.get("origin");
  if (req.method === "OPTIONS") {
    return handlePreflight(origin);
  }
  const corsHeaders = getCorsHeaders(origin);

  const respond = (body: unknown, status = 200): Response =>
    new Response(JSON.stringify(body), {
      status,
      headers: { ...corsHeaders, "Content-Type": "application/json" },
    });

  try {
    const supabase = getSupabaseClient();

    // Determine target watchlist (authenticated user's primary watchlist or desktop default)
    let watchlistId = DESKTOP_DEFAULT_WATCHLIST_ID;
    let userId = DESKTOP_DEFAULT_USER_ID;

    const authHeader = req.headers.get("Authorization") ?? "";
    const bearer = authHeader.startsWith("Bearer ") ? authHeader.slice(7) : "";
    if (bearer) {
      const { data: { user } } = await supabase.auth.getUser(bearer);
      if (user?.id) {
        userId = user.id;
        const { data: existingWl } = await supabase
          .from("watchlists")
          .select("id")
          .eq("user_id", userId)
          .order("created_at", { ascending: true })
          .limit(1)
          .maybeSingle();

        if (existingWl?.id) {
          watchlistId = existingWl.id as string;
        } else {
          const { data: createdWl } = await supabase
            .from("watchlists")
            .insert({ user_id: userId, name: "Default Watchlist" })
            .select("id")
            .single();
          if (createdWl?.id) watchlistId = createdWl.id as string;
        }
      }
    }

    // Ensure the default desktop watchlist row exists
    if (watchlistId === DESKTOP_DEFAULT_WATCHLIST_ID) {
      await supabase
        .from("watchlists")
        .upsert(
          {
            id: DESKTOP_DEFAULT_WATCHLIST_ID,
            user_id: DESKTOP_DEFAULT_USER_ID,
            name: "Desktop Watchlist",
          },
          { onConflict: "id" },
        );
    }

    if (req.method === "GET") {
      const { data: items, error } = await supabase
        .from("watchlist_items")
        .select("symbol_id, symbols(ticker)")
        .eq("watchlist_id", watchlistId)
        .order("added_at", { ascending: true });

      if (error) {
        console.error("[watchlist-sync] GET error:", error);
        return respond({ error: "Failed to load watchlist" }, 500);
      }

      const symbols = (items ?? [])
        .map((row: Record<string, unknown>) => {
          const sym = row.symbols as { ticker?: string } | null;
          return sym?.ticker?.toUpperCase();
        })
        .filter((t): t is string => Boolean(t));

      return respond({ watchlist_id: watchlistId, symbols });
    }

    if (req.method === "PUT" || req.method === "POST") {
      const payload = await req.json().catch(() => ({}));
      const desiredTickers = normalizeTickers(payload?.symbols);

      // 1. Fetch current watchlist items
      const { data: currentRows } = await supabase
        .from("watchlist_items")
        .select("symbol_id, symbols(ticker)")
        .eq("watchlist_id", watchlistId);

      const currentByTicker = new Map<string, string>();
      for (const row of currentRows ?? []) {
        const sym = (row as Record<string, unknown>).symbols as
          | { ticker?: string }
          | null;
        const ticker = sym?.ticker?.toUpperCase();
        const symbolId = (row as Record<string, unknown>).symbol_id as string;
        if (ticker && symbolId) {
          currentByTicker.set(ticker, symbolId);
        }
      }

      // 2. Ensure all desired tickers exist in public.symbols
      if (desiredTickers.length > 0) {
        await supabase
          .from("symbols")
          .upsert(
            desiredTickers.map((t) => ({
              ticker: t,
              asset_type: "stock",
              name: t,
              description: t,
              is_active: true,
            })),
            { onConflict: "ticker", ignoreDuplicates: true },
          );
      }

      const { data: symbolRows, error: symErr } = desiredTickers.length > 0
        ? await supabase
          .from("symbols")
          .select("id, ticker")
          .in("ticker", desiredTickers)
        : { data: [], error: null };

      if (symErr) {
        console.error("[watchlist-sync] symbols lookup error:", symErr);
        return respond({ error: "Failed to resolve symbols" }, 500);
      }

      const idByTicker = new Map<string, string>();
      for (const row of symbolRows ?? []) {
        idByTicker.set(
          String(row.ticker).toUpperCase(),
          String(row.id),
        );
      }

      const desiredSet = new Set(desiredTickers);
      const added: string[] = [];
      const removed: string[] = [];

      // 3. Insert newly added tickers
      const toInsert: Array<{
        watchlist_id: string;
        symbol_id: string;
        ticker: string;
      }> = [];
      for (const t of desiredTickers) {
        if (!currentByTicker.has(t)) {
          const sid = idByTicker.get(t);
          if (sid) {
            toInsert.push({
              watchlist_id: watchlistId,
              symbol_id: sid,
              ticker: t,
            });
            added.push(t);
          }
        }
      }
      if (toInsert.length > 0) {
        const { error: insErr } = await supabase
          .from("watchlist_items")
          .upsert(toInsert, { onConflict: "watchlist_id,symbol_id" });
        if (insErr) {
          console.error("[watchlist-sync] insert error:", insErr);
          return respond({ error: "Failed to add watchlist symbols" }, 500);
        }
      }

      // 4. Delete removed tickers
      const toDeleteIds: string[] = [];
      for (const [ticker, sid] of currentByTicker.entries()) {
        if (!desiredSet.has(ticker)) {
          toDeleteIds.push(sid);
          removed.push(ticker);
        }
      }
      if (toDeleteIds.length > 0) {
        const { error: delErr } = await supabase
          .from("watchlist_items")
          .delete()
          .eq("watchlist_id", watchlistId)
          .in("symbol_id", toDeleteIds);
        if (delErr) {
          console.error("[watchlist-sync] delete error:", delErr);
          return respond({ error: "Failed to remove watchlist symbols" }, 500);
        }
      }

      return respond({
        watchlist_id: watchlistId,
        symbols: desiredTickers,
        added,
        removed,
      });
    }

    return respond({ error: "Method not allowed" }, 405);
  } catch (err) {
    console.error("[watchlist-sync] unexpected error:", err);
    return respond({ error: "Internal server error" }, 500);
  }
});
