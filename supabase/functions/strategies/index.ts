// Strategy API: CRUD operations for strategies
// GET /strategies - List all strategies for user
// GET /strategies?id=xxx - Get single strategy
// POST /strategies - Create new strategy
// PUT /strategies - Update strategy
// DELETE /strategies?id=xxx - Delete strategy
//
// AUTH MODEL (documented 2026-04-21):
// - verify_jwt = false in config.toml (allows anon-key access)
// - Auth is OPTIONAL: Bearer token extracts user_id; absent token → user_id = null
// - Uses service-role client (bypasses RLS) — auth scoping is application-level
// - Anon strategies (user_id IS NULL) are shared/public by design
//
// KNOWN LIMITATION: RLS policies (migration 20260222150000) allow ANY anon caller
// to UPDATE/DELETE ANY row where user_id IS NULL. There is no session or device
// token to scope anon ownership. Anon strategy data is intentionally ephemeral
// and unowned — treat as demo/scratch data, not user-owned state.
// Future improvement: add session_token column for anon row scoping.

import { serve } from "https://deno.land/std@0.208.0/http/server.ts";
import {
  errorResponse,
  getCorsHeaders,
  handleCorsOptions,
  jsonResponse,
} from "../_shared/cors.ts";
import { getSupabaseClient } from "../_shared/supabase-client.ts";

interface StrategyConfig {
  entry_conditions: Condition[];
  exit_conditions: Condition[];
  filters: Condition[];
  parameters: Record<string, unknown>;
}

interface Condition {
  type: string;
  name: string;
  operator?: string;
  value?: number | string;
  params?: Record<string, unknown>;
}

interface StrategyRow {
  id: string;
  user_id: string | null;
  name: string;
  description: string | null;
  config: StrategyConfig;
  is_active: boolean;
  paper_trading_enabled: boolean;
  live_trading_enabled: boolean;
  live_risk_pct: number;
  live_daily_loss_limit_pct: number;
  live_max_positions: number;
  live_max_position_pct: number;
  live_trading_paused: boolean;
  created_at: string;
  updated_at: string;
}

serve(async (req) => {
  const origin = req.headers.get("origin");

  if (req.method === "OPTIONS") {
    return handleCorsOptions(origin);
  }

  const supabase = getSupabaseClient();

  // Auth is optional — authenticated users own their strategies, anon users
  // get user_id = null (covered by anon RLS policies).
  const authHeader = req.headers.get("Authorization") ?? "";
  let userId: string | null = null;
  if (authHeader) {
    const { data: { user } } = await supabase.auth.getUser(
      authHeader.replace("Bearer ", ""),
    );
    if (user) userId = user.id;
  }

  const url = new URL(req.url);
  const strategyId = url.searchParams.get("id");
  const action = url.searchParams.get("action");

  let res: Response;
  try {
    switch (req.method) {
      case "GET":
        res = await handleGet(supabase, userId, strategyId, url);
        break;

      case "POST":
        if (action === "duplicate") {
          res = await handleDuplicate(supabase, userId, req);
        } else {
          res = await handleCreate(supabase, userId, req);
        }
        break;

      case "PUT":
        res = await handleUpdate(supabase, userId, req, strategyId);
        break;

      case "DELETE":
        res = await handleDelete(supabase, userId, strategyId);
        break;

      default:
        res = errorResponse("Method not allowed", 405, origin);
        break;
    }
  } catch (err) {
    console.error("[strategies] Unexpected error:", err);
    res = errorResponse("An internal error occurred", 500, origin);
  }

  const headers = new Headers(res.headers);
  for (const [k, v] of Object.entries(getCorsHeaders(origin))) {
    headers.set(k, v);
  }
  return new Response(res.body, { status: res.status, headers });
});

/** Apply user_id filter: IS NULL for anon, = userId for authenticated. */
function applyUserFilter(
  query: ReturnType<ReturnType<typeof getSupabaseClient>["from"]>,
  userId: string | null,
) {
  return userId ? query.eq("user_id", userId) : query.is("user_id", null);
}

async function handleGet(
  supabase: ReturnType<typeof getSupabaseClient>,
  userId: string | null,
  id: string | null,
  url: URL,
) {
  if (id) {
    const { data, error } = await applyUserFilter(
      supabase.from("strategy_user_strategies").select("*").eq("id", id),
      userId,
    ).single();

    if (error || !data) {
      return errorResponse("Strategy not found", 404);
    }
    return jsonResponse({ strategy: data });
  }

  // List strategies with pagination (excludes large config JSONB)
  const offset = parseInt(url.searchParams.get("offset") ?? "0", 10) || 0;
  const { data, error } = await applyUserFilter(
    supabase
      .from("strategy_user_strategies")
      .select(
        "id, name, is_active, paper_trading_enabled, live_trading_enabled, live_trading_paused, created_at, updated_at",
      )
      .order("updated_at", { ascending: false })
      .range(offset, offset + 49)
      .limit(50),
    userId,
  );

  if (error) {
    console.error("[strategies] DB error listing strategies:", error);
    return errorResponse("An internal error occurred", 500);
  }

  return jsonResponse({ strategies: data || [] });
}

async function handleCreate(
  supabase: ReturnType<typeof getSupabaseClient>,
  userId: string | null,
  req: Request,
) {
  const body = await req.json();

  if (!body.name) {
    return errorResponse("Strategy name is required");
  }

  const strategy = {
    user_id: userId,
    name: body.name,
    description: body.description || null,
    config: body.config || {
      entry_conditions: [],
      exit_conditions: [],
      filters: [],
      parameters: {},
    },
    is_active: body.is_active ?? true,
  };

  const { data, error } = await supabase
    .from("strategy_user_strategies")
    .insert(strategy)
    .select()
    .single();

  if (error) {
    console.error("[strategies] DB error creating strategy:", error);
    return errorResponse("An internal error occurred", 500);
  }

  return jsonResponse({ strategy: data }, 201);
}

async function handleUpdate(
  supabase: ReturnType<typeof getSupabaseClient>,
  userId: string | null,
  req: Request,
  id: string | null,
) {
  if (!id) {
    return errorResponse("Strategy ID is required");
  }

  const body = await req.json();

  const hasLiveUpdates = body.live_trading_enabled !== undefined ||
    body.live_risk_pct !== undefined ||
    body.live_daily_loss_limit_pct !== undefined ||
    body.live_max_positions !== undefined ||
    body.live_max_position_pct !== undefined ||
    body.live_trading_paused !== undefined;

  if (hasLiveUpdates && !userId) {
    return errorResponse(
      "Authentication required to modify live trading settings",
      401,
    );
  }

  const updates: Record<string, unknown> = {};
  if (body.name !== undefined) updates.name = body.name;
  if (body.description !== undefined) updates.description = body.description;
  if (body.config !== undefined) updates.config = body.config;
  if (body.is_active !== undefined) updates.is_active = body.is_active;
  if (body.paper_trading_enabled !== undefined) {
    updates.paper_trading_enabled = body.paper_trading_enabled;
  }
  if (body.live_trading_enabled !== undefined) {
    if (typeof body.live_trading_enabled !== "boolean") {
      return errorResponse("live_trading_enabled must be a boolean", 400);
    }
    updates.live_trading_enabled = body.live_trading_enabled;
  }
  if (body.live_risk_pct !== undefined) {
    if (
      typeof body.live_risk_pct !== "number" ||
      !Number.isFinite(body.live_risk_pct) ||
      body.live_risk_pct <= 0 ||
      body.live_risk_pct > 25
    ) {
      return errorResponse("live_risk_pct must be between 0 and 25", 400);
    }
    updates.live_risk_pct = body.live_risk_pct;
  }
  if (body.live_daily_loss_limit_pct !== undefined) {
    if (
      typeof body.live_daily_loss_limit_pct !== "number" ||
      !Number.isFinite(body.live_daily_loss_limit_pct) ||
      body.live_daily_loss_limit_pct <= 0 ||
      body.live_daily_loss_limit_pct > 50
    ) {
      return errorResponse(
        "live_daily_loss_limit_pct must be between 0 and 50",
        400,
      );
    }
    updates.live_daily_loss_limit_pct = body.live_daily_loss_limit_pct;
  }
  if (body.live_max_positions !== undefined) {
    if (
      typeof body.live_max_positions !== "number" ||
      !Number.isInteger(body.live_max_positions) ||
      body.live_max_positions < 1 ||
      body.live_max_positions > 100
    ) {
      return errorResponse(
        "live_max_positions must be an integer between 1 and 100",
        400,
      );
    }
    updates.live_max_positions = body.live_max_positions;
  }
  if (body.live_max_position_pct !== undefined) {
    if (
      typeof body.live_max_position_pct !== "number" ||
      !Number.isFinite(body.live_max_position_pct) ||
      body.live_max_position_pct <= 0 ||
      body.live_max_position_pct > 100
    ) {
      return errorResponse(
        "live_max_position_pct must be between 0 and 100",
        400,
      );
    }
    updates.live_max_position_pct = body.live_max_position_pct;
  }
  if (body.live_trading_paused !== undefined) {
    if (typeof body.live_trading_paused !== "boolean") {
      return errorResponse("live_trading_paused must be a boolean", 400);
    }
    updates.live_trading_paused = body.live_trading_paused;
  }

  const { data, error } = await applyUserFilter(
    supabase
      .from("strategy_user_strategies")
      .update(updates)
      .eq("id", id),
    userId,
  ).select().single();

  if (error) {
    console.error("[strategies] DB error updating strategy:", error);
    return errorResponse("An internal error occurred", 500);
  }

  if (!data) {
    return errorResponse("Strategy not found", 404);
  }

  return jsonResponse({ strategy: data });
}

async function handleDelete(
  supabase: ReturnType<typeof getSupabaseClient>,
  userId: string | null,
  id: string | null,
) {
  if (!id) {
    return errorResponse("Strategy ID is required");
  }

  const { error } = await applyUserFilter(
    supabase
      .from("strategy_user_strategies")
      .delete()
      .eq("id", id),
    userId,
  );

  if (error) {
    console.error("[strategies] DB error deleting strategy:", error);
    return errorResponse("An internal error occurred", 500);
  }

  return jsonResponse({ message: "Strategy deleted" });
}

async function handleDuplicate(
  supabase: ReturnType<typeof getSupabaseClient>,
  userId: string | null,
  req: Request,
) {
  const body = await req.json();
  const sourceId = body.source_id;

  if (!sourceId) {
    return errorResponse("Source strategy ID is required");
  }

  // Get source strategy
  const { data: source, error: fetchError } = await applyUserFilter(
    supabase
      .from("strategy_user_strategies")
      .select("*")
      .eq("id", sourceId),
    userId,
  ).single();

  if (fetchError || !source) {
    return errorResponse("Source strategy not found", 404);
  }

  // Create duplicate
  const { data, error } = await supabase
    .from("strategy_user_strategies")
    .insert({
      user_id: userId,
      name: `${source.name} (Copy)`,
      description: source.description,
      config: source.config,
      is_active: false,
    })
    .select()
    .single();

  if (error) {
    console.error("[strategies] DB error duplicating strategy:", error);
    return errorResponse("An internal error occurred", 500);
  }

  return jsonResponse({ strategy: data }, 201);
}
