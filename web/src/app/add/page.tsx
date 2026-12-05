import { notFound } from "next/navigation";
import { AddData } from "@/components/add/AddData";
import { isHosted } from "@/lib/mode";

export const dynamic = "force-dynamic";
export const metadata = { title: "Add data" };

export default function Page() {
  if (isHosted()) notFound();
  return (
    <>
      <h1 className="text-2xl font-semibold tracking-tight">Add data</h1>
      <p className="mb-6 mt-1 text-sm text-muted-foreground">Upload a file or give a link, check the column mapping, then add it to your catalogue. Private to this instance.</p>
      <AddData />
    </>
  );
}
