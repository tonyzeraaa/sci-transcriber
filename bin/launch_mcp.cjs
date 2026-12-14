#!/usr/bin/env node
"use strict";

/**
 * launch_mcp.cjs
 * Cross-platform zero-dependency launcher for the Sci-Transcriber Stdio MCP Server.
 * - Runs under Antigravity's bundled `agy-node` (no global Node.js required) or standard `node`.
 * - Derives PLUGIN_ROOT strictly from `__dirname` (immune to unexpanded template variables).
 * - Resolves a real Python 3.10+ interpreter (avoiding the broken Windows Store python.exe alias),
 *   preferring an environment with `pymupdf` already installed, or falling back gracefully so the
 *   MCP server still starts and reports missing dependencies in the Studio UI.
 */

const fs = require("fs");
const os = require("os");
const path = require("path");
const { spawn, spawnSync } = require("child_process");

const PLUGIN_ROOT = path.resolve(__dirname, "..");
const SRC_DIR = path.join(PLUGIN_ROOT, "src");
const IS_WIN = process.platform === "win32";

function isValidPathValue(val) {
  return typeof val === "string" && val.trim().length > 0 && !val.includes("${");
}

function getDefaultDataDir() {
  if (IS_WIN) {
    const base = process.env.LOCALAPPDATA || path.join(os.homedir(), "AppData", "Local");
    return path.join(base, "sci-transcriber");
  }
  if (process.platform === "darwin") {
    return path.join(os.homedir(), "Library", "Application Support", "sci-transcriber");
  }
  const base = process.env.XDG_CACHE_HOME || path.join(os.homedir(), ".cache");
  return path.join(base, "sci-transcriber");
}

function parseArgs(argv) {
  let dataDir = null;
  let workspaceDir = null;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg.startsWith("--data-dir=")) {
      dataDir = arg.slice("--data-dir=".length);
    } else if (arg === "--data-dir" && i + 1 < argv.length) {
      dataDir = argv[++i];
    } else if (arg.startsWith("--workspace-dir=")) {
      workspaceDir = arg.slice("--workspace-dir=".length);
    } else if (arg === "--workspace-dir" && i + 1 < argv.length) {
      workspaceDir = argv[++i];
    }
  }
  if (!isValidPathValue(dataDir)) {
    dataDir = isValidPathValue(process.env.SCI_TRANSCRIBER_DATA_DIR)
      ? process.env.SCI_TRANSCRIBER_DATA_DIR
      : isValidPathValue(process.env.PLUGIN_DATA)
        ? process.env.PLUGIN_DATA
        : getDefaultDataDir();
  }
  if (!isValidPathValue(workspaceDir)) {
    workspaceDir = null;
  }
  return { dataDir, workspaceDir };
}

function probePython(cmd, prefixArgs) {
  const probeCode =
    "import sys; assert sys.version_info >= (3, 10); " +
    "has_deps = True\n" +
    "try:\n" +
    "    import pymupdf, cv2, numpy, PIL, markdown\n" +
    "except Exception:\n" +
    "    has_deps = False\n" +
    "print('OK_DEPS' if has_deps else 'OK_BARE')";

  try {
    const res = spawnSync(cmd, [...prefixArgs, "-c", probeCode], {
      stdio: ["ignore", "pipe", "pipe"],
      encoding: "utf8",
      timeout: 8000,
      windowsHide: true,
    });
    if (res.error || res.status !== 0) {
      return null;
    }
    const out = (res.stdout || "").trim();
    if (out.includes("OK_DEPS")) return { cmd, prefixArgs, hasDeps: true };
    if (out.includes("OK_BARE")) return { cmd, prefixArgs, hasDeps: false };
    return null;
  } catch (_err) {
    return null;
  }
}

function findPythonInterpreter() {
  const candidates = [];

  if (isValidPathValue(process.env.SCI_TRANSCRIBER_PYTHON)) {
    candidates.push([process.env.SCI_TRANSCRIBER_PYTHON.trim(), []]);
  }

  const localVenvPy = IS_WIN
    ? path.join(PLUGIN_ROOT, ".venv", "Scripts", "python.exe")
    : path.join(PLUGIN_ROOT, ".venv", "bin", "python");
  if (fs.existsSync(localVenvPy)) {
    candidates.push([localVenvPy, []]);
  }

  if (IS_WIN) {
    candidates.push(["py", ["-3"]]);
    candidates.push(["python3", []]);
    candidates.push(["python", []]);
  } else {
    candidates.push(["python3", []]);
    candidates.push(["python", []]);
  }

  let bareFallback = null;
  for (const [cmd, prefixArgs] of candidates) {
    const result = probePython(cmd, prefixArgs);
    if (!result) continue;
    if (result.hasDeps) return result;
    if (!bareFallback) bareFallback = result;
  }

  if (bareFallback) {
    return bareFallback;
  }

  // Last-resort check for `uv run` if installed
  const uvProbe = spawnSync("uv", ["--version"], {
    stdio: ["ignore", "pipe", "pipe"],
    encoding: "utf8",
    timeout: 5000,
    windowsHide: true,
  });
  if (!uvProbe.error && uvProbe.status === 0) {
    return {
      cmd: "uv",
      prefixArgs: ["run", "--quiet", "--project", PLUGIN_ROOT, "python"],
      hasDeps: true,
    };
  }

  return null;
}

function main() {
  const { dataDir, workspaceDir } = parseArgs(process.argv.slice(2));
  const interp = findPythonInterpreter();

  if (!interp) {
    process.stderr.write(
      "[sci-transcriber] ERROR: Python 3.10+ interpreter not found. " +
        "Install Python 3.10+ (https://www.python.org/downloads/) or set SCI_TRANSCRIBER_PYTHON.\n"
    );
    process.exit(1);
  }

  const env = { ...process.env };
  const sep = IS_WIN ? ";" : ":";
  env.PYTHONPATH = env.PYTHONPATH ? `${SRC_DIR}${sep}${env.PYTHONPATH}` : SRC_DIR;
  env.PYTHONUTF8 = "1";
  env.PYTHONIOENCODING = "utf-8";
  env.SCI_TRANSCRIBER_DATA_DIR = dataDir;

  const pyArgs = [
    ...interp.prefixArgs,
    "-u",
    "-m",
    "sci_transcriber.mcp_server",
    "--data-dir",
    dataDir,
  ];
  if (workspaceDir) {
    pyArgs.push("--workspace-dir", workspaceDir);
  }

  const child = spawn(interp.cmd, pyArgs, {
    stdio: "inherit",
    env,
    windowsHide: true,
  });

  const forwardSignal = (sig) => {
    try {
      child.kill(sig);
    } catch (_err) {
      // ignore
    }
  };
  process.on("SIGINT", () => forwardSignal("SIGINT"));
  process.on("SIGTERM", () => forwardSignal("SIGTERM"));

  child.on("error", (err) => {
    process.stderr.write(`[sci-transcriber] Failed to spawn MCP server: ${err.message}\n`);
    process.exit(1);
  });

  child.on("exit", (code, signal) => {
    if (signal) {
      process.exit(1);
    }
    process.exit(typeof code === "number" ? code : 0);
  });
}

main();
