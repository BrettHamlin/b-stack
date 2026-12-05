import { double } from "@app/probe";
import { expect, it } from "@effect/vitest";

it.each([
  [2, 4],
  [Number.MAX_SAFE_INTEGER, Number.MAX_SAFE_INTEGER],
])("doubles %i to %i, stopping at the largest safe integer", (n, doubled) => {
  expect(double(n)).toBe(doubled);
});
