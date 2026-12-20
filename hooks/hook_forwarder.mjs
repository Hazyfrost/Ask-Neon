#!/usr/bin/env node
// Lightweight Node.js stdlib hook forwarder for AG Advisor (R6).
// Reads one hook JSON payload from stdin, POSTs it to the local daemon using
// runtime.json credentials, and always exits 0 with "{}" on stdout.

import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";

const MAX_STDIN_BYTES = 2 * 1024 * 1024;
const FALLBACK_TIMEOUT_MS = 1500;
const LOCAL_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

let finished = false;
let tokenForRedaction = "";
let fallbackTimer = null;

function redact(text) {
  let out = String(text == null ? "" : text);
  if (tokenForRedaction) {
    out = out.split(tokenForRedaction).join("[REDACTED]");
  }
  return out.replace(/(Bearer\s+)[A-Za-z0-9._~+\/-]+/gi, "$1[REDACTED]").slice(0, 500);
}

function logBestEffort(message, runtimePath) {
  try {
    const explicit = process.env.AG_ADVISOR_HOOK_LOG;
    const logPath = explicit && explicit.trim()
      ? explicit.trim()
      : path.join(path.dirname(runtimePath || path.join(process.env.AG_ADVISOR_HOME || path.join(os.homedir(), ".ag-advisor"), "runtime.json")), "hook_forwarder.log");
    const line = `${new Date().toISOString()} ${redact(message)}\n`;
    fs.appendFileSync(logPath, line, { encoding: "utf8" });
  } catch (e) {}
}

function finish() {
  if (finished) return;
  finished = true;
  if (fallbackTimer) {
    try { clearTimeout(fallbackTimer); } catch (e) {}
  }
  try {
    fs.writeSync(1, "{}\n");
  } catch (e) {
    try { process.stdout.write("{}\n"); } catch (_) {}
  }
  process.exit(0);
}

function resolveRuntimePath() {
  const explicit = process.env.AG_ADVISOR_RUNTIME_PATH;
  if (typeof explicit === "string" && explicit.trim()) return explicit.trim();
  const home = process.env.AG_ADVISOR_HOME;
  const baseDir = home && home.trim() ? home.trim() : path.join(os.homedir(), ".ag-advisor");
  return path.join(baseDir, "runtime.json");
}

function readRuntime(runtimePath) {
  let raw;
  try {
    raw = fs.readFileSync(runtimePath, "utf8");
  } catch (e) {
    logBestEffort(`runtime_read_error: ${e && e.code ? e.code : e}`, runtimePath);
    return null;
  }
  let data;
  try {
    data = JSON.parse(raw);
  } catch (e) {
    logBestEffort("runtime_json_error", runtimePath);
    return null;
  }
  if (!data || typeof data !== "object") {
    logBestEffort("runtime_invalid", runtimePath);
    return null;
  }
  const token = typeof data.local_token === "string" && data.local_token
    ? data.local_token
    : typeof data.token === "string" && data.token
      ? data.token
      : "";
  if (!token) {
    logBestEffort("runtime_missing_token", runtimePath);
    return null;
  }
  tokenForRedaction = token;
  const rawHost = typeof data.host === "string" && data.host.trim() ? data.host.trim().toLowerCase() : "127.0.0.1";
  if (!LOCAL_HOSTS.has(rawHost)) {
    logBestEffort(`runtime_non_local_host: ${rawHost}`, runtimePath);
    return null;
  }
  const portValue = data.local_port !== undefined ? data.local_port : data.port;
  const port = typeof portValue === "number" ? portValue : Number(portValue);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    logBestEffort("runtime_invalid_port", runtimePath);
    return null;
  }
  return { port, token };
}

function readStdin() {
  return new Promise((resolve) => {
    const chunks = [];
    let total = 0;
    let overflow = false;
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      if (overflow) return resolve({ overflow: true, text: "" });
      resolve({ overflow: false, text: Buffer.concat(chunks).toString("utf8") });
    };
    try {
      process.stdin.on("data", (chunk) => {
        const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk));
        total += buf.length;
        if (total > MAX_STDIN_BYTES) {
          overflow = true;
          chunks.length = 0;
          return;
        }
        chunks.push(buf);
      });
      process.stdin.on("end", done);
      process.stdin.on("error", done);
    } catch (e) {
      done();
    }
    setTimeout(done, 600);
  });
}

function forward(runtimePath, runtime, bodyText) {
  return new Promise((resolve) => {
    let body = bodyText && bodyText.trim() ? bodyText.trim() : "{}";
    const payload = Buffer.from(body, "utf8");
    let done = false;
    const complete = (errMessage) => {
      if (done) return;
      done = true;
      if (errMessage) logBestEffort(errMessage, runtimePath);
      resolve();
    };
    let req;
    try {
      req = http.request(
        {
          host: "127.0.0.1",
          port: runtime.port,
          path: "/api/hooks/event",
          method: "POST",
          headers: {
            Host: `127.0.0.1:${runtime.port}`,
            Authorization: `Bearer ${runtime.token}`,
            "Content-Type": "application/json",
            Accept: "application/json",
            "Content-Length": payload.length,
            Connection: "close",
          },
        },
        (res) => {
          res.on("data", () => {});
          res.on("end", () => complete(null));
          res.on("error", (err) => complete(`response_error: ${err && err.message ? err.message : err}`));
        },
      );
      req.setTimeout(FALLBACK_TIMEOUT_MS, () => {
        try { req.destroy(); } catch (e) {}
        complete("request_timeout");
      });
      req.on("error", (err) => complete(`request_error: ${err && err.message ? err.message : err}`));
      req.end(payload);
    } catch (e) {
      complete(`request_setup_error: ${e && e.message ? e.message : e}`);
    }
  });
}

async function main() {
  fallbackTimer = setTimeout(finish, FALLBACK_TIMEOUT_MS + 350);
  if (fallbackTimer && typeof fallbackTimer.unref === "function") fallbackTimer.unref();
  const runtimePath = resolveRuntimePath();
  const runtime = readRuntime(runtimePath);
  if (!runtime) return;
  const stdinResult = await readStdin();
  if (stdinResult.overflow) {
    logBestEffort("stdin_overflow", runtimePath);
    return;
  }
  await forward(runtimePath, runtime, stdinResult.text);
}

main()
  .catch((e) => {
    try { logBestEffort(`unhandled: ${e && e.message ? e.message : e}`, resolveRuntimePath()); } catch (_) {}
  })
  .finally(finish);
