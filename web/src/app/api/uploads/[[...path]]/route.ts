import { apiFetch } from "@/lib/client";
import { sessionUserId } from "@/lib/auth";
import { isHosted, uploadsEnabled } from "@/lib/mode";
import { signUserToken } from "@/lib/user-token";

// Same-origin proxy for the Add data flow (self-host, or hosted with STATMESH_HOSTED_UPLOADS=1 and a signed-in user): /api/uploads/<path> -> API /uploads/<path>.
export const dynamic = "force-dynamic";
export const maxDuration = 60;

const SEGMENT = /^[A-Za-z0-9_.-]+$/;
type Ctx = { params: Promise<{ path?: string[] }> }; // optional catch-all: POST /uploads has no path

function sameOrigin(req: Request): boolean {
  const site = req.headers.get("sec-fetch-site");
  if (site && site !== "same-origin" && site !== "none") return false;
  const origin = req.headers.get("origin");
  if (!origin) return true; // non-browser client (curl): no ambient credentials to abuse
  try {
    return new URL(origin).host === (req.headers.get("x-forwarded-host") ?? req.headers.get("host"));
  } catch {
    return false;
  }
}

async function proxy(req: Request, ctx: Ctx) {
  if (!uploadsEnabled()) return Response.json({ detail: "Not found" }, { status: 404 });
  const { path = [] } = await ctx.params;
  if (!path.every((s) => SEGMENT.test(s) && s !== "." && s !== "..")) return Response.json({ detail: "Bad path" }, { status: 400 });
  const write = req.method !== "GET";
  // The proxy adds the API's CSRF header itself, so it must refuse cross-site writes on its own.
  if (write && !sameOrigin(req)) return Response.json({ detail: "Cross-site request refused" }, { status: 403 });
  const headers: Record<string, string> = {}; // built fresh: a client-sent x-statmesh-user is never forwarded
  if (isHosted()) {
    const sub = await sessionUserId(req);
    if (!sub) return Response.json({ detail: "Sign in to add data" }, { status: 401 });
    const allowed = process.env.STATMESH_UPLOAD_ALLOWED_SUBS?.split(",").map((x) => x.trim()).filter(Boolean);
    if (allowed?.length && !allowed.includes(sub)) return Response.json({ detail: "Uploads are not enabled for this account" }, { status: 403 });
    const token = await signUserToken(sub);
    if (!token) return Response.json({ detail: "Uploads are not configured" }, { status: 503 });
    headers["x-statmesh-user"] = token;
  }
  const type = req.headers.get("content-type");
  const len = req.headers.get("content-length");
  if (write) headers["x-statmesh-upload"] = "1";
  if (req.method === "POST") {
    if (type) headers["content-type"] = type;
    if (len) headers["content-length"] = len;
  }
  try {
    const r = await apiFetch(`/uploads${path.map((s) => `/${s}`).join("")}${new URL(req.url).search}`, {
      method: req.method,
      headers,
      ...(req.method === "POST" ? { body: req.body, duplex: "half" } : {}),
      signal: req.signal,
    } as RequestInit);
    return new Response(r.body, { status: r.status, headers: { "content-type": r.headers.get("content-type") ?? "application/json" } });
  } catch (e) {
    return Response.json({ detail: (e as Error).message }, { status: 502 });
  }
}

export const GET = proxy;
export const POST = proxy;
export const DELETE = proxy;
