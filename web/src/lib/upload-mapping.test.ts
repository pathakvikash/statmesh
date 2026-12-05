import { expect, it } from "vitest";
import { buildMapping, geoFixes, mappingProblem, rolesFromGuess } from "./upload-mapping";

const header = ["Country", "Year", "Item", "Value"];

it("long layout: roles from the guess, one value column, indicator column", () => {
  const roles = rolesFromGuess(header, {
    period: { column: "Year", format: "auto" },
    geo: { column: "Country", scheme: "iso3" },
    value: { columns: ["Value"] },
    indicator: { column: "Item" },
  });
  expect(roles).toEqual({ Country: "geo", Year: "period", Item: "indicator", Value: "value" });
  expect(buildMapping(roles, { geoScheme: "iso3" })).toEqual({
    period: "Year", geo: "Country", geo_scheme: "iso3", value: "Value", indicator: "Item",
  });
});

it("several value columns melt and drop the indicator column", () => {
  const roles = { Country: "geo", Year: "period", Male: "value", Female: "value", Item: "indicator" } as const;
  const m = buildMapping(roles, { unit: "persons" });
  expect(m).toMatchObject({ melt: ["Male", "Female"], unit: "persons" });
  expect(m).not.toHaveProperty("value");
  expect(m).not.toHaveProperty("indicator");
});

it("no geo column uses the constant; period format brings freq", () => {
  const roles = { D: "period", V: "value" } as const;
  const m = buildMapping(roles, { geoConst: " IND ", periodFormat: "%d/%m/%Y", sheet: "S1", skipRows: 2 });
  expect(m).toEqual({ period: "D", period_format: "%d/%m/%Y", freq: "D", geo_const: "IND", value: "V", sheet: "S1", skip_rows: 2 });
  expect(mappingProblem(buildMapping(roles))).toMatch(/geo/);
  expect(mappingProblem(m)).toBe("");
});

it("geo fixes keep only 3-letter codes, uppercased", () => {
  expect(geoFixes({ Turkey: "tur", Czechia: "CZ", Foo: "" })).toEqual({ Turkey: "TUR" });
});
