# Supabase setup

## Apply the schema

Run [`20261125120000_backend_routing_and_access.sql`](migrations/20261125120000_backend_routing_and_access.sql) followed by [`20261125123000_firebase_auth.sql`](migrations/20261125123000_firebase_auth.sql) in the Supabase SQL Editor. The first migration creates the PostGIS tables and realtime publication. The second updates user IDs and applies Firebase-aware per-user and admin Row Level Security policies.

The anon key cannot run schema changes. The migration must be run from the SQL Editor or another database-owner connection.

## Grant the first admin

Create an account through the app, copy its Firebase UID from Firebase Console > Authentication > Users, then run this in the SQL Editor with that UID:

```sql
INSERT INTO public.user_roles (user_id, role)
VALUES ('FIREBASE_UID', 'admin')
ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role;
```

No admin password is stored in frontend code. Firebase Authentication protects the `/admin` page, and RLS checks the Firebase UID's admin row before any capacity update is accepted.

## Connect Firebase Auth

In the Supabase dashboard, open Authentication > Third-Party Auth and add the Firebase project ID `smart-maps-fsd`. Firebase users access Supabase with their Firebase ID token. The RLS policies check the token's Firebase issuer, audience, and UID, so unauthenticated requests cannot read user or road data.

The second migration converts existing Supabase Auth UUIDs to text without changing their values. Those old rows remain associated with the old UUID strings; new Firebase accounts use Firebase UIDs, so migrate old user rows explicitly if you need to preserve existing trip history.

## Environment variables

`FRONTEND/.env.local` contains the Firebase web config, Supabase URL, and Supabase anon key; it is ignored by Git. `BACKEND/.env` contains `FIREBASE_PROJECT_ID` and `SUPABASE_DB_URL`. The backend connection URL must use a database password and stay server-side. Do not put a Supabase secret or service-role key in the frontend.
