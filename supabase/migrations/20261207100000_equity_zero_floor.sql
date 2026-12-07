-- Reconcile older negative daily totals so losses below zero do not suppress
-- future positive route rewards. Keep the running 30-day balance floored at zero.
WITH daily_totals AS (
  SELECT user_id, equity_day, SUM(equity_delta) AS daily_delta
  FROM public.user_equity_daily
  WHERE equity_day >= CURRENT_DATE - 29
    AND equity_day <= CURRENT_DATE
  GROUP BY user_id, equity_day
), prefix_totals AS (
  SELECT user_id,
         equity_day,
         SUM(daily_delta) OVER (
           PARTITION BY user_id
           ORDER BY equity_day
           ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
         ) AS prefix_total
  FROM daily_totals
), floored_totals AS (
  SELECT user_id,
         equity_day,
         prefix_total - LEAST(
           0::DOUBLE PRECISION,
           MIN(prefix_total) OVER (
             PARTITION BY user_id
             ORDER BY equity_day
             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           )
         ) AS floored_total
  FROM prefix_totals
), normalized_daily AS (
  SELECT user_id,
         equity_day,
         floored_total - LAG(floored_total, 1, 0::DOUBLE PRECISION) OVER (
           PARTITION BY user_id
           ORDER BY equity_day
         ) AS normalized_delta
  FROM floored_totals
)
UPDATE public.user_equity_daily AS daily
SET equity_delta = normalized.normalized_delta,
    updated_at = NOW()
FROM normalized_daily AS normalized
WHERE daily.user_id = normalized.user_id
  AND daily.equity_day = normalized.equity_day;

UPDATE public.user_equity AS equity
SET rolling_score = GREATEST(COALESCE((
      SELECT SUM(daily.equity_delta)
      FROM public.user_equity_daily AS daily
      WHERE daily.user_id = equity.user_id
        AND daily.equity_day >= CURRENT_DATE - 29
        AND daily.equity_day <= CURRENT_DATE
    ), 0), 0),
    updated_at = NOW();
