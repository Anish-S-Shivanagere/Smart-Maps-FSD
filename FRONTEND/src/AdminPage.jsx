import React, { useEffect, useState } from "react";
import { updateRoadCapacity } from "./api.js";
import { supabase } from "./supabase.js";
import { observeAuthState, signInWithEmail, signOut } from "./auth.js";

const PAGE_SIZE = 50;

export default function AdminPage() {
  const [user, setUser] = useState(null);
  const [access, setAccess] = useState("checking");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [authError, setAuthError] = useState("");
  const [roads, setRoads] = useState([]);
  const [drafts, setDrafts] = useState({});
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(0);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    return observeAuthState(setUser);
  }, []);

  useEffect(() => {
    let current = true;
    if (!user) {
      setAccess("signed-out");
      setRoads([]);
      return () => { current = false; };
    }

    setAccess("checking");
    supabase
      .from("user_roles")
      .select("role")
      .eq("user_id", user.id)
      .maybeSingle()
      .then(({ data, error }) => {
        if (!current) return;
        setAccess(error ? "error" : data?.role === "admin" ? "admin" : "denied");
      });

    return () => { current = false; };
  }, [user?.id]);

  useEffect(() => {
    if (access !== "admin") return undefined;
    let current = true;
    const loadRoads = async () => {
      setLoading(true);
      setNotice("");
      let query = supabase
        .from("road_segments")
        .select("id,name,highway,capacity,active_vehicles", { count: "exact" })
        .order("id", { ascending: true })
        .range(page * PAGE_SIZE, (page + 1) * PAGE_SIZE - 1);
      if (search.trim()) query = query.ilike("name", `%${search.trim()}%`);
      const { data, error } = await query;
      if (!current) return;
      if (error) {
        setNotice(error.message || "Could not load road segments.");
      } else {
        setRoads(data || []);
        setDrafts(Object.fromEntries((data || []).map(road => [road.id, String(road.capacity)])));
      }
      setLoading(false);
    };
    void loadRoads();
    return () => { current = false; };
  }, [access, page, search]);

  async function handleSignIn(event) {
    event.preventDefault();
    setAuthError("");
    try {
      await signInWithEmail(email, password);
    } catch (error) {
      setAuthError(error.message || "Could not sign in.");
    }
  }

  async function handleSignOut() {
    try {
      await signOut();
    } catch (error) {
      setNotice(error.message || "Could not sign out.");
    }
  }

  async function saveCapacity(road) {
    const capacity = Number(drafts[road.id]);
    if (!Number.isInteger(capacity) || capacity < 1 || capacity > 100000) {
      setNotice("Capacity must be a whole number from 1 to 100,000.");
      return;
    }

    setNotice("");
    let updated;
    try {
      updated = await updateRoadCapacity(road.id, capacity);
    } catch (error) {
      setNotice(error.message || "Capacity update was rejected.");
      return;
    }
    setRoads(current => current.map(item => item.id === updated.id ? { ...item, capacity: updated.capacity } : item));
    setDrafts(current => ({ ...current, [road.id]: String(updated.capacity) }));
    setNotice(`Capacity updated for segment ${road.id}.`);
  }

  return (
    <main className="admin-page">
      <header className="admin-header">
        <a href="/" className="brand"><span className="dot" />Traffic Cop</a>
        {user && <button className="btn small" onClick={handleSignOut}>Sign out</button>}
      </header>

      {access === "signed-out" && (
        <form className="admin-card auth-card" onSubmit={handleSignIn}>
          <p className="eyebrow">Restricted area</p>
          <h1>Admin sign in</h1>
          <p className="muted">Sign in with an account that has the admin role.</p>
          <label>Email<input type="email" autoComplete="username" value={email} onChange={event => setEmail(event.target.value)} required /></label>
          <label>Password<input type="password" autoComplete="current-password" value={password} onChange={event => setPassword(event.target.value)} required /></label>
          {authError && <p className="error" role="alert">{authError}</p>}
          <button className="btn primary" type="submit">Sign in</button>
        </form>
      )}

      {access === "checking" && <p className="admin-card">Checking admin access…</p>}
      {access === "denied" && <section className="admin-card"><h1>Admin access required</h1><p className="muted">This Firebase account is not authorized to change road capacity.</p></section>}
      {access === "error" && <section className="admin-card"><h1>Could not verify access</h1><p className="error">Check the Supabase Firebase integration and database migration.</p></section>}

      {access === "admin" && (
        <section className="admin-card admin-content">
          <div className="admin-title-row">
            <div>
              <p className="eyebrow">Road network controls</p>
              <h1>Manage road capacity</h1>
              <p className="muted">Capacity changes affect routing costs and the live congestion colors.</p>
            </div>
            <a className="btn" href="/">Back to map</a>
          </div>
          <label className="admin-search">Search by road name
            <input value={search} onChange={event => { setSearch(event.target.value); setPage(0); }} placeholder="Search road segments" />
          </label>
          {notice && <p className="admin-notice" role="status">{notice}</p>}
          <div className="admin-table-wrap">
            <table className="admin-table">
              <thead><tr><th>Segment</th><th>Road</th><th>Type</th><th>Active vehicles</th><th>Capacity</th><th /></tr></thead>
              <tbody>
                {roads.map(road => (
                  <tr key={road.id}>
                    <td>{road.id}</td>
                    <td>{road.name || "Unnamed road"}</td>
                    <td>{road.highway || "—"}</td>
                    <td>{road.active_vehicles}</td>
                    <td><input aria-label={`Capacity for segment ${road.id}`} type="number" min="1" max="100000" step="1" value={drafts[road.id] ?? road.capacity} onChange={event => setDrafts(current => ({ ...current, [road.id]: event.target.value }))} /></td>
                    <td><button className="btn small" onClick={() => saveCapacity(road)}>Save</button></td>
                  </tr>
                ))}
                {!loading && roads.length === 0 && <tr><td colSpan="6" className="muted">No road segments found.</td></tr>}
              </tbody>
            </table>
          </div>
          {loading && <p className="muted">Loading roads…</p>}
          <div className="admin-pagination">
            <button className="btn small" disabled={page === 0 || loading} onClick={() => setPage(value => Math.max(0, value - 1))}>Previous</button>
            <span className="muted">Page {page + 1}</span>
            <button className="btn small" disabled={roads.length < PAGE_SIZE || loading} onClick={() => setPage(value => value + 1)}>Next</button>
          </div>
        </section>
      )}
    </main>
  );
}
