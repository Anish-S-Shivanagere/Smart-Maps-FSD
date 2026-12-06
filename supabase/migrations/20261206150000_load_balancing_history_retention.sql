-- Keep rolling scores separate from the ten trip-history cards retained per user.
CREATE TABLE IF NOT EXISTS public.user_equity_daily (
  user_id TEXT NOT NULL,
  equity_day DATE NOT NULL,
  equity_delta DOUBLE PRECISION NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (user_id, equity_day)
);

CREATE INDEX IF NOT EXISTS user_equity_daily_day_idx
  ON public.user_equity_daily (equity_day);

ALTER TABLE public.user_equity_daily ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.user_equity_daily FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.user_equity_daily TO anon, authenticated;

DROP POLICY IF EXISTS user_equity_daily_read_own ON public.user_equity_daily;
CREATE POLICY user_equity_daily_read_own
  ON public.user_equity_daily
  FOR SELECT TO anon, authenticated
  USING (
    (SELECT public.is_firebase_user())
    AND user_id = (SELECT auth.jwt()->>'sub')
  );

-- Backfill the compact score ledger before pruning older trip-history rows.
INSERT INTO public.user_equity_daily (user_id, equity_day, equity_delta, updated_at)
SELECT
  user_id,
  (created_at AT TIME ZONE 'UTC')::DATE,
  SUM(equity_delta),
  NOW()
FROM public.trip_history
WHERE created_at >= NOW() - INTERVAL '30 days'
GROUP BY user_id, (created_at AT TIME ZONE 'UTC')::DATE
ON CONFLICT (user_id, equity_day) DO NOTHING;

DELETE FROM public.user_equity_daily
WHERE equity_day < CURRENT_DATE - 29;

CREATE OR REPLACE FUNCTION public.get_rolling_equity()
RETURNS DOUBLE PRECISION
LANGUAGE SQL
STABLE
SECURITY INVOKER
SET search_path = ''
AS $$
  SELECT GREATEST(COALESCE(SUM(daily.equity_delta), 0), 0)::DOUBLE PRECISION
  FROM public.user_equity_daily AS daily
  WHERE daily.user_id = (SELECT auth.jwt()->>'sub')
    AND daily.equity_day >= CURRENT_DATE - 29
    AND daily.equity_day <= CURRENT_DATE;
$$;

REVOKE ALL ON FUNCTION public.get_rolling_equity() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.get_rolling_equity() TO anon, authenticated;

-- Refresh cached scores using the floored 30-day total.
UPDATE public.user_equity AS equity
SET rolling_score = GREATEST(COALESCE((
      SELECT SUM(daily.equity_delta)
      FROM public.user_equity_daily AS daily
      WHERE daily.user_id = equity.user_id
        AND daily.equity_day >= CURRENT_DATE - 29
        AND daily.equity_day <= CURRENT_DATE
    ), 0), 0),
    updated_at = NOW();

ALTER TABLE public.user_equity
  DROP CONSTRAINT IF EXISTS user_equity_rolling_score_nonnegative;
ALTER TABLE public.user_equity
  ADD CONSTRAINT user_equity_rolling_score_nonnegative CHECK (rolling_score >= 0);

-- Retain only each user's ten most recent trip details.
WITH ranked_history AS (
  SELECT id,
         ROW_NUMBER() OVER (
           PARTITION BY user_id
           ORDER BY created_at DESC, id DESC
         ) AS history_rank
  FROM public.trip_history
)
DELETE FROM public.trip_history AS history
USING ranked_history
WHERE history.id = ranked_history.id
  AND ranked_history.history_rank > 10;
