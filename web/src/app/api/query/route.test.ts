import { afterEach, expect, it, vi } from "vitest";
const viewerToken = vi.fn();
vi.mock("@/lib/viewer", () => ({ viewerToken: () => viewerToken() }));
import { POST } from "./route";

afterEach(() => vi.unstubAllGlobals());

it("forwards the signed-in owner's token uncached, and no header without one", async () => {
  const f = vi.fn(async (_u: unknown, _i?: RequestInit) => new Response("{}"));
  vi.stubGlobal("fetch", f);
  const call = (sql = "SELECT * FROM observations WHERE source_id='up_x_1a2b'") =>
    POST(new Request("http://x/api/query", { method: "POST", body: JSON.stringify({ sql }) }));
  viewerToken.mockResolvedValueOnce("tok");
  await call();
  viewerToken.mockResolvedValueOnce(null);
  await call();
  const h = (i: number) => new Headers(f.mock.calls[i][1]?.headers);
  expect(h(0).get("x-statmesh-user")).toBe("tok");
  expect(f.mock.calls[0][1]?.cache).toBe("no-store");
  expect(h(1).get("x-statmesh-user")).toBeNull();
  expect(h(1).get("content-type")).toBe("application/json");
});

it("keeps public SQL on the public engine: no token unless the SQL names an upload", async () => {
  const f = vi.fn(async (_u: unknown, _i?: RequestInit) => new Response("{}"));
  vi.stubGlobal("fetch", f);
  viewerToken.mockReset().mockResolvedValue("tok");
  await POST(new Request("http://x/api/query", { method: "POST", body: '{"sql":"SELECT 1"}' }));
  expect(new Headers(f.mock.calls[0][1]?.headers).get("x-statmesh-user")).toBeNull();
  expect(viewerToken).not.toHaveBeenCalled();
});
