import { afterEach, expect, it, vi } from "vitest";
import { isHosted, uploadsEnabled } from "./mode";

afterEach(() => vi.unstubAllEnvs());

it("treats an unset or empty STATMESH_MODE on Vercel as hosted; any other value wins", () => {
  vi.stubEnv("VERCEL", "1");
  vi.stubEnv("STATMESH_MODE", "");
  expect(isHosted()).toBe(true);
  vi.stubEnv("STATMESH_MODE", "hostd");
  expect(isHosted()).toBe(false);
  vi.stubEnv("STATMESH_MODE", "hosted");
  expect(isHosted()).toBe(true);
});

it("is not hosted off Vercel unless STATMESH_MODE=hosted", () => {
  vi.stubEnv("VERCEL", "");
  vi.stubEnv("STATMESH_MODE", "");
  expect(isHosted()).toBe(false);
});

it("uploadsEnabled: self-host always; hosted only with STATMESH_HOSTED_UPLOADS=1", () => {
  const cases: [string, string, boolean][] = [["", "", true], ["hosted", "", false], ["hosted", "0", false], ["hosted", "1", true]];
  for (const [mode, flag, want] of cases) {
    vi.stubEnv("VERCEL", "");
    vi.stubEnv("STATMESH_MODE", mode);
    vi.stubEnv("STATMESH_HOSTED_UPLOADS", flag);
    expect(uploadsEnabled()).toBe(want);
  }
});
