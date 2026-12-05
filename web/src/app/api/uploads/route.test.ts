import { afterEach, beforeEach, expect, it, vi } from "vitest";

const apiFetch = vi.fn();
const sessionUserId = vi.fn();
vi.mock("@/lib/client", () => ({ apiFetch: (...a: unknown[]) => apiFetch(...a) }));
vi.mock("@/lib/auth", () => ({ sessionUserId: (...a: unknown[]) => sessionUserId(...a) }));

import { GET, POST } from "./[[...path]]/route";

const SECRET = "test-secret-0123456789abcdef0123456789";
const ctx = { params: Promise.resolve({ path: ["list"] }) };
const req = (init: RequestInit = {}) => new Request("http://localhost/api/uploads/list", init);
const hosted = () => {
  vi.stubEnv("STATMESH_MODE", "hosted");
  vi.stubEnv("STATMESH_HOSTED_UPLOADS", "1");
  vi.stubEnv("STATMESH_USER_TOKEN_SECRET", SECRET);
};

beforeEach(() => {
  apiFetch.mockReset().mockResolvedValue(new Response("{}", { status: 200 }));
  sessionUserId.mockReset().mockResolvedValue("sub-1");
  vi.stubEnv("VERCEL", "");
  vi.stubEnv("STATMESH_UPLOAD_ALLOWED_SUBS", "");
});
afterEach(() => vi.unstubAllEnvs());

it("hosted with the flag unset: 404, API never called (as today)", async () => {
  vi.stubEnv("STATMESH_MODE", "hosted");
  expect((await GET(req(), ctx)).status).toBe(404);
  expect(apiFetch).not.toHaveBeenCalled();
});

it("self-host: no identity header, no sign-in needed", async () => {
  const r = await GET(req({ headers: { "x-statmesh-user": "evil" } }), ctx);
  expect(r.status).toBe(200);
  expect(sessionUserId).not.toHaveBeenCalled();
  expect((apiFetch.mock.calls[0][1] as { headers: Record<string, string> }).headers["x-statmesh-user"]).toBeUndefined();
});

it("hosted, signed out: 401", async () => {
  hosted();
  sessionUserId.mockResolvedValue(null);
  expect((await GET(req(), ctx)).status).toBe(401);
  expect(apiFetch).not.toHaveBeenCalled();
});

it("hosted, secret missing: 503", async () => {
  hosted();
  vi.stubEnv("STATMESH_USER_TOKEN_SECRET", "");
  expect((await GET(req(), ctx)).status).toBe(503);
});

it("hosted, signed in: sends a minted token and drops the client's x-statmesh-user", async () => {
  hosted();
  const r = await GET(req({ headers: { "x-statmesh-user": "evil" } }), ctx);
  expect(r.status).toBe(200);
  const h = (apiFetch.mock.calls[0][1] as { headers: Record<string, string> }).headers;
  expect(h["x-statmesh-user"]).not.toBe("evil");
  expect(h["x-statmesh-user"].split(".")).toHaveLength(3);
});

it("allow-list: 403 when set and sub is not listed, ok when listed", async () => {
  hosted();
  vi.stubEnv("STATMESH_UPLOAD_ALLOWED_SUBS", "other, sub-2");
  expect((await GET(req(), ctx)).status).toBe(403);
  vi.stubEnv("STATMESH_UPLOAD_ALLOWED_SUBS", "other, sub-1");
  expect((await GET(req(), ctx)).status).toBe(200);
});

it("CSRF check kept: cross-site POST is 403 before identity is read", async () => {
  hosted();
  const r = await POST(req({ method: "POST", headers: { origin: "http://evil.example" } }), ctx);
  expect(r.status).toBe(403);
  expect(sessionUserId).not.toHaveBeenCalled();
});
