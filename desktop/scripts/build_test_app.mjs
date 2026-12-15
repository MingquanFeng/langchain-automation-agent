import { cp, lstat, mkdir, rm } from "node:fs/promises";
import { execFile } from "node:child_process";
import { homedir, platform } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const runFile = promisify(execFile);

const testAppName = "阿序测试版 · Axu Test.app";
const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const buildOutput = path.join(
  desktopDir,
  "src-tauri",
  "target",
  "release",
  "bundle",
  "macos",
  testAppName,
);
const testBuildDir = path.join(homedir(), "Documents", "AXU", "test-builds");
const testDestination = path.join(testBuildDir, testAppName);

if (platform() !== "darwin") {
  console.log("独立测试版桌面 App 仅支持 macOS。");
  process.exit(0);
}

const npmCmd = process.platform === "win32" ? "npm.cmd" : "npm";
const env = {
  ...process.env,
  PATH: `${path.join(homedir(), ".cargo", "bin")}:${process.env.PATH || ""}`,
};

// 1. 先构建最新 Python sidecar（与正式版共享可信构建流程，但不触发 postbuild）。
await runFile(npmCmd, ["run", "build:runtime"], { cwd: desktopDir, env });

// 2. 使用独立标识 com.fmq.automationagent.test 构建测试 App，不覆盖桌面正式版。
await runFile(
  "npx",
  ["tauri", "build", "--config", "src-tauri/tauri.test.conf.json"],
  { cwd: desktopDir, env },
);

await lstat(buildOutput);
await mkdir(testBuildDir, { recursive: true });
await rm(testDestination, { recursive: true, force: true });
await cp(buildOutput, testDestination, { recursive: true, preserveTimestamps: true });

await runFile("codesign", ["--force", "--sign", "-", testDestination]);
await runFile("codesign", ["--verify", "--deep", "--strict", testDestination]);

console.log(`已生成独立测试版 App（未触碰桌面正式版）：${testDestination}`);
