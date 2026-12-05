// train-model: Train ML model for a symbol/timeframe
// POST /train-model { symbol, timeframe?, lookbackDays? }
//
// Calls FastAPI to train ensemble model and returns training metrics.

import { serve } from "https://deno.land/std@0.208.0/http/server.ts";
import { corsResponse, handlePreflight } from "../_shared/cors.ts";
import { callFastApi } from "../_shared/fastapi-client.ts";

interface TrainModelRequest {
  symbol: string;
  timeframe?: string;
  lookbackDays?: number;
}

interface TrainingMetrics {
  trainAccuracy: number;
  validationAccuracy: number;
  testAccuracy: number;
  trainSamples: number;
  validationSamples: number;
  testSamples: number;
}

interface ModelInfo {
  modelHash: string;
  featureCount: number;
  trainedAt: string;
}

interface TrainModelResponse {
  symbol: string;
  timeframe: string;
  lookbackDays: number;
  status: string;
  trainingMetrics: TrainingMetrics;
  modelInfo: ModelInfo;
  ensembleWeights: Record<string, number>;
  featureImportance: Record<string, number>;
}

serve(async (req) => {
  const origin = req.headers.get("Origin");

  // Handle CORS preflight
  if (req.method === "OPTIONS") {
    return handlePreflight(origin);
  }

  // Gateway key authentication — only service/cron callers should invoke this
  const gatewayKey = Deno.env.get("SB_GATEWAY_KEY");
  if (!gatewayKey || gatewayKey.length === 0) {
    console.error("[train-model] SB_GATEWAY_KEY not configured");
    return new Response(
      JSON.stringify({ error: "Server misconfiguration" }),
      { status: 500, headers: { "Content-Type": "application/json" } },
    );
  }
  const callerKey = req.headers.get("x-sb-gateway-key") ??
    req.headers.get("X-SB-Gateway-Key") ?? "";
  const encoder = new TextEncoder();
  const a = encoder.encode(callerKey);
  const b = encoder.encode(gatewayKey);
  let mismatch = a.length ^ b.length;
  for (let i = 0; i < Math.min(a.length, b.length); i++) {
    mismatch |= a[i] ^ b[i];
  }
  if (mismatch !== 0) {
    console.warn("[train-model] Invalid or missing X-SB-Gateway-Key");
    return corsResponse({ error: "Unauthorized" }, 401, origin);
  }

  try {
    const request: TrainModelRequest = await req.json();

    if (!request.symbol) {
      return corsResponse(
        { error: "symbol is required" },
        400,
        origin,
      );
    }

    if (!/^[A-Z0-9./\-]{1,20}$/i.test(request.symbol)) {
      return corsResponse(
        { error: "Invalid symbol format" },
        400,
        origin,
      );
    }

    // Call FastAPI endpoint
    const response = await callFastApi<TrainModelResponse>(
      "/api/v1/train-model",
      {
        method: "POST",
        body: JSON.stringify({
          symbol: request.symbol.toUpperCase(),
          timeframe: request.timeframe || "d1",
          lookbackDays: request.lookbackDays || 90,
        }),
      },
    );

    return corsResponse(response, 200, origin);
  } catch (error) {
    console.error("Error training model:", error);
    return corsResponse(
      { error: "An internal error occurred" },
      500,
      origin,
    );
  }
});
