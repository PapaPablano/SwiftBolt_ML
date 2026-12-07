-- Fix get_pending_evaluations to map framework horizons (1D, 5D, 10D, 20D)
-- as well as legacy aliases (1W, 1M) to their true trading-day step counts.
-- Previously, 5D/10D/20D fell through to ELSE 1 and were evaluated after 1 day.

CREATE OR REPLACE FUNCTION public.get_pending_evaluations(p_horizon text DEFAULT '1D'::text)
 RETURNS TABLE(
    forecast_id uuid,
    symbol_id uuid,
    symbol text,
    horizon text,
    overall_label trend_label,
    confidence numeric,
    points jsonb,
    created_at timestamp with time zone,
    evaluation_due timestamp with time zone
 )
 LANGUAGE plpgsql
AS $function$
BEGIN
    RETURN QUERY
    SELECT
        f.id AS forecast_id,
        f.symbol_id,
        s.ticker AS symbol,
        f.horizon,
        f.overall_label,
        f.confidence,
        f.points,
        f.created_at,
        due.eval_ts AS evaluation_due
    FROM ml_forecasts f
    JOIN symbols s ON f.symbol_id = s.id
    CROSS JOIN LATERAL (
        SELECT
            CASE UPPER(f.horizon)
                WHEN '1D' THEN 1
                WHEN '5D' THEN 5
                WHEN '1W' THEN 5
                WHEN '10D' THEN 10
                WHEN '20D' THEN 20
                WHEN '1M' THEN 20
                ELSE 1
            END AS steps
    ) p
    LEFT JOIN LATERAL (
        -- Use ohlc_bars_v2 (the active table with fresh data) instead of ohlc_bars
        SELECT b.ts AS eval_ts
        FROM ohlc_bars_v2 b
        WHERE b.symbol_id = f.symbol_id
          AND b.timeframe = 'd1'
          AND b.is_forecast = false
          AND b.ts > f.created_at
        ORDER BY b.ts ASC
        OFFSET (p.steps - 1)
        LIMIT 1
    ) due ON TRUE
    WHERE f.horizon = p_horizon
      AND due.eval_ts IS NOT NULL
      AND due.eval_ts <= NOW()
      AND NOT EXISTS (
        SELECT 1
        FROM forecast_evaluations e
        WHERE e.forecast_id = f.id
      )
    ORDER BY f.created_at ASC
    LIMIT 100;
END;
$function$;
