import { double } from "@app/probe";
import { expect, it } from "@effect/vitest";

it("doubles and stops at the largest safe integer", () => {
  expect([double(2), double(Number.MAX_SAFE_INTEGER)]).toStrictEqual([4, Number.MAX_SAFE_INTEGER]);
});
