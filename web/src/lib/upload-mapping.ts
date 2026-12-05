// Pure helpers: guess_mapping output -> per-column roles -> the file.py mapping object sent to /mapping and /ingest.
export type Role = "period" | "geo" | "indicator" | "value" | "ignore";
export const ROLES: Role[] = ["period", "geo", "indicator", "value", "ignore"];

export type Guess = {
  period?: { column: string | null; confidence?: number; format?: string | null };
  geo?: { column: string | null; scheme?: string | null; confidence?: number };
  value?: { columns?: string[] };
  indicator?: { column: string | null; confidence?: number };
};

export type Opts = {
  sheet?: string;
  skipRows?: number;
  geoScheme?: string; // iso3 | iso2 | m49 | name
  geoConst?: string; // used when no column has the geo role
  unit?: string;
  periodFormat?: string | null; // strptime format from the guess; "auto"/empty = parse_period forms
};

export function rolesFromGuess(header: string[], g: Guess): Record<string, Role> {
  const by = new Map<string, Role>();
  const set = (c: string | null | undefined, r: Role) => c && by.set(c, r);
  set(g.period?.column, "period");
  set(g.geo?.column, "geo");
  set(g.indicator?.column, "indicator");
  for (const c of g.value?.columns ?? []) set(c, "value");
  return Object.fromEntries(header.map((h) => [h, by.get(h) ?? "ignore"]));
}

const cols = (roles: Record<string, Role>, r: Role) => Object.keys(roles).filter((c) => roles[c] === r);

// freq is required by file.py with a strptime format: the finest unit the format names.
const freqOf = (f: string) => (f.includes("%d") ? "D" : f.includes("%m") || f.includes("%b") ? "M" : "A");

/** The file.py mapping. Empty fields are left out; the API drops them too. Several value columns melt. */
export function buildMapping(roles: Record<string, Role>, o: Opts = {}): Record<string, unknown> {
  const [period] = cols(roles, "period");
  const [geo] = cols(roles, "geo");
  const [indicator] = cols(roles, "indicator");
  const values = cols(roles, "value");
  const m: Record<string, unknown> = {};
  if (period) m.period = period;
  if (o.periodFormat && o.periodFormat !== "auto") {
    m.period_format = o.periodFormat;
    m.freq = freqOf(o.periodFormat);
  }
  if (geo) {
    m.geo = geo;
    if (o.geoScheme) m.geo_scheme = o.geoScheme;
  } else if (o.geoConst?.trim()) m.geo_const = o.geoConst.trim();
  if (values.length > 1) m.melt = values;
  else if (values.length === 1) {
    m.value = values[0];
    if (indicator) m.indicator = indicator;
  }
  if (o.unit?.trim()) m.unit = o.unit.trim();
  if (o.sheet) m.sheet = o.sheet;
  if (o.skipRows) m.skip_rows = o.skipRows;
  return m;
}

/** Keep only fixes with a 3-letter code, uppercased: {raw value: ISO3}. */
export function geoFixes(raw: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(raw)) if (/^[A-Za-z]{3}$/.test(v.trim())) out[k] = v.trim().toUpperCase();
  return out;
}

/** What blocks Next, in words; empty when the mapping is complete. */
export function mappingProblem(m: Record<string, unknown>): string {
  if (!m.period) return "Pick the period column.";
  if (!m.geo && !m.geo_const) return "Pick a geo column or enter a single country.";
  if (!m.value && !m.melt) return "Pick at least one value column.";
  return "";
}
