import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { jwtVerify } from "jose";

const getUser = vi.fn();
vi.mock("./auth", () => ({ getUser: () => getUser() }));
import { viewerToken } from "./viewer";

const SECRET = "test-secret-0123456789abcdef0123456789";
beforeEach(() => {
  getUser.mockReset().mockResolvedValue({ id: "sub-1" });
  vi.stubEnv("VERCEL", "");
  vi.stubEnv("STATMESH_MODE", "hosted");
  vi.stubEnv("STATMESH_HOSTED_UPLOADS", "1");
  vi.stubEnv("STATMESH_USER_TOKEN_SECRET", SECRET);
  vi.stubEnv("STATMESH_UPLOAD_ALLOWED_SUBS", "");
});
afterEach(() => vi.unstubAllEnvs());

it("signed in, hosted, flag on: a token for the user", async () => {
  const t = await viewerToken();
  expect((await jwtVerify(t!, new TextEncoder().encode(SECRET))).payload.sub).toBe("sub-1");
});
it("allow-list hit passes, miss is null", async () => {
  vi.stubEnv("STATMESH_UPLOAD_ALLOWED_SUBS", "a, sub-1");
  expect(await viewerToken()).not.toBeNull();
  vi.stubEnv("STATMESH_UPLOAD_ALLOWED_SUBS", "other");
  expect(await viewerToken()).toBeNull();
});
it("null when flag off, self-host (never reads the session), signed out, or secret missing", async () => {
  vi.stubEnv("STATMESH_HOSTED_UPLOADS", "");
  expect(await viewerToken()).toBeNull();
  vi.stubEnv("STATMESH_HOSTED_UPLOADS", "1");
  vi.stubEnv("STATMESH_MODE", "");
  getUser.mockClear();
  expect(await viewerToken()).toBeNull();
  expect(getUser).not.toHaveBeenCalled();
  vi.stubEnv("STATMESH_MODE", "hosted");
  getUser.mockResolvedValue(null);
  expect(await viewerToken()).toBeNull();
  getUser.mockResolvedValue({ id: "sub-1" });
  vi.stubEnv("STATMESH_USER_TOKEN_SECRET", "");
  expect(await viewerToken()).toBeNull();
});
