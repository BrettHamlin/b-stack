import { double } from "@app/probe";
import { expect, it } from "@effect/vitest";

it("doubles", () => {
  expect(double(2)).toBe(4);
});

it("stops at the largest safe integer", () => {
  expect(double(Number.MAX_SAFE_INTEGER)).toBe(Number.MAX_SAFE_INTEGER);
});
