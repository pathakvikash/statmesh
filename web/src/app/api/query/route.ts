import { apiFetch } from "@/lib/client";
import { viewerToken } from "@/lib/viewer";

// Same-origin proxy so the SQL console (browser) never calls the API directly.
export async function POST(req: Request) {
  try {
    const body = await req.text();
    // A token switches the API to the owner's engine, which sees only their uploads (no public data),
    // so send it only when the SQL names an upload source. POST is never cached.
    const tok = /\bup_[a-z0-9_]+/i.test(body) ? await viewerToken() : null;
    const r = await apiFetch("/query", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body,
    }, tok);
    return new Response(await r.text(), { status: r.status, headers: { "content-type": "application/json" } });
  } catch (e) {
    return Response.json({ detail: (e as Error).message }, { status: 502 });
  }
}
