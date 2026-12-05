import { SignJWT } from "jose";

/** Short-lived identity token the web proxy sends to the API in `x-statmesh-user` (HS256, 60 s). Null when the secret is missing or short. */
export async function signUserToken(sub: string, env: Record<string, string | undefined> = process.env, now = Math.floor(Date.now() / 1000)): Promise<string | null> {
  const secret = env.STATMESH_USER_TOKEN_SECRET?.trim();
  if (!secret || secret.length < 32) return null;
  return new SignJWT({ typ: "user" })
    .setProtectedHeader({ alg: "HS256" })
    .setIssuer("statmesh-web")
    .setAudience("statmesh-api")
    .setSubject(sub)
    .setIssuedAt(now)
    .setExpirationTime(now + 60)
    .sign(new TextEncoder().encode(secret));
}
