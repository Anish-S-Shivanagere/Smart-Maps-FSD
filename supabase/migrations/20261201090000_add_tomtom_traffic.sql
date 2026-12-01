-- Keep TomTom's sampled traffic baseline separate from app-assigned trips.
ALTER TABLE public.road_segments
  ADD COLUMN IF NOT EXISTS tomtom_vehicles INTEGER NOT NULL DEFAULT 0 CHECK (tomtom_vehicles >= 0),
  ADD COLUMN IF NOT EXISTS user_vehicles INTEGER NOT NULL DEFAULT 0 CHECK (user_vehicles >= 0),
  ADD COLUMN IF NOT EXISTS tomtom_congestion_ratio DOUBLE PRECISION
    CHECK (tomtom_congestion_ratio IS NULL OR tomtom_congestion_ratio BETWEEN 0 AND 1.25),
  ADD COLUMN IF NOT EXISTS tomtom_current_speed DOUBLE PRECISION,
  ADD COLUMN IF NOT EXISTS tomtom_free_flow_speed DOUBLE PRECISION,
  ADD COLUMN IF NOT EXISTS tomtom_confidence DOUBLE PRECISION,
  ADD COLUMN IF NOT EXISTS last_tomtom_sync TIMESTAMPTZ;

-- Preserve currently active trips as user traffic when upgrading from the
-- earlier single active_vehicles counter. This remains safe to rerun.
UPDATE public.road_segments
SET user_vehicles = active_vehicles
WHERE user_vehicles = 0
  AND tomtom_vehicles = 0
  AND last_tomtom_sync IS NULL
  AND active_vehicles > 0;

UPDATE public.road_segments
SET active_vehicles = tomtom_vehicles + user_vehicles
WHERE active_vehicles <> tomtom_vehicles + user_vehicles;

CREATE INDEX IF NOT EXISTS road_segments_last_tomtom_sync_idx
  ON public.road_segments (last_tomtom_sync)
  WHERE last_tomtom_sync IS NOT NULL;
