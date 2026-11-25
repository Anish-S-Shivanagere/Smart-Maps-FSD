CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA extensions;

CREATE TABLE IF NOT EXISTS public.road_segments (
  id BIGSERIAL PRIMARY KEY,
  osm_id BIGINT,
  u BIGINT NOT NULL,
  v BIGINT NOT NULL,
  name TEXT,
  highway TEXT,
  length_m DOUBLE PRECISION NOT NULL CHECK (length_m > 0),
  base_time_sec DOUBLE PRECISION NOT NULL CHECK (base_time_sec >= 0),
  capacity INTEGER NOT NULL DEFAULT 20 CHECK (capacity > 0),
  active_vehicles INTEGER NOT NULL DEFAULT 0 CHECK (active_vehicles >= 0),
  geom geometry(LineString, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS road_segments_geom_gix
  ON public.road_segments USING GIST (geom);
CREATE INDEX IF NOT EXISTS road_segments_uv_idx
  ON public.road_segments (u, v);
CREATE INDEX IF NOT EXISTS road_segments_highway_idx
  ON public.road_segments (highway);

CREATE TABLE IF NOT EXISTS public.active_trips (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  segment_ids BIGINT[] NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CHECK (cardinality(segment_ids) > 0)
);
CREATE INDEX IF NOT EXISTS active_trips_expires_at_idx
  ON public.active_trips (expires_at);

CREATE TABLE IF NOT EXISTS public.trip_history (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  start_lon DOUBLE PRECISION NOT NULL,
  start_lat DOUBLE PRECISION NOT NULL,
  end_lon DOUBLE PRECISION NOT NULL,
  end_lat DOUBLE PRECISION NOT NULL,
  from_address TEXT NOT NULL DEFAULT '',
  to_address TEXT NOT NULL DEFAULT '',
  segment_ids BIGINT[] NOT NULL,
  distance_m DOUBLE PRECISION NOT NULL CHECK (distance_m >= 0),
  eta_seconds DOUBLE PRECISION NOT NULL CHECK (eta_seconds >= 0),
  fastest_eta_seconds DOUBLE PRECISION NOT NULL CHECK (fastest_eta_seconds >= 0),
  equity_delta DOUBLE PRECISION NOT NULL DEFAULT 0,
  reason TEXT NOT NULL,
  message TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS trip_history_user_created_idx
  ON public.trip_history (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.user_equity (
  user_id UUID PRIMARY KEY REFERENCES auth.users (id) ON DELETE CASCADE,
  rolling_score DOUBLE PRECISION NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Admin accounts are added by a database owner; users cannot grant themselves access.
CREATE TABLE IF NOT EXISTS public.user_roles (
  user_id UUID PRIMARY KEY REFERENCES auth.users (id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'admin' CHECK (role = 'admin'),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Return a true rolling 30-day total, including when a user has not requested
-- a new route recently enough to refresh the cached user_equity row.
CREATE OR REPLACE FUNCTION public.get_rolling_equity()
RETURNS DOUBLE PRECISION
LANGUAGE SQL
STABLE
SECURITY INVOKER
SET search_path = ''
AS $$
  SELECT COALESCE(SUM(history.equity_delta), 0)::DOUBLE PRECISION
  FROM public.trip_history AS history
  WHERE history.user_id = (SELECT auth.uid())
    AND history.created_at >= NOW() - INTERVAL '30 days';
$$;

ALTER TABLE public.road_segments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.active_trips ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.trip_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.user_equity ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.user_roles ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON public.road_segments, public.active_trips, public.trip_history,
  public.user_equity, public.user_roles FROM PUBLIC, anon, authenticated;
GRANT SELECT, UPDATE (capacity) ON public.road_segments TO authenticated;
GRANT SELECT ON public.trip_history, public.user_equity, public.user_roles TO authenticated;
REVOKE ALL ON FUNCTION public.get_rolling_equity() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.get_rolling_equity() TO authenticated;

DROP POLICY IF EXISTS road_segments_read_authenticated ON public.road_segments;
CREATE POLICY road_segments_read_authenticated
  ON public.road_segments
  FOR SELECT TO authenticated
  USING (auth.uid() IS NOT NULL);

DROP POLICY IF EXISTS road_segments_update_admin ON public.road_segments;
CREATE POLICY road_segments_update_admin
  ON public.road_segments
  FOR UPDATE TO authenticated
  USING (
    EXISTS (
      SELECT 1 FROM public.user_roles
      WHERE user_id = (SELECT auth.uid()) AND role = 'admin'
    )
  )
  WITH CHECK (
    EXISTS (
      SELECT 1 FROM public.user_roles
      WHERE user_id = (SELECT auth.uid()) AND role = 'admin'
    )
  );

DROP POLICY IF EXISTS trip_history_read_own ON public.trip_history;
CREATE POLICY trip_history_read_own
  ON public.trip_history
  FOR SELECT TO authenticated
  USING (user_id = (SELECT auth.uid()));

DROP POLICY IF EXISTS user_equity_read_own ON public.user_equity;
CREATE POLICY user_equity_read_own
  ON public.user_equity
  FOR SELECT TO authenticated
  USING (user_id = (SELECT auth.uid()));

DROP POLICY IF EXISTS user_roles_read_own ON public.user_roles;
CREATE POLICY user_roles_read_own
  ON public.user_roles
  FOR SELECT TO authenticated
  USING (user_id = (SELECT auth.uid()));

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_publication_tables
    WHERE pubname = 'supabase_realtime'
      AND schemaname = 'public'
      AND tablename = 'road_segments'
  ) THEN
    EXECUTE 'ALTER PUBLICATION supabase_realtime ADD TABLE public.road_segments';
  END IF;
END
$$;
