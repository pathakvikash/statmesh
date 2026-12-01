// Orrery SSO handoff: a 60 s, single-use HS256 or ES256 token (purpose "sso").
// StatMesh browsing is anonymous, so a valid handoff only redirects to a same-origin path; there is
// no session to create. (Google sign-in stays optional and separate.)
import { decodeProtectedHeader, importJWK, jwtVerify, type JWK, type JWTPayload } from "jose";
import { safeCallbackUrl } from "./auth-core";

const seen = new Map<string, number>(); // jti -> exp (s). ponytail: per-instance memory; a replay across serverless instances within 60 s is not caught. Use a shared store if that matters.
const jwksCache = new Map<string, { expiresAt: number; keys: JWK[] }>();
const jwksRequests = new Map<string, Promise<JWK[]>>();
const unknownKidRefreshAt = new Map<string, number>();

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

async function loadJwks(url: string): Promise<JWK[]> {
  const pending = jwksRequests.get(url);
  if (pending) return pending;
  const request = (async () => {
    const response = await fetch(url, { cache: "no-store" });
    if (!response.ok) throw new Error(`JWKS request failed: ${response.status}`);
    const body: unknown = await response.json();
    if (!isRecord(body) || !Array.isArray(body.keys) || !body.keys.every(isRecord)) {
      throw new Error("Invalid JWKS response");
    }
    const keys = body.keys as JWK[];
    jwksCache.set(url, { expiresAt: Date.now() + 600_000, keys });
    return keys;
  })();
  jwksRequests.set(url, request);
  try {
    return await request;
  } finally {
    if (jwksRequests.get(url) === request) jwksRequests.delete(url);
  }
}

async function signingJwk(url: string, kid: string): Promise<JWK> {
  const cached = jwksCache.get(url);
  if (cached && cached.expiresAt > Date.now()) {
    const found = cached.keys.find((key) => key.kid === kid);
    if (found) return found;
    if (!jwksRequests.has(url)) {
      const last = unknownKidRefreshAt.get(url);
      if (last !== undefined && Date.now() - last < 60_000) throw new Error("Unknown key id");
      unknownKidRefreshAt.set(url, Date.now());
    }
  }
  const keys = await loadJwks(url);
  const found = keys.find((key) => key.kid === kid);
  if (!found) throw new Error("Unknown key id");
  return found;
}

export async function verifyHandoff(token: string | null, env: Record<string, string | undefined> = process.env, now = Date.now()): Promise<boolean> {
  const secret = env.ORRERY_APP_SECRET;
  if (!token) return false;
  try {
    let payload: JWTPayload;
    if (secret) {
      ({ payload } = await jwtVerify(token, new TextEncoder().encode(secret), {
        algorithms: ["HS256"],
        issuer: env.ORRERY_ISSUER || "orrery",
        audience: env.ORRERY_APP_ID || "statmesh",
        clockTolerance: 30,
        currentDate: new Date(now),
      }));
    } else {
      const orreryUrl = env.ORRERY_URL || "https://dev-chat-beta.vercel.app";
      const origin = new URL(orreryUrl).origin;
      const jwksUrl = env.ORRERY_JWKS_URL || `${orreryUrl.replace(/\/+$/, "")}/.well-known/jwks.json`;
      const header = decodeProtectedHeader(token);
      if (header.alg !== "ES256" || typeof header.kid !== "string" || !header.kid) return false;
      const jwk = await signingJwk(jwksUrl, header.kid);
      if (jwk.kty !== "EC" || jwk.crv !== "P-256" || typeof jwk.x !== "string" ||
          typeof jwk.y !== "string" || "d" in jwk) return false;
      const key = await importJWK(jwk, "ES256");
      ({ payload } = await jwtVerify(token, key, {
        algorithms: ["ES256"],
        issuer: origin,
        audience: env.ORRERY_APP_ID || "statmesh",
        clockTolerance: 30,
        currentDate: new Date(now),
      }));
    }
    if (payload.purpose !== "sso" || !payload.jti || typeof payload.exp !== "number" || typeof payload.iat !== "number") return false;
    if (payload.exp - payload.iat > 60) return false;
    for (const [k, e] of seen) if (e + 30 < now / 1000) seen.delete(k);
    if (seen.has(payload.jti)) return false;
    seen.set(payload.jti, payload.exp);
    return true;
  } catch {
    return false;
  }
}

export const ssoTarget = (next: string | null) => safeCallbackUrl(next);
