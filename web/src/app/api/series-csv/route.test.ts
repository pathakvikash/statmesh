import { afterEach, beforeEach, expect, it, vi } from "vitest";
const viewerToken = vi.fn();
vi.mock("@/lib/viewer", () => ({ viewerToken: () => viewerToken() }));
import { GET } from "./route";

afterEach(() => vi.unstubAllGlobals());
beforeEach(() => viewerToken.mockReset().mockResolvedValue("tok"));
const call = (id: string) => GET(new Request(`http://x/api/series-csv?id=${encodeURIComponent(id)}`));

it("streams the API body through with a sanitised filename and attribution", async () => {
  const fetchMock = vi.fn(async (_u: unknown) => new Response("a,b\r\n1,2\r\n", { headers: { "x-statmesh-attribution": "Open Org" } }));
  vi.stubGlobal("fetch", fetchMock);
  const r = await call("open:D:UNEMP/x y");
  expect(String(fetchMock.mock.calls[0][0])).toContain("/series/open%3AD%3AUNEMP/x%20y/observations.csv");
  expect(r.headers.get("content-disposition")).toBe('attachment; filename="open_D_UNEMP_x_y.csv"');
  expect(r.headers.get("x-statmesh-attribution")).toBe("Open Org");
  expect(await r.text()).toBe("a,b\r\n1,2\r\n");
});

it("maps API errors", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ status: "forbidden" }), { status: 403 })));
  expect((await call("closed:D:X")).status).toBe(403);
  expect((await call("")).status).toBe(400);
});

it("forwards x-statmesh-user only for up_ ids", async () => {
  const fetchMock = vi.fn(async (_u: unknown, _i?: RequestInit) => new Response("a\r\n"));
  vi.stubGlobal("fetch", fetchMock);
  await call("up_abc:D:X");
  await call("open:D:X");
  const hdr = (i: number) => new Headers(fetchMock.mock.calls[i][1]?.headers).get("x-statmesh-user");
  expect(hdr(0)).toBe("tok");
  expect(fetchMock.mock.calls[0][1]?.cache).toBe("no-store");
  expect(hdr(1)).toBeNull();
  expect(viewerToken).toHaveBeenCalledTimes(1);
});
