-- Firebase UIDs are strings, not UUIDs. Store them directly so Supabase RLS,
-- the browser client, and the FastAPI backend all identify a user the same way.
DROP POLICY IF EXISTS road_segments_read_authenticated ON public.road_segments;
DROP POLICY IF EXISTS road_segments_update_admin ON public.road_segments;
DROP POLICY IF EXISTS trip_history_read_own ON public.trip_history;
DROP POLICY IF EXISTS user_equity_read_own ON public.user_equity;
DROP POLICY IF EXISTS user_roles_read_own ON public.user_roles;

ALTER TABLE public.active_trips
  DROP CONSTRAINT IF EXISTS active_trips_user_id_fkey;
ALTER TABLE public.trip_history
  DROP CONSTRAINT IF EXISTS trip_history_user_id_fkey;
ALTER TABLE public.user_equity
  DROP CONSTRAINT IF EXISTS user_equity_user_id_fkey;
ALTER TABLE public.user_roles
  DROP CONSTRAINT IF EXISTS user_roles_user_id_fkey;

ALTER TABLE public.active_trips
  ALTER COLUMN user_id TYPE TEXT USING user_id::TEXT;
ALTER TABLE public.trip_history
  ALTER COLUMN user_id TYPE TEXT USING user_id::TEXT;
ALTER TABLE public.user_equity
  ALTER COLUMN user_id TYPE TEXT USING user_id::TEXT;
ALTER TABLE public.user_roles
  ALTER COLUMN user_id TYPE TEXT USING user_id::TEXT;

CREATE OR REPLACE FUNCTION public.is_firebase_user()
RETURNS BOOLEAN
LANGUAGE SQL
STABLE
SECURITY INVOKER
SET search_path = ''
AS $$
  SELECT COALESCE(
    auth.jwt()->>'iss' = 'https://securetoken.google.com/smart-maps-fsd'
    AND auth.jwt()->>'aud' = 'smart-maps-fsd',
    FALSE
  );
$$;

CREATE OR REPLACE FUNCTION public.get_rolling_equity()
RETURNS DOUBLE PRECISION
LANGUAGE SQL
STABLE
SECURITY INVOKER
SET search_path = ''
AS $$
  SELECT COALESCE(SUM(history.equity_delta), 0)::DOUBLE PRECISION
  FROM public.trip_history AS history
  WHERE history.user_id = (SELECT auth.jwt()->>'sub')
    AND history.created_at >= NOW() - INTERVAL '30 days';
$$;

REVOKE ALL ON public.road_segments, public.active_trips, public.trip_history,
  public.user_equity, public.user_roles FROM PUBLIC, anon, authenticated;
GRANT SELECT, UPDATE (capacity) ON public.road_segments TO anon, authenticated;
GRANT SELECT ON public.trip_history, public.user_equity, public.user_roles TO anon, authenticated;
REVOKE ALL ON FUNCTION public.get_rolling_equity() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_rolling_equity() TO anon, authenticated;
REVOKE ALL ON FUNCTION public.is_firebase_user() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.is_firebase_user() TO anon, authenticated;

DROP POLICY IF EXISTS road_segments_read_authenticated ON public.road_segments;
DROP POLICY IF EXISTS road_segments_read_firebase ON public.road_segments;
CREATE POLICY road_segments_read_firebase
  ON public.road_segments
  FOR SELECT TO anon, authenticated
  USING ((SELECT public.is_firebase_user()));

DROP POLICY IF EXISTS road_segments_update_admin ON public.road_segments;
CREATE POLICY road_segments_update_admin
  ON public.road_segments
  FOR UPDATE TO anon, authenticated
  USING (
    (SELECT public.is_firebase_user())
    AND EXISTS (
      SELECT 1 FROM public.user_roles
      WHERE user_id = (SELECT auth.jwt()->>'sub') AND role = 'admin'
    )
  )
  WITH CHECK (
    (SELECT public.is_firebase_user())
    AND EXISTS (
      SELECT 1 FROM public.user_roles
      WHERE user_id = (SELECT auth.jwt()->>'sub') AND role = 'admin'
    )
  );

DROP POLICY IF EXISTS trip_history_read_own ON public.trip_history;
CREATE POLICY trip_history_read_own
  ON public.trip_history
  FOR SELECT TO anon, authenticated
  USING (
    (SELECT public.is_firebase_user())
    AND user_id = (SELECT auth.jwt()->>'sub')
  );

DROP POLICY IF EXISTS user_equity_read_own ON public.user_equity;
CREATE POLICY user_equity_read_own
  ON public.user_equity
  FOR SELECT TO anon, authenticated
  USING (
    (SELECT public.is_firebase_user())
    AND user_id = (SELECT auth.jwt()->>'sub')
  );

DROP POLICY IF EXISTS user_roles_read_own ON public.user_roles;
CREATE POLICY user_roles_read_own
  ON public.user_roles
  FOR SELECT TO anon, authenticated
  USING (
    (SELECT public.is_firebase_user())
    AND user_id = (SELECT auth.jwt()->>'sub')
  );
