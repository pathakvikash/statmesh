// Server-side client: only call from server components and route handlers.
// STATMESH_API_URL is read at runtime, so the browser never talks to the API.
import { unstable_cache } from "next/cache";
import type { components } from "./api-types";
import { webEnv } from "./env";

type S = components["schemas"];
export type SearchResult = S["SearchResult"];
export type SeriesHit = S["SeriesHit"] & { topics?: string[] }; // topics: newer API only
export type SeriesDetail = S["SeriesDetail"];
// GET /series/{id}/related is newer than the generated OpenAPI types: mirrors RelatedHit/RelatedResult in api_models.py by hand.
export type RelatedHit = SeriesHit & { reason: string };
export type RelatedResult = { series_id: string; hits: RelatedHit[]; citation: S["Citation"] };
// Not in the OpenAPI schema (the route returns a bare JSONResponse), so PLAN.md 4.11 by hand.
export type ObservationsResult = {
  series_id: string;
  status: "ok" | "rate_limited" | "not_found" | "forbidden";
  columns: string[];
  rows: unknown[][];
  truncated: boolean; // more rows follow at next_offset
  partial?: boolean; // the dataset is partial: a row cap cut its ingest or on-demand fetch
  retry_after?: number | null;
  warning?: string | null; // why the rows are empty or partial, verbatim from the API
  citations: S["Citation"][];
};
export type SqlResult = S["SqlResult"];
// GET /sources has no response_model in the API's OpenAPI schema, so this is PLAN.md 4.11 by hand.
export type SourceStatus = {
  id: string;
  name: string;
  kind: string;
  auth: string;
  key_configured: boolean;
  enabled: boolean;
  redistribute: string;
  datasets: number;
  series: number;
  last_ingested_at: string | null;
  stale_datasets: number;
  topics?: string[]; // newer API only
  description?: string;
};

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

const base = () => (process.env.STATMESH_API_URL ?? "http://localhost:8000").replace(/\/$/, "");

// Idempotent catalogue reads the API serves with `public, max-age=300`; everything else stays uncached.
const READ_TTL = 300;

/** True for GET reads of catalogue metadata the API serves as cacheable (never observations, never POST). */
export function isCacheablePath(path: string, method?: string): boolean {
  if (method && method.toUpperCase() !== "GET") return false;
  const p = path.split("?")[0];
  return /^\/(search|sources|geos|graph|schema)$/.test(p) || (/^\/series\//.test(p) && !p.includes("/observations"));
}
/**
 * Run `run` through `cached`; if the cache itself fails after `run` produced a value (dev throws on items over 2 MB),
 * return that value instead of calling the API again. A failure of `run` has no value yet, so it still throws.
 */
export async function withCacheFallback<T>(run: () => Promise<T>, cached: (fn: () => Promise<T>) => Promise<T>): Promise<T> {
  let got: { v: T } | undefined;
  try {
    return await cached(async () => (got = { v: await run() }).v);
  } catch (e) {
    if (got) return got.v;
    throw e;
  }
}
/** unstable_cache key for one SQL text: the exact text, so equal queries share one entry. */
export const sqlCacheKey = (text: string) => ["sql", text];

/** Fetch options for a path: GET reads of catalogue metadata are cached 5 min; POST, probes, observations stay no-store. */
export function cacheInit(path: string, init?: RequestInit): RequestInit {
  // A local API sends no-store because data changes on ingest: only hosted deployments may revalidate.
  if (!webEnv().webCache) return { cache: "no-store" };
  return isCacheablePath(path, init?.method) ? { next: { revalidate: READ_TTL } } : { cache: "no-store" };
}

/**
 * With a viewer token the response is private to that user: send it as `x-statmesh-user` and never cache
 * (no cacheInit, so no Next data cache entry; callers also skip unstable_cache).
 */
export async function apiFetch(path: string, init?: RequestInit, viewerToken?: string | null): Promise<Response> {
  try {
    if (viewerToken) {
      const headers = new Headers(init?.headers);
      headers.set("x-statmesh-user", viewerToken);
      return await fetch(base() + path, { ...init, headers, cache: "no-store" });
    }
    return await fetch(base() + path, { ...cacheInit(path, init), ...init });
  } catch {
    throw new ApiError(502, `Cannot reach the statmesh API at ${base()}`);
  }
}

async function json<T>(path: string, init?: RequestInit, viewer?: string | null): Promise<T> {
  const r = await apiFetch(path, init, viewer);
  if (!r.ok) {
    const body = await r.json().catch(() => ({}));
    throw new ApiError(r.status, body.detail ?? r.statusText);
  }
  return r.json();
}

const qs = (o: Record<string, string | string[] | undefined>) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) for (const x of Array.isArray(v) ? v : [v]) if (x) p.append(k, x);
  return p.size ? `?${p}` : "";
};
const idPath = (id: string) => id.split("/").map(encodeURIComponent).join("/");

export const search = (o: {
  q: string; geo?: string; freq?: string; source?: string | string[]; topic?: string[]; start_year?: string; end_year?: string;
  updated_since?: string; redistribute?: string;
}, viewer?: string | null) =>
  json<SearchResult>(`/search${qs({ ...o, limit: "25" })}`, undefined, viewer);
export const describe = (id: string, viewer?: string | null) => json<SeriesDetail>(`/series/${idPath(id)}`, undefined, viewer);
export const relatedSeries = (id: string, o: { geo?: string; limit?: number } = {}) =>
  json<RelatedResult>(`/series/${idPath(id)}/related${qs({ geo: o.geo, limit: o.limit === undefined ? undefined : String(o.limit) })}`);
export const sources = (o: { q?: string; kind?: string; topic?: string[]; redistribute?: string; auth?: string; status?: string } = {}) =>
  json<SourceStatus[]>(`/sources${qs(o)}`);
const sqlLive = (text: string, viewer?: string | null) =>
  json<SqlResult>("/query", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ sql: text }) }, viewer);
/**
 * Read-only SQL (one SELECT). Only build the text with sqlLiteral/sqlList from ./sql.
 * Server-built queries only (no user input, no keys): cached 5 min when webCache is on. Failures throw, so are never cached.
 * The SQL workbench goes through /api/query (apiFetch), not here, so a user's Run stays live.
 */
export const sql = (text: string, viewer?: string | null): Promise<SqlResult> =>
  viewer ? sqlLive(text, viewer) // private result: never enters the shared SQL cache (its key is the SQL text only)
  : webEnv().webCache
    ? withCacheFallback(() => sqlLive(text), (fn) => unstable_cache(fn, sqlCacheKey(text), { revalidate: READ_TTL })())
    : sqlLive(text);

/** 404/403/429 still carry an ObservationsResult body, so read it whatever the status. */
export async function observations(id: string, o: { start?: string; end?: string; geo?: string; limit?: number; signal?: AbortSignal; viewer?: string | null } = {}) {
  const { signal, limit, viewer, ...q } = o;
  const r = await apiFetch(`/series/${idPath(id)}/observations${qs({ ...q, limit: limit === undefined ? undefined : String(limit) })}`, { signal }, viewer);
  const body = await r.json().catch(() => ({}));
  if (body && typeof body.status === "string") return body as ObservationsResult;
  throw new ApiError(r.status, body.detail ?? r.statusText);
}

/** What one live fetch of a series returned. `error`: the API did not answer (or the wait timed out). */
export type LiveOutcome = {
  series_id: string;
  status: ObservationsResult["status"] | "error";
  loaded: boolean; // rows came back after the fetch
  warning: string | null;
  retry_after: number | null;
  source: string | null; // source name for "Loaded live from ..."
  retrieved: string | null; // retrieved_at of the rows
};

const LIVE_TTL_MS = 60_000;
const liveMemo = new Map<string, { at: number; out: LiveOutcome }>();

/**
 * Asks the API for one observation so an on-demand dataset fetches its rows now (a 3-part key fetches every geo).
 * Memoised per series for 60 s, so a refresh does not refetch an empty result in a loop. Errors are not memoised.
 */
export async function triggerLive(id: string, timeoutMs = 20_000): Promise<LiveOutcome> {
  const hit = liveMemo.get(id);
  if (hit && Date.now() - hit.at < LIVE_TTL_MS) return hit.out;
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  let out: LiveOutcome;
  try {
    const r = await observations(id, { limit: 1, signal: ctl.signal });
    const c = r.citations?.[0];
    out = {
      series_id: id, status: r.status, loaded: r.status === "ok" && (r.rows?.length ?? 0) > 0,
      warning: r.warning ?? null, retry_after: r.retry_after ?? null,
      source: c?.source_name ?? null, retrieved: c?.retrieved_at ?? null,
    };
  } catch {
    out = { series_id: id, status: "error", loaded: false, warning: null, retry_after: null, source: null, retrieved: null };
  } finally {
    clearTimeout(timer);
  }
  if (out.status !== "error") liveMemo.set(id, { at: Date.now(), out });
  return out;
}

// GET /graph is newer than the generated OpenAPI types: the raw body is validated in graph-data.ts.
export const graph = (expand?: string) => json<unknown>(`/graph${qs({ expand })}`);
