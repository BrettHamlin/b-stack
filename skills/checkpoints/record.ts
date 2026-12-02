import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as path from "node:path";

export interface CheckpointEvent {
  depth: number;
  name: string;
  value: unknown;
  error: string | null;
  isolated?: boolean;
  isolated_reason?: string;
  view?: boolean;
}

export interface CheckpointOptions<T = unknown> {
  isolated?: boolean;
  isolatedReason?: string;
  view?: (value: T) => unknown;
}

export interface CaptureRecord {
  id: string;
  checkpoints: CheckpointEvent[];
  nested?: boolean;
}

export interface EntryCheck {
  checked: number;
  disagreements: string[];
}

export interface NotIsolatedEntry {
  name: string;
  reason: string;
}

export interface CaptureMeta {
  contract_sha: string | null;
  entry_check?: EntryCheck;
  inputs_sha: string | null;
  isolated?: boolean;
  isolated_from_sha?: string | null;
  not_isolated?: NotIsolatedEntry[];
  output_sha: string | null;
  perturb_mode?: "live" | "recorded";
  records: number;
  tool: "record.ts";
  verify_stamp_sha: string | null;
}

let defaultMaxDepth = 6;
let defaultOutputPath: string | null = null;
let contractHash: string | null = null;
let verifyStampHash: string | null = null;
let inputsHash: string | null = null;
let isolatedMode = false;
let isolatedFromHash: string | null = null;
let perturbOverride: string | null | undefined = undefined;
let perturbMode: "live" | "recorded" | null = null;
let notIsolatedByName = new Map<string, string>();
let recordCount = 0;
let entryChecked = 0;
let entryDisagreements: string[] = [];
let currentId: string | null = null;
let lastId: string | null = null;
let rowEntryConfirmedValue: boolean | null = null;
let currentEvents: CheckpointEvent[] = [];
let currentCallCounts = new Map<string, number>();
let currentHasError = false;
let currentDepth = 0;
let currentNested = false;

export function setMaxDepth(depth: number): void {
  if (!Number.isInteger(depth) || depth < 1) {
    throw new Error("maxDepth must be an integer >= 1");
  }
  defaultMaxDepth = depth;
}

const startedTargets = new Set<string>();

function targetKey(filePath: string): string {
  const realpath = fs.realpathSync.native ?? fs.realpathSync;
  let cur = filePath;
  for (let hop = 0; hop <= 16; hop++) {
    const dir = path.dirname(cur);
    const base = path.basename(cur);
    let joined: string;
    try {
      joined = path.join(realpath(dir), base);
    } catch {
      joined = path.resolve(cur);
    }
    try {
      return realpath(joined);
    } catch {
      try {
        if (fs.lstatSync(joined).isSymbolicLink()) {
          const linkTarget = fs.readlinkSync(joined);
          cur = path.isAbsolute(linkTarget) ? linkTarget : path.join(path.dirname(joined), linkTarget);
          continue;
        }
      } catch {
        // not a symlink or cannot stat
      }
      return joined;
    }
  }
  throw new Error(`symlink resolution exceeded 16 hops for ${filePath}`);
}

export function setOutput(outPath: string | null): void {
  defaultOutputPath = outPath;
  // Start the file empty: end() appends, so rerunning a harness would otherwise duplicate every record.
  if (outPath) {
    fs.writeFileSync(outPath, "", "utf8");
    startedTargets.add(targetKey(outPath));
  }
  recordCount = 0;
  entryChecked = 0;
  entryDisagreements = [];
  perturbMode = null;
  notIsolatedByName = new Map();
  lastId = null;
  rowEntryConfirmedValue = null;
}

export function setIsolated(enabled: boolean = true): void {
  isolatedMode = enabled;
  if (!enabled) isolatedFromHash = null;
}

export function setIsolatedFrom(path: string): string {
  isolatedMode = true;
  isolatedFromHash = sha256Bytes(fs.readFileSync(path));
  return isolatedFromHash;
}

export function setPerturb(spec: string | null): void {
  perturbOverride = spec;
}

export function confirmEntry(matches: boolean): void {
  const id = currentId ?? lastId;
  if (id === null) {
    throw new Error("confirmEntry() called before begin(id)");
  }
  if (rowEntryConfirmedValue !== null) {
    if (rowEntryConfirmedValue !== matches) {
      throw new Error(`conflicting confirmEntry() for ${id}: already confirmed as ${rowEntryConfirmedValue}, got ${matches}`);
    }
    return;
  }
  rowEntryConfirmedValue = matches;
  entryChecked += 1;
  if (!matches) {
    entryDisagreements.push(id);
  }
  if (currentId === null && defaultOutputPath) {
    writeMeta(defaultOutputPath);
  }
}

function sha256Bytes(data: string | Buffer): string {
  return crypto.createHash("sha256").update(data).digest("hex");
}

function canonicalizeJsonValue(value: unknown): unknown {
  if (value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) return value.map((item) => canonicalizeJsonValue(item));
  const rec = value as Record<string, unknown>;
  const keys = Object.keys(rec).sort(compareCodePoints);
  const out: Record<string, unknown> = {};
  for (const k of keys) {
    out[k] = canonicalizeJsonValue(rec[k]);
  }
  return out;
}

export function contractSha(path: string): string {
  const raw = JSON.parse(fs.readFileSync(path, "utf8"));
  const canonical = JSON.stringify(canonicalizeJsonValue(raw));
  return sha256Bytes(Buffer.from(canonical, "utf8"));
}

// Field paths the contract says to drop, per checkpoint name (top-level "ignore" first, then the
// checkpoint's own), applied after serialization exactly as capture_py.py does.
let ignoreByName = new Map<string, string[]>();
let viewOrIgnoreByName = new Map<string, string>();
let contractNames = new Set<string>();

function splitCallSuffix(name: string): { base: string; occStr: string } | null {
  const hash = name.lastIndexOf("#");
  if (hash < 0) return null;
  const occStr = name.slice(hash + 1);
  if (/^[0-9]+$/.test(occStr)) {
    return { base: name.slice(0, hash), occStr };
  }
  return null;
}

function stageBase(eventName: string, names: ReadonlySet<string>): string {
  if (names.has(eventName)) return eventName;
  const split = splitCallSuffix(eventName);
  return split ? split.base : eventName;
}

function validateContractNames(contract: Record<string, unknown>, contractPath?: string): Set<string> {
  const seen = new Set<string>();
  const cps = Array.isArray(contract.checkpoints) ? (contract.checkpoints as Array<Record<string, unknown>>) : [];
  const label = contractPath ? `contract ${contractPath}` : "contract";
  for (const cp of cps) {
    if (typeof cp?.name !== "string") continue;
    if (seen.has(cp.name)) {
      throw new Error(`${label}: duplicate checkpoint name ${JSON.stringify(cp.name)}`);
    }
    seen.add(cp.name);
  }
  for (const name of Array.from(seen).sort(compareCodePoints)) {
    const split = splitCallSuffix(name);
    if (split && seen.has(split.base)) {
      throw new Error(
        `${label}: checkpoint name ${JSON.stringify(name)} looks like call ${split.occStr} of stage ${JSON.stringify(split.base)}, ` +
          `whose repeated calls are recorded as ${split.base}#1, ${split.base}#2, ...; rename one of them`,
      );
    }
  }
  return seen;
}

function parseIgnorePath(pattern: string): string[] {
  const tokens: string[] = [];
  for (const part of pattern.split(".")) {
    if (!part) continue;
    let rest = part;
    while (rest.length) {
      const pos = rest.indexOf("[]");
      if (pos === -1) {
        tokens.push(rest);
        break;
      }
      if (pos > 0) tokens.push(rest.slice(0, pos));
      tokens.push("[]");
      rest = rest.slice(pos + 2);
    }
  }
  return tokens;
}

function dropPath(value: unknown, tokens: string[]): unknown {
  if (!tokens.length) return value;
  const [head, ...rest] = tokens;
  if (head === "[]") {
    if (!Array.isArray(value)) return value;
    return rest.length ? value.map((item) => dropPath(item, rest)) : [];
  }
  if (value === null || typeof value !== "object" || Array.isArray(value)) return value;
  const isRaw = (JSON as unknown as { isRawJSON?: (v: unknown) => boolean }).isRawJSON;
  if (isRaw && isRaw(value)) return value;
  const rec = value as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  for (const k of Object.keys(rec)) {
    if (!rest.length) {
      if (head === "*" || k === head) continue;
      out[k] = rec[k];
    } else {
      out[k] = head === "*" || k === head ? dropPath(rec[k], rest) : rec[k];
    }
  }
  return out;
}

export function applyIgnore(value: unknown, patterns: string[] | undefined): unknown {
  let out = value;
  for (const pat of patterns ?? []) {
    const tokens = parseIgnorePath(pat);
    if (tokens.length) out = dropPath(out, tokens);
  }
  return out;
}

function extractViewOrIgnore(contract: Record<string, unknown>): Map<string, string> {
  const out = new Map<string, string>();
  const shared: string[] = Array.isArray(contract.ignore) ? (contract.ignore as string[]) : [];
  const cps = Array.isArray(contract.checkpoints) ? (contract.checkpoints as Array<Record<string, unknown>>) : [];
  for (const cp of cps) {
    const name = String(cp.name ?? "");
    if (!name) continue;
    const own: string[] = Array.isArray(cp.ignore) ? (cp.ignore as string[]) : [];
    const hasView = typeof cp.view === "string" && cp.view.trim().length > 0;
    const hasIgnore = shared.length > 0 || own.length > 0;
    if (hasView || hasIgnore) {
      out.set(name, "previous checkpoint is recorded through a view or ignore, not its real value");
    }
  }
  return out;
}

export function setContract(path: string): string {
  const contract = JSON.parse(fs.readFileSync(path, "utf8"));
  const names = validateContractNames(contract, path);
  contractHash = contractSha(path);
  contractNames = names;
  const depth = contract.serialize?.max_depth;
  if (depth !== undefined) setMaxDepth(depth);
  const shared: string[] = Array.isArray(contract.ignore) ? contract.ignore : [];
  ignoreByName = new Map();
  for (const cp of contract.checkpoints ?? []) {
    const own: string[] = Array.isArray(cp.ignore) ? cp.ignore : [];
    ignoreByName.set(cp.name, [...shared, ...own.filter((p) => !shared.includes(p))]);
  }
  viewOrIgnoreByName = extractViewOrIgnore(contract);
  const stampPath = `${path}.verified.json`;
  verifyStampHash = fs.existsSync(stampPath) ? sha256Bytes(fs.readFileSync(stampPath)) : null;
  return contractHash;
}

export function setInputs(path: string): string {
  inputsHash = sha256Bytes(fs.readFileSync(path));
  return inputsHash;
}

function writeMeta(target: string): void {
  if (contractHash === null) return;
  const outSha = fs.existsSync(target) ? sha256Bytes(fs.readFileSync(target)) : null;
  const meta: CaptureMeta = {
    contract_sha: contractHash,
    inputs_sha: inputsHash,
    output_sha: outSha,
    records: recordCount,
    tool: "record.ts",
    verify_stamp_sha: verifyStampHash,
  };
  if (isolatedMode) {
    meta.isolated = true;
    if (isolatedFromHash !== null) {
      meta.isolated_from_sha = isolatedFromHash;
    }
    meta.not_isolated = Array.from(notIsolatedByName.entries())
      .sort((a, b) => compareCodePoints(a[0], b[0]))
      .map(([name, reason]) => ({ name, reason }));
    if (entryChecked > 0) {
      meta.entry_check = { checked: entryChecked, disagreements: [...entryDisagreements] };
    }
  } else {
    meta.entry_check = { checked: entryChecked, disagreements: [...entryDisagreements] };
  }
  if (perturbMode !== null) {
    meta.perturb_mode = perturbMode;
  }
  fs.writeFileSync(`${target}.meta.json`, `${JSON.stringify(meta, null, 2)}\n`, "utf8");
}

export function finish(outputPath?: string): void {
  const target = outputPath ?? defaultOutputPath;
  if (target) {
    writeMeta(target);
  }
}

function canonicalJson(value: unknown): string {
  return JSON.stringify(value);
}

function compareCodePoints(a: string, b: string): number {
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    const ca = a.codePointAt(i)!;
    const cb = b.codePointAt(j)!;
    if (ca !== cb) return ca < cb ? -1 : 1;
    i += ca > 0xffff ? 2 : 1;
    j += cb > 0xffff ? 2 : 1;
  }
  return a.length - b.length;
}

function bytesToHex(bytes: Uint8Array): string {
  let out = "";
  for (let i = 0; i < bytes.length; i++) {
    out += bytes[i]!.toString(16).padStart(2, "0");
  }
  return out;
}

function formatJsNumber(n: number): unknown {
  if (!Number.isFinite(n)) {
    if (Number.isNaN(n)) return "nan";
    return n < 0 ? "-inf" : "inf";
  }
  const raw = (JSON as unknown as { rawJSON?: (text: string) => unknown }).rawJSON;
  if (Object.is(n, -0)) return raw ? raw("-0.0") : -0;
  const absN = Math.abs(n);
  if (Number.isInteger(n) && !Number.isSafeInteger(n) && absN < 1e21 && raw) {
    return raw(BigInt(n).toString());
  }
  // Match Python repr(float): shortest round-trip, scientific notation when exp < -4 or exp >= 16, 2-digit padded exponent.
  if (raw && (absN >= 1e16 || (n !== 0 && absN < 1e-4))) {
    const sign = n < 0 ? "-" : "";
    const absS = String(absN);
    const eMatch = /^(\d+(?:\.\d+)?)e([+-])(\d+)$/.exec(absS);
    if (eMatch) {
      const exp = eMatch[3]!.length < 2 ? eMatch[3]!.padStart(2, "0") : eMatch[3]!;
      return raw(`${sign}${eMatch[1]}e${eMatch[2]}${exp}`);
    }
    const dotIdx = absS.indexOf(".");
    const allDigits = dotIdx >= 0 ? absS.slice(0, dotIdx) + absS.slice(dotIdx + 1) : absS;
    let exp = dotIdx >= 0 ? dotIdx - 1 : allDigits.length - 1;
    let lead = 0;
    while (lead < allDigits.length && allDigits[lead] === "0") {
      lead += 1;
      exp -= 1;
    }
    const digits = allDigits.slice(lead).replace(/0+$/, "") || "0";
    const mant = digits.length === 1 ? digits : `${digits[0]}.${digits.slice(1)}`;
    const expSign = exp >= 0 ? "+" : "-";
    const padExp = String(Math.abs(exp)).padStart(2, "0");
    return raw(`${sign}${mant}e${expSign}${padExp}`);
  }
  return n;
}

export function serialize(
  value: unknown,
  maxDepth: number = defaultMaxDepth,
  depth: number = 0,
  seen: Set<object> = new Set(),
): unknown {
  if (value === null || value === undefined) return null;
  const t = typeof value;
  if (t === "boolean" || t === "string") return value;
  if (t === "number") return formatJsNumber(value as number);
  if (t === "bigint") return { __type__: "bigint", value: (value as bigint).toString() };
  if (t !== "object") return String(value);

  const obj = value as object;
  if (obj instanceof Uint8Array) {
    return { __type__: "bytes", hex: bytesToHex(obj) };
  }
  if (obj instanceof Date) {
    return { __type__: "Date", iso: obj.toISOString() };
  }

  // Built-ins use the Python type names capture_py.py writes, so cut-off markers match across sides.
  const jsName = obj.constructor?.name || "Object";
  const typeName = ({ Object: "dict", Map: "dict", Array: "list", Set: "set" } as Record<string, string>)[jsName] ?? jsName;
  if (seen.has(obj)) return `<cycle:${typeName}>`;
  if (depth >= maxDepth) return `<max_depth:${typeName}>`;

  const nextSeen = new Set(seen);
  nextSeen.add(obj);
  const nextDepth = depth + 1;

  if (Array.isArray(obj)) {
    return obj.map((item) => serialize(item, maxDepth, nextDepth, nextSeen));
  }
  if (obj instanceof Set) {
    const items = Array.from(obj, (item) => serialize(item, maxDepth, nextDepth, nextSeen));
    items.sort((a, b) => compareCodePoints(canonicalJson(a), canonicalJson(b)));
    return items;
  }
  if (obj instanceof Map) {
    const entries = Array.from(obj.entries()).map(([k, v]) => [String(k), v] as const);
    entries.sort((a, b) => compareCodePoints(a[0], b[0]));
    const out: Record<string, unknown> = {};
    for (const [k, v] of entries) {
      out[k] = serialize(v, maxDepth, nextDepth, nextSeen);
    }
    return out;
  }

  const record = obj as Record<string, unknown>;
  const proto = Object.getPrototypeOf(obj);
  const isPlain = proto === null || proto === Object.prototype;
  const keys = Object.keys(record);
  if (!isPlain && !keys.includes("__type__")) {
    keys.push("__type__");
  }
  keys.sort(compareCodePoints);

  const out: Record<string, unknown> = {};
  for (const k of keys) {
    if (k === "__type__" && !isPlain && !(k in record)) {
      out[k] = jsName;
    } else {
      out[k] = serialize(record[k], maxDepth, nextDepth, nextSeen);
    }
  }
  return out;
}

function numberCheckpoints(events: CheckpointEvent[]): CheckpointEvent[] {
  const totals = new Map<string, number>();
  for (const ev of events) {
    totals.set(ev.name, (totals.get(ev.name) ?? 0) + 1);
  }
  const seen = new Map<string, number>();
  return events.map((ev) => {
    const total = totals.get(ev.name) ?? 0;
    let finalName = ev.name;
    if (total > 1) {
      const n = (seen.get(ev.name) ?? 0) + 1;
      seen.set(ev.name, n);
      finalName = `${ev.name}#${n}`;
    }
    const out: CheckpointEvent = { depth: ev.depth, name: finalName, value: ev.value, error: ev.error };
    if (ev.isolated === true) {
      out.isolated = true;
    } else if (ev.isolated === false) {
      out.isolated = false;
      if (ev.isolated_reason !== undefined) out.isolated_reason = ev.isolated_reason;
    }
    if (ev.view === true) {
      out.view = true;
    }
    return out;
  });
}

// The error text the format records: "<Type>: <message>" with the message trimmed, or just
// "<Type>" when the message is empty. Name the error class after the old side's error type.
export function errorText(err: unknown): string {
  const e = err as { name?: unknown; message?: unknown };
  // A subclass keeps name "Error" unless it sets one; fall back to the class name, as Python reports its type.
  const ctor = (err as { constructor?: { name?: unknown } })?.constructor?.name;
  const own = typeof e?.name === "string" && e.name ? e.name : "Error";
  const name = own === "Error" && typeof ctor === "string" && ctor ? ctor : own;
  const msg = typeof e?.message === "string" ? e.message.trim() : String(err).trim();
  return msg ? `${name}: ${msg}` : name;
}

function parsePerturbSpec(
  spec: string | null | undefined,
  names: ReadonlySet<string> = new Set(),
): { name: string; occ: number | null } | null {
  if (!spec || !spec.trim()) return null;
  const raw = spec.trim();
  if (names.has(raw)) return { name: raw, occ: null };
  const split = splitCallSuffix(raw);
  if (split && split.base.length > 0) {
    const occ = Number.parseInt(split.occStr, 10);
    if (occ >= 1) return { name: split.base, occ };
  }
  return { name: raw, occ: null };
}

function activePerturbSpec(): { name: string; occ: number | null } | null {
  const raw = perturbOverride !== undefined ? perturbOverride : process.env.CHECKPOINTS_PERTURB;
  return parsePerturbSpec(raw, contractNames);
}

export function perturbSerialized(value: unknown): unknown {
  if (value === null || value === undefined) return "__perturbed__";
  const t = typeof value;
  if (t === "boolean") return !(value as boolean);
  if (t === "number") {
    return formatJsNumber((value as number) + 1);
  }
  if (t === "string") return `${value as string}x`;
  if (Array.isArray(value)) return value.length ? value.slice(0, -1) : ["__perturbed__"];
  if (t === "object") {
    const isRaw = (JSON as unknown as { isRawJSON?: (v: unknown) => boolean }).isRawJSON;
    const raw = (JSON as unknown as { rawJSON?: (text: string) => unknown }).rawJSON;
    if (isRaw && raw && isRaw(value)) {
      const text = JSON.stringify(value);
      if (/^-?\d+$/.test(text)) {
        return raw((BigInt(text) + 1n).toString());
      }
      return formatJsNumber(Number(text) + 1);
    }
    const rec = value as Record<string, unknown>;
    const keys = Object.keys(rec).sort(compareCodePoints);
    if (!keys.length) return { __perturbed__: 1 };
    const dropKey = keys[keys.length - 1]!;
    const out: Record<string, unknown> = {};
    for (const k of keys) {
      if (k !== dropKey) out[k] = rec[k];
    }
    return out;
  }
  return "__perturbed__";
}

function perturbLive(value: unknown): { ok: true; value: unknown } | { ok: false } {
  const t = typeof value;
  if (t === "boolean") return { ok: true, value: !(value as boolean) };
  if (t === "number") {
    const n = value as number;
    if (!Number.isFinite(n)) return { ok: false };
    return { ok: true, value: n + 1 };
  }
  if (t === "string") return { ok: true, value: `${value as string}x` };
  if (Array.isArray(value)) {
    return { ok: true, value: value.length ? value.slice(0, -1) : ["__perturbed__"] };
  }
  if (value !== null && t === "object") {
    const proto = Object.getPrototypeOf(value);
    if (proto === null || proto === Object.prototype) {
      const rec = value as Record<string, unknown>;
      const keys = Object.keys(rec).sort(compareCodePoints);
      if (!keys.length) return { ok: true, value: { __perturbed__: 1 } };
      const dropKey = keys[keys.length - 1]!;
      const out: Record<string, unknown> = {};
      for (const k of keys) {
        if (k !== dropKey) out[k] = rec[k];
      }
      return { ok: true, value: out };
    }
  }
  return { ok: false };
}

export function begin(id: string): void {
  currentId = id;
  rowEntryConfirmedValue = null;
  currentEvents = [];
  currentCallCounts = new Map();
  currentHasError = false;
  currentDepth = 0;
  currentNested = false;
}

export function hasError(): boolean {
  return currentHasError;
}

export function isPlainJsonValue(value: unknown): boolean {
  if (value === null || typeof value === "boolean" || typeof value === "number") return true;
  if (typeof value === "string") {
    return !value.startsWith("<cycle:") && !value.startsWith("<max_depth:");
  }
  if (Array.isArray(value)) return value.every((v) => isPlainJsonValue(v));
  if (typeof value === "object") {
    const rec = value as Record<string, unknown>;
    if ("__type__" in rec) return false;
    return Object.values(rec).every((v) => isPlainJsonValue(v));
  }
  return false;
}

export interface OldStageLookup {
  ok: boolean;
  value?: unknown;
  reason?: string;
}

export interface OldCapture {
  byId: Map<string, CheckpointEvent[]>;
  get(id: string, stageName: string): OldStageLookup;
}

export function loadOldCapture(path: string, contractPath?: string): OldCapture {
  const byId = new Map<string, CheckpointEvent[]>();
  const raw = fs.readFileSync(path, "utf8").split("\n");
  for (const line of raw) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const rec = JSON.parse(trimmed) as CaptureRecord;
    byId.set(rec.id, Array.isArray(rec.checkpoints) ? rec.checkpoints : []);
  }
  let viewOrIgnore = viewOrIgnoreByName;
  let names: ReadonlySet<string> = contractNames;
  if (contractPath) {
    const parsed = JSON.parse(fs.readFileSync(contractPath, "utf8")) as Record<string, unknown>;
    names = validateContractNames(parsed, contractPath);
    viewOrIgnore = extractViewOrIgnore(parsed);
  }
  return {
    byId,
    get(id: string, stageName: string): OldStageLookup {
      const base = stageBase(stageName, names);
      const blocked = viewOrIgnore.get(base);
      if (blocked) return { ok: false, reason: blocked };
      const cps = byId.get(id);
      if (!cps) return { ok: false, reason: "input id not found in old capture" };
      const cp = cps.find((c) => c.name === stageName);
      if (!cp) return { ok: false, reason: `stage ${stageName} not found in old capture` };
      if (cp.error) return { ok: false, reason: "previous checkpoint errored" };
      if (cp.view === true) {
        return { ok: false, reason: "previous checkpoint is recorded through a view or ignore, not its real value" };
      }
      if (!isPlainJsonValue(cp.value)) return { ok: false, reason: "previous value is not plain JSON data" };
      return { ok: true, value: structuredClone(cp.value) };
    },
  };
}

export function stage<T>(name: string, fn: () => T, opts?: CheckpointOptions<T>): T {
  if (currentId === null) {
    throw new Error("stage() called before begin(id)");
  }
  const depth = currentDepth;
  if (depth > 0) currentNested = true;
  currentDepth += 1;
  let exited = false;
  try {
    const value = fn();
    currentDepth -= 1;
    exited = true;
    if (!isolatedMode && currentHasError) {
      return value;
    }
    return recordCheckpoint(name, value, null, opts, depth);
  } catch (err) {
    if (!exited) currentDepth -= 1;
    if (isolatedMode || !currentHasError) {
      recordCheckpoint(name, null as unknown as T, errorText(err), opts, depth);
    }
    throw err;
  }
}

export function checkpoint<T>(
  name: string,
  value: T,
  error: string | null = null,
  opts?: CheckpointOptions<T>,
): T {
  const depth = currentDepth;
  if (depth > 0) currentNested = true;
  return recordCheckpoint(name, value, error, opts, depth);
}

function recordCheckpoint<T>(
  name: string,
  value: T,
  error: string | null,
  opts: CheckpointOptions<T> | undefined,
  depth: number,
): T {
  if (currentId === null) {
    throw new Error("checkpoint() called before begin(id)");
  }
  const isoFlag = opts?.isolated;
  const unisolated = isoFlag === false;
  const isoReason = opts?.isolatedReason ?? "not isolated";
  if (error) {
    const occ = (currentCallCounts.get(name) ?? 0) + 1;
    currentCallCounts.set(name, occ);
    if (unisolated && !notIsolatedByName.has(name)) {
      notIsolatedByName.set(name, isoReason);
    }
    currentHasError = true;
    const ev: CheckpointEvent = { depth, name, value: null, error };
    if (isoFlag === true) {
      ev.isolated = true;
    } else if (unisolated) {
      ev.isolated = false;
      ev.isolated_reason = isoReason;
    }
    currentEvents.push(ev);
    return value;
  }
  const patterns = ignoreByName.get(name);
  const viewFn = opts?.view;
  // Evaluate view() and serialize() before bumping currentCallCounts so a throw inside stage() is counted once.
  const cleanSerialized = applyIgnore(serialize(viewFn ? viewFn(value) : value, defaultMaxDepth), patterns);
  const occ = (currentCallCounts.get(name) ?? 0) + 1;
  currentCallCounts.set(name, occ);
  if (unisolated && !notIsolatedByName.has(name)) {
    notIsolatedByName.set(name, isoReason);
  }
  let recorded = cleanSerialized;
  let returned: T = value;
  const spec = activePerturbSpec();
  if (spec && spec.name === name && (spec.occ === null || spec.occ === occ)) {
    if (viewFn) {
      recorded = perturbSerialized(cleanSerialized);
      perturbMode = "recorded";
    } else {
      const live = perturbLive(value);
      if (live.ok) {
        const liveSerialized = applyIgnore(serialize(live.value, defaultMaxDepth), patterns);
        if (canonicalJson(liveSerialized) !== canonicalJson(cleanSerialized)) {
          recorded = liveSerialized;
          returned = live.value as T;
          if (perturbMode !== "recorded") perturbMode = "live";
        } else {
          recorded = perturbSerialized(cleanSerialized);
          perturbMode = "recorded";
        }
      } else {
        recorded = perturbSerialized(cleanSerialized);
        perturbMode = "recorded";
      }
    }
  }
  const ev: CheckpointEvent = {
    depth,
    name,
    value: recorded,
    error: null,
  };
  if (isoFlag === true) {
    ev.isolated = true;
  } else if (unisolated) {
    ev.isolated = false;
    ev.isolated_reason = isoReason;
  }
  if (viewFn) {
    ev.view = true;
  }
  currentEvents.push(ev);
  return returned;
}

export function end(outputPath?: string): string {
  if (currentId === null) {
    throw new Error("end() called before begin(id)");
  }
  const numbered = numberCheckpoints(currentEvents);
  const record: CaptureRecord = {
    checkpoints: numbered.map((ev) => {
      const item: Record<string, unknown> = { depth: ev.depth, error: ev.error };
      if (ev.isolated === true) {
        item.isolated = true;
      } else if (ev.isolated === false) {
        item.isolated = false;
        if (ev.isolated_reason !== undefined) item.isolated_reason = ev.isolated_reason;
      }
      item.name = ev.name;
      item.value = ev.value;
      if (ev.view === true) {
        item.view = true;
      }
      return item as unknown as CheckpointEvent;
    }),
    id: currentId,
  };
  if (currentNested) {
    record.nested = true;
  }
  const line = `${canonicalJson(record)}\n`;
  const target = outputPath ?? defaultOutputPath;
  recordCount += 1;
  if (target) {
    // The first record this process writes to a file replaces it, so a rerun never mixes in an old capture.
    const resolvedTarget = targetKey(target);
    if (startedTargets.has(resolvedTarget)) {
      fs.appendFileSync(target, line, "utf8");
    } else {
      fs.writeFileSync(target, line, "utf8");
      startedTargets.add(resolvedTarget);
    }
    writeMeta(target);
  } else {
    process.stdout.write(line);
  }
  lastId = currentId;
  currentId = null;
  currentEvents = [];
  currentDepth = 0;
  currentNested = false;
  return line;
}
