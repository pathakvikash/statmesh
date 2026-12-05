import { notFound } from "next/navigation";
import { AddData } from "@/components/add/AddData";
import { getUser } from "@/lib/auth";
import { isHosted, uploadsEnabled } from "@/lib/mode";

export const dynamic = "force-dynamic";
export const metadata = { title: "Add data" };

export default async function Page() {
  if (!uploadsEnabled()) notFound();
  if (isHosted() && !(await getUser())) {
    return (
      <>
        <h1 className="text-2xl font-semibold tracking-tight">Add data</h1>
        <p className="mt-1 text-sm text-muted-foreground">Sign in with Google to add your own data. It stays private to your account.</p>
        <a href="/api/auth/signin/google?callbackUrl=%2Fadd" className="mt-4 inline-flex rounded-lg border border-border bg-card px-3 py-1.5 text-sm hover:bg-muted">Sign in with Google</a>
      </>
    );
  }
  return (
    <>
      <h1 className="text-2xl font-semibold tracking-tight">Add data</h1>
      <p className="mb-6 mt-1 text-sm text-muted-foreground">Upload a file or give a link, check the column mapping, then add it to your catalogue. {isHosted() ? "Private to your account." : "Private to this instance."}</p>
      <AddData />
    </>
  );
}
