import { jwtVerify } from "jose";
import { expect, it } from "vitest";
import { signUserToken } from "./user-token";

const SECRET = "test-secret-0123456789abcdef0123456789";
const SUB = "google-sub-123";
const NOW = 1700000000;
// Cross-language vector: the Python side must verify this exact string (also in user-token-vector.json).
const TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJ0eXAiOiJ1c2VyIiwiaXNzIjoic3RhdG1lc2gtd2ViIiwiYXVkIjoic3RhdG1lc2gtYXBpIiwic3ViIjoiZ29vZ2xlLXN1Yi0xMjMiLCJpYXQiOjE3MDAwMDAwMDAsImV4cCI6MTcwMDAwMDA2MH0.2n4a-VKgfTApxTXrdh5UtcFqg2QatCC1Qq4lK_KSi_Q";

it("signs the fixed cross-language vector", async () => {
  expect(await signUserToken(SUB, { STATMESH_USER_TOKEN_SECRET: SECRET }, NOW)).toBe(TOKEN);
});

it("round-trips through jwtVerify with iss, aud, typ, 60 s life", async () => {
  const t = (await signUserToken(SUB, { STATMESH_USER_TOKEN_SECRET: SECRET }, NOW))!;
  const { payload } = await jwtVerify(t, new TextEncoder().encode(SECRET), { algorithms: ["HS256"], issuer: "statmesh-web", audience: "statmesh-api", currentDate: new Date((NOW + 1) * 1000) });
  expect(payload).toMatchObject({ sub: SUB, typ: "user", iat: NOW, exp: NOW + 60 });
});

it("returns null when the secret is missing or shorter than 32 chars", async () => {
  expect(await signUserToken(SUB, {})).toBeNull();
  expect(await signUserToken(SUB, { STATMESH_USER_TOKEN_SECRET: "short" })).toBeNull();
});
