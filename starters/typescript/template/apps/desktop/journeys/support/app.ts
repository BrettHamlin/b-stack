// Launches the built app for a journey and records evidence (screenshots) under .build/evidence/. Journeys see the
// app only as a Screen: elements are found by the typed identifiers in contracts, never by text, role or selector.
import * as NodeChild from "node:child_process";
import * as NodeCrypto from "node:crypto";
import * as NodeFsSync from "node:fs";
import * as NodeFs from "node:fs/promises";
import * as NodeModule from "node:module";
import * as NodePath from "node:path";
import { setTimeout as delay } from "node:timers/promises";

import type { UiId } from "@app/contracts";
import { _electron, type ElectronApplication, type Locator, type Page } from "playwright-core";
import { onTestFinished } from "vite-plus/test";

const DESKTOP = NodePath.resolve(import.meta.dirname, "../..");
const PROJECT = NodePath.resolve(DESKTOP, "../..");
const CLOSE_TIMEOUT_MS = 5_000;
// Where screenshots go: the verify gate's folder, or another one scripts/package.py names per package.
const EVIDENCE = process.env["BSTACK_EVIDENCE"] ?? NodePath.join(PROJECT, ".build/evidence/latest");

/** The app to launch: the packaged app if $BSTACK_PACKAGED_APP names one (scripts/package.py), else the built one. */
export const command = async (data: string): Promise<{ readonly executablePath: string; readonly args: Array<string> }> => {
  const packaged = process.env["BSTACK_PACKAGED_APP"];
  if (packaged) return { executablePath: packaged, args: ["--data", data] };
  const require = NodeModule.createRequire(import.meta.url);
  const folder = NodePath.dirname(require.resolve("electron/package.json"));
  const relative = (await NodeFs.readFile(NodePath.join(folder, "path.txt"), "utf8")).trim();
  return { executablePath: NodePath.join(folder, "dist", relative), args: [NodePath.join(DESKTOP, "dist/main.cjs"), "--data", data] };
};

/** A new, empty folder for one journey's data. */
export const dataFolder = async (journey: string): Promise<string> => {
  const folder = NodePath.join(PROJECT, ".build/journeys", journey);
  await NodeFs.rm(folder, { recursive: true, force: true });
  await NodeFs.mkdir(folder, { recursive: true });
  return folder;
};

/** Run `body` while `folder` can't be written, then make it writable again. */
export const whileReadOnly = async <A>(folder: string, body: () => Promise<A>): Promise<A> => {
  await NodeFs.chmod(folder, 0o555);
  try {
    return await body();
  } finally {
    await NodeFs.chmod(folder, 0o755);
  }
};

/** The running app, as a journey sees it. */
export interface Screen {
  /** Type into the element. */
  readonly fill: (id: UiId, text: string) => Promise<void>;
  /** Click the element once it's enabled. */
  readonly click: (id: UiId) => Promise<void>;
  /** Wait until the element contains `text` exactly (itself or a descendant). */
  readonly waitForText: (id: UiId, text: string) => Promise<void>;
  /** The text of each of the element's children, in order. */
  readonly lines: (id: UiId) => Promise<ReadonlyArray<string>>;
  /** Save a screenshot as evidence, named for what it shows. */
  readonly checkpoint: (label: string) => Promise<void>;
  readonly close: () => Promise<void>;
}

const find = (page: Page, id: UiId): Locator => page.getByTestId(id.value);

const killPid = (pid: number): void => {
  try {
    process.kill(pid, "SIGKILL");
  } catch {
    // Already exited.
  }
};

/** The pid on a `ps -o pid=,command=` line whose environment carries `tagged`, or undefined. */
const taggedPsPid = (line: string, tagged: RegExp): number | undefined => {
  const trimmed = line.trim();
  const space = trimmed.indexOf(" ");
  if (space <= 0) return undefined;
  const pid = Number.parseInt(trimmed.slice(0, space), 10);
  const rest = trimmed.slice(space + 1);
  return pid > 1 && pid !== process.pid && tagged.test(rest) ? pid : undefined;
};

const killTaggedDarwin = (marker: string, uid: number): void => {
  const res = NodeChild.spawnSync("/bin/ps", ["-E", "-u", String(uid), "-ww", "-o", "pid=,command="], {
    encoding: "utf8",
  });
  for (const line of (res.stdout ?? "").split("\n")) {
    const pid = taggedPsPid(line, new RegExp(`(?:^|\\s)${marker}(?:\\s|$)`));
    if (pid !== undefined) killPid(pid);
  }
};

const killTaggedLinux = (marker: string): void => {
  for (const name of NodeFsSync.readdirSync("/proc")) {
    if (!/^\d+$/.test(name)) continue;
    const pid = Number.parseInt(name, 10);
    if (pid <= 1 || pid === process.pid) continue;
    try {
      const entries = NodeFsSync.readFileSync(`/proc/${pid}/environ`, "utf8").split("\0");
      if (entries.includes(marker)) process.kill(pid, "SIGKILL");
    } catch {
      // Unreadable or already exited.
    }
  }
};

const killTaggedDescendants = (launchId: string): void => {
  const marker = `BSTACK_LAUNCH_ID=${launchId}`;
  if (process.platform === "darwin" && process.getuid !== undefined) {
    killTaggedDarwin(marker, process.getuid());
  } else if (process.platform === "linux") {
    killTaggedLinux(marker);
  }
};

const forceKill = (child: ReturnType<ElectronApplication["process"]>, launchId?: string): void => {
  if (child.exitCode === null && child.signalCode === null) {
    if (process.platform !== "win32" && child.pid !== undefined) {
      try {
        process.kill(-child.pid, "SIGKILL");
      } catch {
        // Process group already exited.
      }
    }
    child.kill("SIGKILL");
  }
  if (launchId !== undefined) {
    killTaggedDescendants(launchId);
  }
  // Release every stdio pipe (including Playwright's CDP FDs 3 and 4) so an escaped descendant cannot keep Node alive.
  for (const stream of child.stdio) {
    stream?.destroy();
  }
  child.unref();
};

/** Close `app` within 5s, then SIGKILL its POSIX process group and any `launchId`-tagged helpers. */
export const closeApp = async (
  app: ElectronApplication,
  child: ReturnType<ElectronApplication["process"]>,
  launchId?: string,
): Promise<void> => {
  const timer = new AbortController();
  try {
    await Promise.race([
      app.close().catch(() => undefined),
      delay(CLOSE_TIMEOUT_MS, undefined, { signal: timer.signal }).catch(() => undefined),
    ]);
  } finally {
    timer.abort();
    forceKill(child, launchId);
  }
};

/** Copy `process.env` with `BSTACK_LAUNCH_ID` set so teardown can reap same-launch helpers even if the parent exits. */
export const launchEnv = (launchId: string): Record<string, string> => {
  const env: Record<string, string> = { BSTACK_LAUNCH_ID: launchId };
  for (const [key, value] of Object.entries(process.env)) {
    if (value !== undefined) env[key] = value;
  }
  return env;
};

/** Start the app on `data`, the way a user would open it. */
export const launch = async (journey: string, data: string): Promise<Screen> => {
  const launchId = NodeCrypto.randomUUID();
  const app: ElectronApplication = await _electron.launch({ ...(await command(data)), cwd: DESKTOP, env: launchEnv(launchId) });
  const child = app.process();
  let closing: Promise<void> | undefined;
  const close = (): Promise<void> => {
    closing ??= closeApp(app, child, launchId);
    return closing;
  };
  onTestFinished(close);
  try {
    const page = await app.firstWindow();
    await page.waitForLoadState("domcontentloaded");
    const folder = NodePath.join(EVIDENCE, journey);
    await NodeFs.mkdir(folder, { recursive: true });
    let count = (await NodeFs.readdir(folder)).length;
    return {
      fill: (id, text) => find(page, id).fill(text),
      click: (id) => find(page, id).click(),
      waitForText: (id, text) => find(page, id).getByText(text, { exact: true }).first().waitFor(),
      lines: (id) => find(page, id).locator(":scope > *").allInnerTexts(),
      checkpoint: async (label) => {
        count += 1;
        await page.screenshot({ path: NodePath.join(folder, `${String(count).padStart(2, "0")}-${label}.png`) });
      },
      close,
    };
  } catch (error) {
    await close();
    throw error;
  }
};
