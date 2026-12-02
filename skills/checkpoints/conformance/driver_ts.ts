import * as fs from "node:fs";
import {
  begin,
  checkpoint,
  confirmEntry,
  end,
  errorText,
  finish,
  setContract,
  setInputs,
  setIsolatedFrom,
  setOutput,
} from "../record.ts";

class Point {
  y: number;
  x: number;
  constructor(x: number, y: number) {
    this.y = y;
    this.x = x;
  }
}

class Node {
  label: string;
  next: Node | null = null;
  constructor(label: string) {
    this.label = label;
  }
}

class OrderError extends Error {}

const [, , contractPath, inputsPath, outPath, isoFlag, isoPath] = process.argv;
setContract(contractPath!);
setInputs(inputsPath!);
if (isoFlag === "--isolated-from" && isoPath) {
  setIsolatedFrom(isoPath);
}
setOutput(outPath!);

const lines = fs
  .readFileSync(inputsPath!, "utf8")
  .split("\n")
  .filter((l) => l.trim().length > 0);

const isIso = isoFlag === "--isolated-from" && Boolean(isoPath);
for (const line of lines) {
  const row = JSON.parse(line) as { id: string; case: string };
  begin(row.id);
  if (row.case === "all") {
    checkpoint("primitives", {
      zero: 0,
      int: -42,
      float: 3.5,
      bool_t: true,
      bool_f: false,
      null: null,
      str: 'café "😀"\n\t\\',
      nan: Number.NaN,
      inf: Number.POSITIVE_INFINITY,
      ninf: Number.NEGATIVE_INFINITY,
      sci_small: 1e-7,
      sci_huge: 1.5e300,
      sci_e21: 1e21,
      f_1e_5: 1e-5,
      f_0001: 0.0001,
      f_1_5e_10: 1.5e-10,
      f_subnorm: 5e-324,
      f_max: 1.7976931348623157e308,
      f_neg0: -0.0,
      bytes: new Uint8Array([0x00, 0x0f, 0xde, 0xad, 0xbe, 0xef]),
    }, null, isIso ? { isolated: false, isolatedReason: "no earlier checkpoint" } : undefined);
    checkpoint("ordering", {
      uni: { "\u{1F600}": 1, "\uFFFD": 2 },
      str_set: new Set(["\u{1F600}", "\uFFFD"]),
      int_set: new Set([3, 1, 2]),
      float_set: new Set([1e-5, 0.01, 0.0001, 1.5e-10, 5e-324, 1.7976931348623157e308]),
      obj: new Point(1, 2),
    });
    const node = new Node("root");
    node.next = node;
    checkpoint("limits", {
      dict: { a: { b: { c: 1 } } },
      arr: { a: { b: [1] } },
      set: { a: { b: new Set([1]) } },
      cycle: node,
    });
    checkpoint("ignored", {
      trace: 99,
      keep: 1,
      items: [{ tmp: 1, v: 2 }],
      nested: { secret: "x", ok: 2 },
    });
    checkpoint("step", 10);
    checkpoint("mid", { k: "v" }, null, isIso ? { isolated: true } : undefined);
    checkpoint("step", 20);
    checkpoint("flag", true);
    checkpoint("label", "hi");
    checkpoint("items_list", [1, 2, 3]);
    checkpoint("empty_list", []);
    checkpoint("empty_dict", {});
    checkpoint("nil_val", null);
    checkpoint("sci_val", 1e-7);
    checkpoint("big_int", 2 ** 60);
    checkpoint("parse#1", 7);
    if (isoFlag !== "--isolated-from") confirmEntry(true);
  } else if (row.case === "err_msg") {
    checkpoint("err", null, errorText(new OrderError("  bad input  ")));
    if (isoFlag !== "--isolated-from") confirmEntry(true);
  } else if (row.case === "err_empty") {
    checkpoint("err", null, errorText(new OrderError("")));
    if (isoFlag !== "--isolated-from") confirmEntry(true);
  }
  end();
}
finish();
