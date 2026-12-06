ALTER TABLE public.trip_history
  ADD COLUMN IF NOT EXISTS route_rank INTEGER NOT NULL DEFAULT 1
  CHECK (route_rank BETWEEN 1 AND 3);

CREATE TABLE IF NOT EXISTS public.route_quotes (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT NOT NULL,
  active_trip_id UUID,
  start_lon DOUBLE PRECISION NOT NULL,
  start_lat DOUBLE PRECISION NOT NULL,
  end_lon DOUBLE PRECISION NOT NULL,
  end_lat DOUBLE PRECISION NOT NULL,
  from_address TEXT NOT NULL DEFAULT '',
  to_address TEXT NOT NULL DEFAULT '',
  route_options JSONB NOT NULL,
  recommended_index INTEGER NOT NULL CHECK (recommended_index BETWEEN 0 AND 2),
  equity_score DOUBLE PRECISION NOT NULL DEFAULT 0,
  fastest_eta_seconds DOUBLE PRECISION NOT NULL CHECK (fastest_eta_seconds >= 0),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS route_quotes_user_created_idx
  ON public.route_quotes (user_id, created_at DESC);

REVOKE ALL ON public.route_quotes FROM PUBLIC, anon, authenticated;
