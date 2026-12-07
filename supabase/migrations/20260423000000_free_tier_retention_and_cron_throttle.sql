-- ============================================================================
-- Migration: Free-Tier Storage Retention, DB Size Guardrail & Cron Throttling
-- Target Supabase Project: teszsnoothxfmqraicaj
-- ============================================================================
-- Keeps the database safely under the 500 MB Supabase Free-tier cap and
-- trims pg_cron Edge Function polling to stay well under 500k calls/month:
--   1. Tightens retention_policies and extends run_retention_cleanup() to cover
--      options snapshots, intraday OHLCV bars, ML/feature tables, and logs.
--   2. Adds enforce_free_tier_db_size_guardrail() (350 MB warn / 420 MB hard)
--      scheduled every 6 hours to aggressively prune before hitting 500 MB.
--   3. Re-wires and throttles all pg_cron Edge Function jobs to the new
--      project ref (teszsnoothxfmqraicaj) with app.supabase_url override.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pg_cron;

-- ============================================================================
-- SECTION 1: Free-Tier Retention Policies
-- ============================================================================

INSERT INTO retention_policies (table_name, retention_days, archive_enabled, archive_table_name)
VALUES
    -- Options snapshots (highest volume)
    ('options_price_history', 7, false, NULL),
    ('options_chain_snapshots', 7, false, NULL),
    ('options_snapshots', 7, false, NULL),
    ('options_feature_snapshots', 14, false, NULL),

    -- Intraday OHLCV bars (daily/weekly bars are preserved indefinitely)
    ('ohlc_bars_v2_m1', 2, false, NULL),
    ('ohlc_bars_v2_m5_m15', 14, false, NULL),
    ('ohlc_bars_v2_h1_h4', 60, false, NULL),
    ('intraday_bars_1m', 2, false, NULL),
    ('intraday_bars_5m_15m', 14, false, NULL),

    -- ML features, indicators & intraday forecasts
    ('ml_features', 14, false, NULL),
    ('feature_rows', 14, false, NULL),
    ('indicator_values', 14, false, NULL),
    ('ml_forecasts_intraday', 14, false, NULL),
    ('ml_forecast_paths_intraday', 14, false, NULL),
    ('forecast_points', 14, false, NULL),

    -- Operational logs, heartbeats & job queues
    ('job_runs', 7, false, NULL),
    ('ingestion_runs', 7, false, NULL),
    ('orchestrator_heartbeat', 7, false, NULL),
    ('ml_data_quality_log', 7, false, NULL),
    ('strategy_execution_log', 7, false, NULL),
    ('validation_audits', 7, false, NULL),
    ('ranking_jobs', 7, false, NULL),
    ('forecast_jobs', 7, false, NULL),
    ('job_queue', 7, false, NULL),
    ('scanner_alerts', 14, false, NULL),
    ('news_items', 30, false, NULL),
    ('forecast_evaluations', 90, false, NULL)
ON CONFLICT (table_name) DO UPDATE
SET retention_days = EXCLUDED.retention_days,
    archive_enabled = EXCLUDED.archive_enabled,
    archive_table_name = EXCLUDED.archive_table_name,
    updated_at = NOW();

-- ============================================================================
-- SECTION 2: Expanded Master Retention Cleanup Function
-- ============================================================================

CREATE OR REPLACE FUNCTION run_retention_cleanup()
RETURNS TABLE (
    table_name TEXT,
    rows_deleted INTEGER
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_policy RECORD;
    v_deleted INTEGER;
    v_cutoff TIMESTAMPTZ;
BEGIN
    FOR v_policy IN SELECT * FROM retention_policies WHERE retention_days > 0 ORDER BY table_name LOOP
        v_deleted := 0;
        v_cutoff := NOW() - (v_policy.retention_days || ' days')::INTERVAL;

        CASE v_policy.table_name
            -- Options snapshots
            WHEN 'options_price_history' THEN
                IF to_regclass('public.options_price_history') IS NOT NULL THEN
                    DELETE FROM options_price_history WHERE snapshot_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'options_chain_snapshots' THEN
                IF to_regclass('public.options_chain_snapshots') IS NOT NULL THEN
                    DELETE FROM options_chain_snapshots WHERE fetched_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'options_snapshots' THEN
                IF to_regclass('public.options_snapshots') IS NOT NULL THEN
                    DELETE FROM options_snapshots WHERE snapshot_time < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'options_feature_snapshots' THEN
                IF to_regclass('public.options_feature_snapshots') IS NOT NULL THEN
                    DELETE FROM options_feature_snapshots WHERE ts_utc < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            -- OHLC bars (tiered by timeframe; d1/w1 kept indefinitely)
            WHEN 'ohlc_bars_v2_m1' THEN
                IF to_regclass('public.ohlc_bars_v2') IS NOT NULL THEN
                    DELETE FROM ohlc_bars_v2
                    WHERE timeframe = 'm1' AND ts < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ohlc_bars_v2_m5_m15' THEN
                IF to_regclass('public.ohlc_bars_v2') IS NOT NULL THEN
                    DELETE FROM ohlc_bars_v2
                    WHERE timeframe IN ('m5', 'm15') AND ts < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ohlc_bars_v2_h1_h4' THEN
                IF to_regclass('public.ohlc_bars_v2') IS NOT NULL THEN
                    DELETE FROM ohlc_bars_v2
                    WHERE timeframe IN ('h1', 'h4') AND ts < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'intraday_bars_1m' THEN
                IF to_regclass('public.intraday_bars') IS NOT NULL THEN
                    DELETE FROM intraday_bars
                    WHERE timeframe = '1m' AND ts < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'intraday_bars_5m_15m' THEN
                IF to_regclass('public.intraday_bars') IS NOT NULL THEN
                    DELETE FROM intraday_bars
                    WHERE timeframe IN ('5m', '15m') AND ts < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            -- ML / Feature / Forecast tables
            WHEN 'ml_features' THEN
                IF to_regclass('public.ml_features') IS NOT NULL THEN
                    DELETE FROM ml_features
                    WHERE (timeframe <> 'd1' AND ts < v_cutoff)
                       OR (timeframe = 'd1' AND ts < NOW() - INTERVAL '365 days');
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'feature_rows' THEN
                IF to_regclass('public.feature_rows') IS NOT NULL THEN
                    DELETE FROM feature_rows WHERE ts < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'indicator_values' THEN
                IF to_regclass('public.indicator_values') IS NOT NULL THEN
                    DELETE FROM indicator_values
                    WHERE (timeframe IN ('m15', 'h1', 'h4') AND ts < v_cutoff)
                       OR (timeframe IN ('d1', 'w1') AND ts < NOW() - INTERVAL '365 days');
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ml_forecasts_intraday' THEN
                IF to_regclass('public.ml_forecasts_intraday') IS NOT NULL THEN
                    DELETE FROM ml_forecasts_intraday
                    WHERE created_at < v_cutoff
                       OR (expires_at IS NOT NULL AND expires_at < NOW() - INTERVAL '7 days');
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ml_forecast_paths_intraday' THEN
                IF to_regclass('public.ml_forecast_paths_intraday') IS NOT NULL THEN
                    DELETE FROM ml_forecast_paths_intraday
                    WHERE created_at < v_cutoff
                       OR (expires_at IS NOT NULL AND expires_at < NOW() - INTERVAL '7 days');
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'forecast_points' THEN
                IF to_regclass('public.forecast_points') IS NOT NULL THEN
                    DELETE FROM forecast_points WHERE created_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'forecast_evaluations' THEN
                IF to_regclass('public.forecast_evaluations') IS NOT NULL THEN
                    DELETE FROM forecast_evaluations WHERE evaluation_date < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            -- Logs, heartbeats & job queues
            WHEN 'job_runs' THEN
                IF to_regclass('public.job_runs') IS NOT NULL THEN
                    DELETE FROM job_runs WHERE created_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ingestion_runs' THEN
                IF to_regclass('public.ingestion_runs') IS NOT NULL THEN
                    DELETE FROM ingestion_runs WHERE created_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'orchestrator_heartbeat' THEN
                IF to_regclass('public.orchestrator_heartbeat') IS NOT NULL THEN
                    DELETE FROM orchestrator_heartbeat WHERE updated_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ml_data_quality_log' THEN
                IF to_regclass('public.ml_data_quality_log') IS NOT NULL THEN
                    DELETE FROM ml_data_quality_log WHERE created_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'strategy_execution_log' THEN
                IF to_regclass('public.strategy_execution_log') IS NOT NULL THEN
                    DELETE FROM strategy_execution_log WHERE created_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'validation_audits' THEN
                IF to_regclass('public.validation_audits') IS NOT NULL THEN
                    DELETE FROM validation_audits WHERE logged_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'ranking_jobs' THEN
                IF to_regclass('public.ranking_jobs') IS NOT NULL THEN
                    DELETE FROM ranking_jobs
                    WHERE status IN ('completed', 'failed') AND completed_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'job_queue' THEN
                IF to_regclass('public.job_queue') IS NOT NULL THEN
                    DELETE FROM job_queue
                    WHERE status IN ('completed', 'failed') AND completed_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'forecast_jobs' THEN
                IF to_regclass('public.forecast_jobs') IS NOT NULL THEN
                    DELETE FROM forecast_jobs
                    WHERE status IN ('completed', 'failed') AND completed_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'scanner_alerts' THEN
                IF to_regclass('public.scanner_alerts') IS NOT NULL THEN
                    DELETE FROM scanner_alerts
                    WHERE (expires_at IS NOT NULL AND expires_at < NOW())
                       OR created_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            WHEN 'news_items' THEN
                IF to_regclass('public.news_items') IS NOT NULL THEN
                    DELETE FROM news_items WHERE fetched_at < v_cutoff;
                    GET DIAGNOSTICS v_deleted = ROW_COUNT;
                END IF;

            ELSE
                CONTINUE;
        END CASE;

        UPDATE retention_policies
        SET last_cleanup_at = NOW(),
            rows_deleted_last_run = v_deleted,
            updated_at = NOW()
        WHERE retention_policies.table_name = v_policy.table_name;

        table_name := v_policy.table_name;
        rows_deleted := v_deleted;
        RETURN NEXT;
    END LOOP;
END;
$$;

-- ============================================================================
-- SECTION 3: Free-Tier DB Size Guardrail (< 500 MB cap)
-- ============================================================================

CREATE OR REPLACE FUNCTION enforce_free_tier_db_size_guardrail(
    p_warn_mb INTEGER DEFAULT 350,
    p_hard_mb INTEGER DEFAULT 420
)
RETURNS TABLE (
    size_before_mb NUMERIC,
    size_after_mb NUMERIC,
    guardrail_triggered BOOLEAN,
    total_rows_deleted BIGINT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    v_before_mb NUMERIC;
    v_after_mb NUMERIC;
    v_triggered BOOLEAN := false;
    v_total BIGINT := 0;
    v_rows INTEGER := 0;
BEGIN
    v_before_mb := ROUND((pg_database_size(current_database()) / (1024.0 * 1024.0))::NUMERIC, 2);

    IF v_before_mb >= p_warn_mb THEN
        v_triggered := true;
        RAISE WARNING 'Free-tier DB guardrail triggered: %.2f MB >= % MB warn threshold', v_before_mb, p_warn_mb;

        -- Stage 1: Aggressive prune of highest-volume tables
        IF to_regclass('public.options_price_history') IS NOT NULL THEN
            DELETE FROM options_price_history WHERE snapshot_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.options_chain_snapshots') IS NOT NULL THEN
            DELETE FROM options_chain_snapshots WHERE fetched_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.options_snapshots') IS NOT NULL THEN
            DELETE FROM options_snapshots WHERE snapshot_time < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.options_feature_snapshots') IS NOT NULL THEN
            DELETE FROM options_feature_snapshots WHERE ts_utc < NOW() - INTERVAL '3 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.ohlc_bars_v2') IS NOT NULL THEN
            DELETE FROM ohlc_bars_v2
            WHERE (timeframe = 'm1' AND ts < NOW() - INTERVAL '1 day')
               OR (timeframe IN ('m5', 'm15') AND ts < NOW() - INTERVAL '7 days')
               OR (timeframe IN ('h1', 'h4') AND ts < NOW() - INTERVAL '30 days');
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.intraday_bars') IS NOT NULL THEN
            DELETE FROM intraday_bars WHERE ts < NOW() - INTERVAL '3 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.ml_forecasts_intraday') IS NOT NULL THEN
            DELETE FROM ml_forecasts_intraday WHERE created_at < NOW() - INTERVAL '5 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.ml_forecast_paths_intraday') IS NOT NULL THEN
            DELETE FROM ml_forecast_paths_intraday WHERE created_at < NOW() - INTERVAL '5 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.forecast_points') IS NOT NULL THEN
            DELETE FROM forecast_points WHERE created_at < NOW() - INTERVAL '5 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.feature_rows') IS NOT NULL THEN
            DELETE FROM feature_rows WHERE ts < NOW() - INTERVAL '5 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.indicator_values') IS NOT NULL THEN
            DELETE FROM indicator_values
            WHERE timeframe IN ('m15', 'h1', 'h4') AND ts < NOW() - INTERVAL '5 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.job_runs') IS NOT NULL THEN
            DELETE FROM job_runs WHERE created_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.ingestion_runs') IS NOT NULL THEN
            DELETE FROM ingestion_runs WHERE created_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.ml_data_quality_log') IS NOT NULL THEN
            DELETE FROM ml_data_quality_log WHERE created_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.strategy_execution_log') IS NOT NULL THEN
            DELETE FROM strategy_execution_log WHERE created_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        IF to_regclass('public.validation_audits') IS NOT NULL THEN
            DELETE FROM validation_audits WHERE logged_at < NOW() - INTERVAL '2 days';
            GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
        END IF;

        -- Stage 2: Hard-threshold emergency trim (if still above hard cap)
        IF v_before_mb >= p_hard_mb THEN
            RAISE WARNING 'Free-tier DB hard guardrail triggered: %.2f MB >= % MB hard threshold', v_before_mb, p_hard_mb;

            IF to_regclass('public.options_price_history') IS NOT NULL THEN
                DELETE FROM options_price_history WHERE snapshot_at < NOW() - INTERVAL '1 day';
                GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
            END IF;

            IF to_regclass('public.options_chain_snapshots') IS NOT NULL THEN
                DELETE FROM options_chain_snapshots WHERE fetched_at < NOW() - INTERVAL '1 day';
                GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
            END IF;

            IF to_regclass('public.options_snapshots') IS NOT NULL THEN
                DELETE FROM options_snapshots WHERE snapshot_time < NOW() - INTERVAL '1 day';
                GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
            END IF;

            IF to_regclass('public.ohlc_bars_v2') IS NOT NULL THEN
                DELETE FROM ohlc_bars_v2
                WHERE timeframe IN ('m5', 'm15') AND ts < NOW() - INTERVAL '3 days';
                GET DIAGNOSTICS v_rows = ROW_COUNT; v_total := v_total + v_rows;
            END IF;
        END IF;
    END IF;

    v_after_mb := ROUND((pg_database_size(current_database()) / (1024.0 * 1024.0))::NUMERIC, 2);

    size_before_mb := v_before_mb;
    size_after_mb := v_after_mb;
    guardrail_triggered := v_triggered;
    total_rows_deleted := v_total;
    RETURN NEXT;
END;
$$;

COMMENT ON FUNCTION enforce_free_tier_db_size_guardrail IS
  'Checks current DB size against free-tier thresholds (default 350 MB warn / 420 MB hard) and aggressively prunes high-volume tables.';

-- ============================================================================
-- SECTION 4: Re-wire Manual Trigger Helpers to teszsnoothxfmqraicaj
-- ============================================================================

CREATE OR REPLACE FUNCTION trigger_backfill_worker()
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_key text;
    v_url text;
    v_response jsonb;
BEGIN
    SELECT decrypted_secret INTO v_key
    FROM vault.decrypted_secrets
    WHERE name = 'service_role_key';

    IF v_key IS NULL THEN
        RAISE EXCEPTION 'Vault secret service_role_key not found';
    END IF;

    v_url := COALESCE(
        NULLIF(current_setting('app.supabase_url', true), ''),
        'https://teszsnoothxfmqraicaj.supabase.co'
    ) || '/functions/v1/run-backfill-worker';

    SELECT content::jsonb INTO v_response
    FROM net.http_post(
        url := v_url,
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'Authorization', 'Bearer ' || v_key,
            'X-SB-Gateway-Key', v_key
        ),
        body := '{}'
    );

    RETURN v_response;
END;
$$;

CREATE OR REPLACE FUNCTION trigger_multi_leg_evaluate()
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_url text;
    v_response jsonb;
BEGIN
    v_url := COALESCE(
        NULLIF(current_setting('app.supabase_url', true), ''),
        'https://teszsnoothxfmqraicaj.supabase.co'
    ) || '/functions/v1/multi-leg-evaluate';

    SELECT content::jsonb INTO v_response
    FROM net.http_post(
        url := v_url,
        headers := jsonb_build_object(
            'Content-Type', 'application/json',
            'Authorization', 'Bearer ' || (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key')
        ),
        body := '{}'
    );

    RETURN v_response;
END;
$$;

-- ============================================================================
-- SECTION 5: Re-wire & Throttle pg_cron Schedules for Free Tier
-- ============================================================================

DO $$
DECLARE
    v_job text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        RAISE NOTICE 'pg_cron extension not available - skipping cron reschedule';
        RETURN;
    END IF;

    -- Unschedule existing jobs cleanly before re-registering
    FOREACH v_job IN ARRAY ARRAY[
        'backfill-worker-every-minute',
        'orchestrator-tick',
        'ingest-live',
        'intraday-live-refresh',
        'multi-leg-evaluate-15min',
        'retention-cleanup',
        'free-tier-db-guardrail',
        'stale-job-reset',
        'vacuum-analyze-daily'
    ] LOOP
        BEGIN
            PERFORM cron.unschedule(v_job);
        EXCEPTION WHEN OTHERS THEN
            NULL;
        END;
    END LOOP;

    -- 1. Backfill worker: throttled from every 1 min (24/7) -> every 15 min during market hours Mon-Fri
    PERFORM cron.schedule(
        'backfill-worker-every-minute',
        '*/15 13-22 * * 1-5',
        $cmd$
            SELECT net.http_post(
                url := COALESCE(NULLIF(current_setting('app.supabase_url', true), ''), 'https://teszsnoothxfmqraicaj.supabase.co') || '/functions/v1/run-backfill-worker',
                headers := jsonb_build_object(
                    'Content-Type', 'application/json',
                    'Authorization', 'Bearer ' || (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key'),
                    'X-SB-Gateway-Key', (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key')
                ),
                body := '{}',
                timeout_milliseconds := 29000
            );
        $cmd$
    );

    -- 2. Orchestrator tick: throttled from every 1 min (24/7) -> every 15 min during market hours Mon-Fri
    PERFORM cron.schedule(
        'orchestrator-tick',
        '*/15 13-22 * * 1-5',
        $cmd$
            SELECT net.http_post(
                url := COALESCE(NULLIF(current_setting('app.supabase_url', true), ''), 'https://teszsnoothxfmqraicaj.supabase.co') || '/functions/v1/orchestrator?action=tick',
                headers := jsonb_build_object(
                    'Authorization', 'Bearer ' || COALESCE(NULLIF(current_setting('app.supabase_service_role_key', true), ''), (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key')),
                    'Content-Type', 'application/json'
                ),
                body := '{}'::jsonb
            );
        $cmd$
    );

    -- 3. Ingest live: throttled from every 1 min -> every 5 min during market hours Mon-Fri
    PERFORM cron.schedule(
        'ingest-live',
        '*/5 13-20 * * 1-5',
        $cmd$
            SELECT net.http_post(
                url := COALESCE(NULLIF(current_setting('app.supabase_url', true), ''), 'https://teszsnoothxfmqraicaj.supabase.co') || '/functions/v1/ingest-live',
                headers := jsonb_build_object(
                    'Content-Type', 'application/json',
                    'x-sb-gateway-key', COALESCE(NULLIF(current_setting('app.sb_gateway_key', true), ''), (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key'))
                ),
                body := '{}'::jsonb
            );
        $cmd$
    );

    -- 4. Intraday live refresh: every 15 min during market hours Mon-Fri (re-wired to new project)
    PERFORM cron.schedule(
        'intraday-live-refresh',
        '*/15 13-20 * * 1-5',
        $cmd$
            SELECT net.http_post(
                url := COALESCE(NULLIF(current_setting('app.supabase_url', true), ''), 'https://teszsnoothxfmqraicaj.supabase.co') || '/functions/v1/intraday-live-refresh',
                headers := jsonb_build_object(
                    'Content-Type', 'application/json',
                    'Authorization', 'Bearer ' || (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key'),
                    'X-SB-Gateway-Key', (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key')
                ),
                body := '{}',
                timeout_milliseconds := 58000
            );
        $cmd$
    );

    -- 5. Multi-leg evaluate: throttled from every 15 min -> every 30 min during market hours Mon-Fri
    PERFORM cron.schedule(
        'multi-leg-evaluate-15min',
        '0,30 14-21 * * 1-5',
        $cmd$
            SELECT net.http_post(
                url := COALESCE(NULLIF(current_setting('app.supabase_url', true), ''), 'https://teszsnoothxfmqraicaj.supabase.co') || '/functions/v1/multi-leg-evaluate',
                headers := jsonb_build_object(
                    'Content-Type', 'application/json',
                    'Authorization', 'Bearer ' || (SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name = 'service_role_key')
                ),
                body := '{}',
                timeout_milliseconds := 55000
            );
        $cmd$
    );

    -- 6. Daily retention cleanup at 03:00 UTC
    PERFORM cron.schedule(
        'retention-cleanup',
        '0 3 * * *',
        'SELECT * FROM run_retention_cleanup();'
    );

    -- 7. Free-tier DB size guardrail every 6 hours
    PERFORM cron.schedule(
        'free-tier-db-guardrail',
        '15 */6 * * *',
        'SELECT * FROM enforce_free_tier_db_size_guardrail(350, 420);'
    );

    -- 8. Stale job reset: throttled from every 15 min -> every 30 min
    PERFORM cron.schedule(
        'stale-job-reset',
        '*/30 * * * *',
        'SELECT * FROM reset_stale_jobs(30);'
    );

    -- 9. Daily VACUUM ANALYZE at 04:00 UTC to reclaim dead tuple space after cleanup
    PERFORM cron.schedule(
        'vacuum-analyze-daily',
        '0 4 * * *',
        'VACUUM ANALYZE options_price_history, ohlc_bars_v2, ml_forecasts_intraday, job_queue, ranking_jobs;'
    );

    RAISE NOTICE 'Free-tier pg_cron jobs scheduled for project teszsnoothxfmqraicaj';
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'Could not reschedule pg_cron jobs: %', SQLERRM;
END $$;
