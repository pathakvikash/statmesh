/** Runtime flags for the web server (read per request: pages that use them are force-dynamic). */
// A Vercel deployment is public, so it is hosted unless STATMESH_MODE says otherwise.
export const isHosted = () => (process.env.STATMESH_MODE || (process.env.VERCEL ? "hosted" : "")) === "hosted";
export const siteUrl = () => (process.env.STATMESH_SITE_URL ?? "http://localhost:3000").replace(/\/$/, "");
/** Uploads ("Add data") are on for self-host; hosted only with STATMESH_HOSTED_UPLOADS=1 (private per signed-in user). */
export const uploadsEnabled = () => !isHosted() || process.env.STATMESH_HOSTED_UPLOADS === "1";
/** Hosted upload allow-list (STATMESH_UPLOAD_ALLOWED_SUBS, comma-separated): empty or unset allows every signed-in user. */
export const uploadAllowed = (sub: string) => {
  const allowed = process.env.STATMESH_UPLOAD_ALLOWED_SUBS?.split(",").map((x) => x.trim()).filter(Boolean);
  return !allowed?.length || allowed.includes(sub);
};
