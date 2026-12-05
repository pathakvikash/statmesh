import { getUser } from "./auth";
import { isHosted, uploadAllowed, uploadsEnabled } from "./mode";
import { signUserToken } from "./user-token";

/**
 * Fresh 60 s `x-statmesh-user` token for the signed-in viewer, so the API can add their private uploads to a read.
 * Null (send no header) when self-hosted, uploads are off, nobody is signed in, the allow-list misses, or the secret is missing.
 */
export async function viewerToken(): Promise<string | null> {
  if (!isHosted() || !uploadsEnabled()) return null;
  const user = await getUser();
  if (!user || !uploadAllowed(user.id)) return null;
  return signUserToken(user.id);
}
