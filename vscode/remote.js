// In a VS Code window connected to another machine (Remote-SSH, WSL, a container), the project is over
// there but Carnot runs here: its keys, memory and skills are on this Mac. This lets the AI work on the
// project through the window's own connection, so nothing asks for a password again: commands go into a
// terminal VS Code opens on the remote machine, where the user sees them, and files go through
// vscode.workspace.fs. The AI reaches it through server/remote_mcp.py, over a socket only this user can open.
const vscode = require("vscode");
const net = require("net");
const fs = require("fs");
const os = require("os");
const path = require("path");
const crypto = require("crypto");

const HOME = process.env.CARNOT_HOME || path.join(os.homedir(), ".carnot");
const MAX_OUTPUT = 30000;
const MAX_READ = 5 * 1024 * 1024;

let sock = null;
let term = null;
let queue = Promise.resolve();

/** The first remote workspace folder, or null in a local window. */
function rootUri() {
  if (!vscode.env.remoteName) return null;
  const f = (vscode.workspace.workspaceFolders || []).find(w => w.uri.scheme === "vscode-remote");
  return f ? f.uri : null;
}

function active() { return !!rootUri(); }

/** "ssh-remote+my-server" → "my-server"; a hex-encoded host JSON is decoded. */
function host() {
  const a = decodeURIComponent((rootUri() || {}).authority || "");
  const name = a.slice(a.indexOf("+") + 1);
  if (/^[0-9a-f]+$/i.test(name) && name.length % 2 === 0) {
    try { const j = JSON.parse(Buffer.from(name, "hex").toString("utf8")); return j.hostName || name; } catch { /* plain name */ }
  }
  return name || vscode.env.remoteName;
}

function kind() {
  return { "ssh-remote": "SSH", "wsl": "WSL", "dev-container": "开发容器", "attached-container": "容器", "tunnel": "远程隧道" }[vscode.env.remoteName] || vscode.env.remoteName;
}

/** A path on the remote machine as a URI this window can open. */
function uriFor(p, base) {
  const root = rootUri();
  const abs = path.posix.isAbsolute(p) ? p : path.posix.join(base || root.path, p);
  return root.with({ path: path.posix.normalize(abs) });
}

/** Where the CLI runs on this Mac for a remote project: an empty folder of its own, not the home folder. */
function localWorkdir() {
  const dir = path.join(HOME, "remote-work", host().replace(/[^\w.-]/g, "_"));
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  return dir;
}

/** What the agent needs to reach this window; null in a local window or before the socket is up. */
function env(folder) {
  if (!active() || !sock) return null;
  return { CARNOT_REMOTE_SOCK: sock, CARNOT_REMOTE_HOST: host(), CARNOT_REMOTE_KIND: kind(), CARNOT_REMOTE_ROOT: folder || rootUri().path };
}

function start(context) {
  if (!active()) return;
  const dir = path.join(HOME, "remote");
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const file = path.join(dir, `${process.pid}-${crypto.randomBytes(3).toString("hex")}.sock`);
  const server = net.createServer(conn => {
    let buf = "";
    conn.setEncoding("utf8");
    conn.on("error", () => {});
    conn.on("data", async d => {
      buf += d;
      const i = buf.indexOf("\n");
      if (i < 0) return;
      let req, res;
      try { req = JSON.parse(buf.slice(0, i)); } catch { return conn.end(JSON.stringify({ ok: false, error: "bad request" }) + "\n"); }
      buf = "";
      try { res = await handle(req); } catch (e) { res = { ok: false, error: String(e && e.message || e) }; }
      conn.end(JSON.stringify(res) + "\n");
    });
  });
  server.listen(file, () => { try { fs.chmodSync(file, 0o600); } catch { /* the folder is private anyway */ } sock = file; });
  context.subscriptions.push({ dispose() { server.close(); try { fs.unlinkSync(file); } catch { /* gone */ } } });
}

async function handle(req) {
  const base = req.root || rootUri().path;
  switch (req.op) {
    case "run": {
      const p = queue.then(() => run(req.command, req.cwd ? uriFor(req.cwd, base).path : null, req.timeout));
      queue = p.catch(() => {});
      return p;
    }
    case "read": return read(uriFor(req.path, base), req.offset, req.limit);
    case "write": return write(uriFor(req.path, base), req.content || "");
    case "edit": return edit(uriFor(req.path, base), req.old_text, req.new_text, req.replace_all);
    case "list": return list(uriFor(req.path || ".", base));
    default: return { ok: false, error: `unknown op ${req.op}` };
  }
}

// ---------- the terminal ----------

const sleep = ms => new Promise(r => setTimeout(r, ms));
const quote = s => `'${String(s).replace(/'/g, `'\\''`)}'`;

/** The window's remote terminal named Carnot, made once; waits a while for shell integration. */
async function terminal() {
  if (term && term.exitStatus === undefined) return term;
  term = vscode.window.createTerminal({ name: "Carnot", cwd: rootUri(), iconPath: new vscode.ThemeIcon("robot") });
  for (let i = 0; i < 50 && !term.shellIntegration; i++) await sleep(200);
  return term;
}

function clean(s) {
  s = s.replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "")       // OSC: titles, shell-integration marks
       .replace(/\x1b\[[0-9;?]*[ -\/]*[@-~]/g, "")               // CSI: colours, cursor moves
       .replace(/\x1b[()][A-Z0-9]|\x1b[=>78]/g, "")
       .replace(/\r\n/g, "\n").replace(/[^\n]*\r(?!\n)/g, "");    // a progress line keeps its last state
  if (s.length > MAX_OUTPUT) s = s.slice(0, 8000) + `\n…（中间省略 ${s.length - MAX_OUTPUT} 个字符）…\n` + s.slice(-(MAX_OUTPUT - 8000));
  return s.trim();
}

async function run(command, cwd, timeout) {
  if (!command) return { ok: false, error: "没有命令" };
  const limit = Math.min(Math.max(Number(timeout) || 120, 1), 1800) * 1000;
  const t = await terminal();
  t.show(true);
  const line = cwd ? `cd ${quote(cwd)} && ${command}` : command;
  if (!t.shellIntegration) return runByFile(t, line, limit);
  const ends = [];
  const listener = vscode.window.onDidEndTerminalShellExecution(e => ends.push(e));
  try {
    const ex = t.shellIntegration.executeCommand(line);
    let out = "";
    const reading = (async () => { for await (const d of ex.read()) { out += d; if (out.length > 4e6) out = out.slice(-2e6); } })().catch(() => {});
    const t0 = Date.now();
    let end;
    while (!(end = ends.find(e => e.execution === ex)) && Date.now() - t0 < limit) await sleep(100);
    if (!end) {
      t.sendText("\x03", false);
      return { ok: false, error: `${clean(out)}\n[${limit / 1000} 秒还没结束，已按 Ctrl-C 停下]` };
    }
    await Promise.race([reading, sleep(1500)]);
    const code = end.exitCode;
    return { ok: code === 0 || code === undefined, text: `${clean(out)}\n[退出码 ${code === undefined ? "未知" : code}]` };
  } finally { listener.dispose(); }
}

/** Without shell integration the terminal can't say when a command ends: its output and exit code go to files. */
async function runByFile(t, line, limit) {
  const id = crypto.randomBytes(6).toString("hex");
  const out = uriFor(`/tmp/carnot-${id}.out`), rc = uriFor(`/tmp/carnot-${id}.rc`);
  t.sendText(`{ ${line}\n} > ${out.path} 2>&1; echo $? > ${rc.path}`, true);
  const t0 = Date.now();
  let code = null;
  while (Date.now() - t0 < limit) {
    try { code = new TextDecoder().decode(await vscode.workspace.fs.readFile(rc)).trim(); if (code) break; } catch { /* not yet */ }
    await sleep(300);
  }
  let text = "";
  try { text = new TextDecoder().decode(await vscode.workspace.fs.readFile(out)); } catch { /* nothing written */ }
  if (!code) {
    t.sendText("\x03", false);
    return { ok: false, error: `${clean(text)}\n[${limit / 1000} 秒还没结束，已按 Ctrl-C 停下]` };
  }
  for (const u of [out, rc]) vscode.workspace.fs.delete(u).then(() => {}, () => {});
  return { ok: code === "0", text: `${clean(text)}\n[退出码 ${code}]` };
}

// ---------- files ----------

async function read(uri, offset, limit) {
  const st = await vscode.workspace.fs.stat(uri);
  if (st.type & vscode.FileType.Directory) return list(uri);
  if (st.size > MAX_READ) return { ok: false, error: `文件有 ${st.size} 字节，太大了，请用 remote_run 配合 head / sed -n 看一部分` };
  const bytes = await vscode.workspace.fs.readFile(uri);
  if (bytes.includes(0)) return { ok: false, error: "这是二进制文件" };
  const lines = new TextDecoder().decode(bytes).split("\n");
  const from = Math.max(1, Number(offset) || 1), n = Math.max(1, Number(limit) || 2000);
  const shown = lines.slice(from - 1, from - 1 + n).map((l, i) => `${from + i}\t${l.length > 2000 ? l.slice(0, 2000) + "…" : l}`);
  const more = from - 1 + n < lines.length ? `\n[共 ${lines.length} 行，用 offset 读后面的]` : "";
  return { ok: true, text: (shown.join("\n") || "（空文件）") + more };
}

async function write(uri, content) {
  await vscode.workspace.fs.createDirectory(uri.with({ path: path.posix.dirname(uri.path) }));
  await vscode.workspace.fs.writeFile(uri, new TextEncoder().encode(content));
  return { ok: true, text: `已写入 ${uri.path}（${content.split("\n").length} 行）` };
}

async function edit(uri, oldText, newText, all) {
  if (!oldText) return { ok: false, error: "old_string 不能为空；新建文件用 remote_write" };
  const text = new TextDecoder().decode(await vscode.workspace.fs.readFile(uri));
  const count = text.split(oldText).length - 1;
  if (!count) return { ok: false, error: "文件里没有找到 old_string，先用 remote_read 看准原文（包括缩进）" };
  if (count > 1 && !all) return { ok: false, error: `old_string 出现了 ${count} 次，请多带一些上下文让它唯一，或设 replace_all` };
  const out = all ? text.split(oldText).join(newText) : text.replace(oldText, () => newText);
  await vscode.workspace.fs.writeFile(uri, new TextEncoder().encode(out));
  return { ok: true, text: `已修改 ${uri.path}（${all ? count : 1} 处）` };
}

async function list(uri) {
  const items = await vscode.workspace.fs.readDirectory(uri);
  items.sort((a, b) => (b[1] & vscode.FileType.Directory) - (a[1] & vscode.FileType.Directory) || a[0].localeCompare(b[0]));
  const shown = items.slice(0, 500).map(([n, t]) => n + (t & vscode.FileType.Directory ? "/" : ""));
  return { ok: true, text: `${uri.path}\n` + (shown.join("\n") || "（空文件夹）") + (items.length > 500 ? `\n…还有 ${items.length - 500} 项` : "") };
}

module.exports = { active, start, env, rootUri, uriFor, localWorkdir, host, kind };
