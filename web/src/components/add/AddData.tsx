"use client";
import Link from "next/link";
import { useState } from "react";
import { seriesHref } from "@/lib/format";
import { btn, card } from "@/lib/ui";
import { ROLES, buildMapping, geoFixes, mappingProblem, rolesFromGuess, type Guess, type Role } from "@/lib/upload-mapping";

type Preview = {
  header: string[];
  rows: string[][];
  mapping: Guess & { period?: { format?: string | null; ambiguous_dm?: boolean }; pii?: { column: string; kind: string; where: string }[]; warnings?: string[] };
  wide_years_message: string | null;
};
type Report = { rows?: number; rows_in: number; rows_out: number; skipped: number; unmapped: Record<string, number>; series: number; indicators: string[]; years: number[]; source_id?: string };
type Up = { upload_id: string; filename: string };

const ACCEPT = ".csv,.tsv,.json,.jsonl,.parquet,.xlsx,.zip,.gz";
const field = "rounded-lg border border-border bg-background px-2 py-1.5 text-sm";
const pct = (n?: number) => (n == null ? "" : ` ${Math.round(n * 100)}%`);

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`/api/uploads${path}`, init);
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${r.status})`);
  return body as T;
}

export function AddData() {
  const [step, setStep] = useState(1);
  const [up, setUp] = useState<Up | null>(null);
  const [pv, setPv] = useState<Preview | null>(null);
  const [roles, setRoles] = useState<Record<string, Role>>({});
  const [sheet, setSheet] = useState("");
  const [skip, setSkip] = useState(0);
  const [scheme, setScheme] = useState("iso3");
  const [geoConst, setGeoConst] = useState("");
  const [unit, setUnit] = useState("");
  const [fixes, setFixes] = useState<Record<string, string>>({});
  const [name, setName] = useState("My data");
  const [report, setReport] = useState<Report | null>(null);
  const [done, setDone] = useState<Report | null>(null);
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [over, setOver] = useState(false);

  const run = async (f: () => Promise<void>) => {
    setBusy(true);
    setErr("");
    try { await f(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  };
  const opts = () => ({ sheet, skipRows: skip, geoScheme: scheme, geoConst, unit, periodFormat: guessedFormat() });
  // The guessed strptime format belongs to the guessed column; another period column parses natively.
  const guessedFormat = () => (pv?.mapping.period?.column && roles[pv.mapping.period.column] === "period" ? pv.mapping.period.format : undefined);
  const mapping = () => buildMapping(roles, opts());
  const body = () => JSON.stringify({ mapping: mapping(), geo_fixes: geoFixes(fixes), name });

  // A new file starts from defaults: sheet, skip rows and fixes from the last file must not leak in.
  const loadPreview = async (u: Up, first: boolean) => {
    const q = new URLSearchParams({ skip_rows: String(first ? 0 : skip) });
    if (sheet && !first) q.set("sheet", sheet);
    const p = await call<Preview>(`/${u.upload_id}/preview?${q}`);
    setPv(p);
    setRoles(rolesFromGuess(p.header, p.mapping));
    setScheme(p.mapping.geo?.scheme ?? "iso3");
    setReport(null);
    if (first) {
      setSheet("");
      setSkip(0);
      setGeoConst("");
      setUnit("");
      setFixes({});
      setName(u.filename.replace(/\.[^.]+$/, "") || "My data");
      setStep(2);
    }
  };
  const upload = (file: File) => run(async () => {
    const u = await call<Up>(`?filename=${encodeURIComponent(file.name)}`, { method: "POST", body: file, headers: { "content-type": "application/octet-stream" } });
    setUp(u);
    await loadPreview(u, true);
  });
  const fromUrl = () => run(async () => {
    const u = await call<Up>("/url", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ url }) });
    setUp(u);
    await loadPreview(u, true);
  });
  const check = (next?: boolean) => run(async () => {
    const r = await call<Report>(`/${up!.upload_id}/mapping`, { method: "POST", headers: { "content-type": "application/json" }, body: body() });
    setReport(r);
    if (next) setStep(3);
  });
  const ingest = () => run(async () => {
    setDone(await call<Report>(`/${up!.upload_id}/ingest`, { method: "POST", headers: { "content-type": "application/json" }, body: body() }));
    setStep(4);
  });

  const problem = mappingProblem(mapping());
  const blocked = !!pv?.wide_years_message || !!problem;
  const sid = done?.source_id;
  const sql = `SELECT * FROM observations WHERE source_id='${sid}' LIMIT 100`;
  const first = done?.indicators?.[0];

  return (
    <div className="space-y-4">
      <ol className="flex gap-4 text-sm text-muted-foreground" aria-label="Steps">
        {["Upload", "Map columns", "Check", "Done"].map((t, i) => (
          <li key={t} aria-current={step === i + 1 ? "step" : undefined} className={step === i + 1 ? "font-medium text-foreground" : ""}>{i + 1}. {t}</li>
        ))}
      </ol>
      {err && <p role="alert" className="rounded-lg border border-red-500/50 bg-red-500/10 p-3 text-sm">{err}</p>}

      {step === 1 && (
        <div className="space-y-4">
          <label onDragOver={(e) => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)}
            onDrop={(e) => { e.preventDefault(); setOver(false); const f = e.dataTransfer.files[0]; if (f) upload(f); }}
            className={`${card} flex min-h-40 cursor-pointer flex-col items-center justify-center gap-1 border-dashed p-6 text-center text-sm ${over ? "bg-muted" : ""}`}>
            <span className="font-medium">{busy ? "Uploading…" : "Drop a file here, or click to choose"}</span>
            <span className="text-muted-foreground">csv, tsv, json, jsonl, parquet, xlsx, zip, gz</span>
            <input type="file" accept={ACCEPT} className="sr-only" aria-label="Choose a data file" disabled={busy}
              onChange={(e) => { const f = e.target.files?.[0]; if (f) upload(f); }} />
          </label>
          <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); if (url) fromUrl(); }}>
            <label className="flex flex-1 flex-col gap-1 text-sm">Or an https link
              <input type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://example.org/data.csv" className={field} />
            </label>
            <button type="submit" className={btn} disabled={busy || !url}>Fetch</button>
          </form>
        </div>
      )}

      {step === 2 && pv && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-end gap-3 text-sm">
            <label className="flex flex-col gap-1">Sheet (xlsx)<input value={sheet} onChange={(e) => setSheet(e.target.value)} className={`${field} w-32`} /></label>
            <label className="flex flex-col gap-1">Skip rows<input type="number" min={0} value={skip} onChange={(e) => setSkip(Math.max(0, Number(e.target.value) || 0))} className={`${field} w-20`} /></label>
            <button type="button" className={btn} disabled={busy} onClick={() => run(() => loadPreview(up!, false))}>Reload preview</button>
            <label className="flex flex-col gap-1">Geo codes
              <select value={scheme} onChange={(e) => setScheme(e.target.value)} className={field}>
                {["iso3", "iso2", "m49", "name"].map((s) => <option key={s}>{s}</option>)}
              </select>
            </label>
            <label className="flex flex-col gap-1">Single country (no geo column)<input value={geoConst} onChange={(e) => setGeoConst(e.target.value)} placeholder="IND" className={`${field} w-24`} /></label>
            <label className="flex flex-col gap-1">Unit<input value={unit} onChange={(e) => setUnit(e.target.value)} placeholder="persons" className={`${field} w-32`} /></label>
          </div>
          {pv.wide_years_message && <p role="alert" className="rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm">{pv.wide_years_message}</p>}
          {(pv.mapping.pii?.length ?? 0) > 0 && (
            <p role="alert" className="rounded-lg border border-amber-500/50 bg-amber-500/10 p-3 text-sm">
              Possible personal data: {pv.mapping.pii!.map((p) => `${p.column} (${p.kind})`).join(", ")}. Set those columns to ignore, or do not add this file.
            </p>
          )}
          {pv.mapping.period?.ambiguous_dm && <p className="text-sm text-muted-foreground">Dates could be day/month or month/day; check the sample.</p>}
          <p className="text-sm text-muted-foreground">
            Guessed: period{pct(pv.mapping.period?.confidence)}, geo{pct(pv.mapping.geo?.confidence)}, value{pct((pv.mapping as { value?: { confidence?: number } }).value?.confidence)}.
          </p>
          <div className="max-h-[32rem] overflow-auto" tabIndex={0} role="region" aria-label="Preview of the file">
            <table className="w-full border-collapse text-left text-sm">
              <caption className="mb-1 text-left text-muted-foreground">First {pv.rows.length} rows of {up?.filename}</caption>
              <thead><tr>
                {pv.header.map((h) => (
                  <th key={h} scope="col" className="border-b border-border px-2 py-1 align-bottom">
                    <select aria-label={`Role of column ${h}`} value={roles[h] ?? "ignore"} onChange={(e) => setRoles({ ...roles, [h]: e.target.value as Role })} className={`${field} mb-1 block`}>
                      {ROLES.map((r) => <option key={r}>{r}</option>)}
                    </select>
                    {h}
                  </th>
                ))}
              </tr></thead>
              <tbody>{pv.rows.map((r, i) => <tr key={i} className="odd:bg-muted/50">{pv.header.map((h, j) => <td key={h} className="px-2 py-1 tabular-nums">{r[j] ?? ""}</td>)}</tr>)}</tbody>
            </table>
          </div>
          {problem && <p className="text-sm text-muted-foreground">{problem}</p>}
          <div className="flex gap-2">
            <button type="button" className={btn} onClick={() => setStep(1)}>Back</button>
            <button type="button" className={btn} disabled={busy || blocked} onClick={() => check(true)}>{busy ? "Checking…" : "Next"}</button>
          </div>
        </div>
      )}

      {step === 3 && report && (
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            {[["Rows", report.rows_out], ["Series", report.series], ["Skipped", report.skipped], ["Years", report.years.length ? report.years.join("–") : "–"]].map(([k, v]) => (
              <div key={k} className={`${card} p-3`}><div className="text-xs text-muted-foreground">{k}</div><div className="text-xl font-semibold tabular-nums">{v}</div></div>
            ))}
          </div>
          {Object.keys(report.unmapped).length > 0 && (
            <div className="space-y-2">
              <p className="text-sm">These places were not recognised. Enter an ISO3 code for each (or leave blank to keep them as unmatched), then re-check.</p>
              <ul className="space-y-1">
                {Object.entries(report.unmapped).map(([raw, n]) => (
                  <li key={raw} className="flex items-center gap-2 text-sm">
                    <label htmlFor={`fix-${raw}`} className="w-48 truncate" title={raw}>{raw} ({n})</label>
                    <input id={`fix-${raw}`} maxLength={3} value={fixes[raw] ?? ""} onChange={(e) => setFixes({ ...fixes, [raw]: e.target.value })} placeholder="ISO3" className={`${field} w-20 uppercase`} />
                  </li>
                ))}
              </ul>
              <button type="button" className={btn} disabled={busy} onClick={() => check()}>Re-check</button>
            </div>
          )}
          {(pv?.mapping.pii?.length ?? 0) > 0 && <p className="text-sm text-muted-foreground">Note: personal-data columns were flagged; make sure they are set to ignore.</p>}
          <label className="flex max-w-sm flex-col gap-1 text-sm">Name<input value={name} onChange={(e) => setName(e.target.value)} className={field} /></label>
          <div className="flex gap-2">
            <button type="button" className={btn} onClick={() => setStep(2)}>Back</button>
            <button type="button" className={btn} disabled={busy || !name.trim()} onClick={ingest}>{busy ? "Adding…" : "Add"}</button>
          </div>
        </div>
      )}

      {step === 4 && done && sid && (
        <div className={`${card} space-y-2 p-4 text-sm`}>
          <p className="font-medium">Added {done.rows ?? done.rows_out} rows in {done.series} series.</p>
          <p><Link className="underline" href={`/sql?sql=${encodeURIComponent(sql)}&run=1`}>Query it in SQL</Link></p>
          <p><Link className="underline" href={first ? seriesHref(`${sid}:data:${first}`) : `/sources/${sid}`}>{first ? "Open the first series" : "Open the source"}</Link></p>
        </div>
      )}
    </div>
  );
}
