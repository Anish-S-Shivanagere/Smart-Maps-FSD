# Supabase setup

## Apply the schema

In Supabase SQL Editor, run all migrations in filename order:

1. `20261125120000_backend_routing_and_access.sql` creates the PostGIS road, trip, history, equity, and role tables.
2. `20261125123000_firebase_auth.sql` configures Firebase UID storage and Firebase-aware Row Level Security policies.
3. `20261201090000_add_tomtom_traffic.sql` adds separate TomTom and user vehicle counts plus speed and sync metadata.
4. `20261202110000_equity_routed_navigation.sql` adds route ranks and stores assigned routes until navigation ends.
5. `20261206150000_load_balancing_history_retention.sql` adds the route load-balancing score ledger; the current routing policy diverts at a 35% average load threshold. It also floors rolling scores at zero and retains ten trip details per user.
6. `20261207100000_equity_zero_floor.sql` normalizes the rolling ledger so losses below zero do not suppress later positive route rewards.

The anon key cannot run schema changes. Apply these migrations from the SQL Editor or another database-owner connection.

## Connect Firebase Auth

In the Supabase dashboard, open Authentication > Third-Party Auth and add the Firebase project ID `smart-maps-fsd`. Firebase users access Supabase with their Firebase ID token. The RLS policies validate the Firebase issuer, audience, and UID.

The Firebase migration converts existing Supabase Auth UUIDs to text without changing their values. Those old rows remain associated with the old UUID strings; new Firebase accounts use Firebase UIDs, so migrate old user rows explicitly if you need to preserve existing trip history.

## Grant the first admin

Create an account through the app, copy its Firebase UID from Firebase Console > Authentication > Users, then run this in SQL Editor with that UID:

```sql
INSERT INTO public.user_roles (user_id, role)
VALUES ('FIREBASE_UID', 'admin')
ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role;
```

No admin password is stored in frontend code. Firebase Authentication protects `/admin`, and the database checks the Firebase UID's admin row before accepting capacity updates.

## Environment variables

`FRONTEND/.env.local` contains Firebase web configuration, the Supabase URL, and Supabase anon key; it is ignored by Git. `BACKEND/.env` contains `FIREBASE_PROJECT_ID`, `SUPABASE_DB_URL`, and the private `TOMTOM_API_KEY`. Keep the database password and TomTom key out of frontend files and source control.
