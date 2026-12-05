import { describe, expect, it } from "vitest";
import { cell, toCsv } from "./sql-csv";

describe("csv formula escape", () => {
  it("prefixes string cells that start with = + - @ tab CR", () => {
    expect(cell('=HYPERLINK("http://x","y")')).toBe(`"'=HYPERLINK(""http://x"",""y"")"`);
    for (const s of ["-cmd", "+1", "@a", "\tx"]) expect(cell(s)).toBe(`'${s}`);
    expect(cell("\rx")).toBe(`"'\rx"`);
  });
  it("leaves numbers alone", () => {
    expect(cell(-3.5)).toBe("-3.5");
    expect(toCsv(["v"], [[-2]])).toBe("v\r\n-2\r\n");
  });
});
