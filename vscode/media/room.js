// Carnot collaboration room: the page. Several AIs on one topic; see server/room.py.
const vs = acquireVsCodeApi();
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function inline(s) {   // s is already escaped
  return s.replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    .replace(/\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)/g, '<a href="$2">$1</a>');
}

function codeBlock(lang, code) {
  return `<div class="code"><div class="codehead"><span>${esc(lang || "")}</span><button class="copy">复制</button></div><pre><code>${esc(code)}</code></pre></div>`;
}

function markdown(src) {
  const out = [], parts = src.split(/```/);
  parts.forEach((part, i) => {
    if (i % 2) {  // inside a fence (an unfinished one, while streaming, counts too)
      const nl = part.indexOf("\n");
      out.push(codeBlock(nl < 0 ? "" : part.slice(0, nl).trim(), nl < 0 ? "" : part.slice(nl + 1).replace(/\n$/, "")));
      return;
    }
    let list = null, para = [], table = [];
    const close = () => { if (list) { out.push(`</${list}>`); list = null; } };
    const flush = () => { if (para.length) { out.push(`<p>${inline(esc(para.join("\n"))).replace(/\n/g, "<br>")}</p>`); para = []; } };
    const flushTable = () => {
      if (!table.length) return;
      const cells = l => l.trim().replace(/^\||\|$/g, "").split("|").map(c => inline(esc(c.trim())));
      const body = table.slice(2).map(l => `<tr>${cells(l).map(c => `<td>${c}</td>`).join("")}</tr>`).join("");
      out.push(`<div class="tablewrap"><table><tr>${cells(table[0]).map(c => `<th>${c}</th>`).join("")}</tr>${body}</table></div>`);
      table = [];
    };
    const lines = part.split("\n");
    lines.forEach((line, n) => {
      const isRow = /^\s*\|.*\|\s*$/.test(line);
      if (isRow && (table.length || /^\s*\|[\s:|-]+\|\s*$/.test(lines[n + 1] || ""))) { flush(); close(); table.push(line); return; }
      flushTable();
      const h = line.match(/^(#{1,3})\s+(.*)/), ul = line.match(/^\s*[-*]\s+(.*)/), ol = line.match(/^\s*\d+\.\s+(.*)/), q = line.match(/^>\s?(.*)/);
      if (h) { flush(); close(); out.push(`<h${h[1].length}>${inline(esc(h[2]))}</h${h[1].length}>`); }
      else if (q) { flush(); close(); out.push(`<blockquote>${inline(esc(q[1]))}</blockquote>`); }
      else if (ul || ol) {
        flush();
        const kind = ul ? "ul" : "ol";
        if (list !== kind) { close(); out.push(`<${kind}>`); list = kind; }
        out.push(`<li>${inline(esc((ul || ol)[1]))}</li>`);
      }
      else if (!line.trim()) { flush(); close(); }
      else { close(); para.push(line); }
    });
    flushTable(); flush(); close();
  });
  return out.join("");
}

// ---------- tool calls: what went in, what came out ----------

const PATH_TOOLS = ["Read", "Edit", "Write", "MultiEdit", "NotebookEdit"];
function toolTitle(p) {
  const i = p.input || {};
  if (PATH_TOOLS.includes(p.name) && i.file_path) return i.file_path;
  return i.description || i.pattern || i.query || i.url || i.prompt || (typeof i.command === "string" ? i.command.split("\n")[0] : "") || "";
}

/** Line diff by longest common subsequence; big edits just show old then new. */
function lineDiff(oldText, newText) {
  const a = (oldText || "").split("\n"), b = (newText || "").split("\n");
  if (a.length * b.length > 250000) return [...a.map(l => "-" + l), ...b.map(l => "+" + l)];
  const t = Array.from({ length: a.length + 1 }, () => new Int32Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--) t[i][j] = a[i] === b[j] ? t[i + 1][j + 1] + 1 : Math.max(t[i + 1][j], t[i][j + 1]);
  const out = []; let i = 0, j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { out.push(" " + a[i]); i++; j++; }
    else if (i < a.length && (j === b.length || t[i + 1][j] >= t[i][j + 1])) out.push("-" + a[i++]);
    else out.push("+" + b[j++]);
  }
  return out;
}

function diffLines(p) {
  const i = p.input || {};
  if (p.patch && p.patch.length) return p.patch.flatMap((h, n) => [...(n ? ["…"] : []), ...h.lines]);
  if (p.name === "Edit" && i.old_string !== undefined) return lineDiff(i.old_string, i.new_string);
  if (p.name === "MultiEdit" && i.edits) return i.edits.flatMap((e, n) => [...(n ? ["…"] : []), ...lineDiff(e.old_string, e.new_string)]);
  if (p.name === "Write" && typeof i.content === "string") return i.content.split("\n").map(l => "+" + l);
  return null;
}

function block(label, text, cls, openByDefault) {
  const d = document.createElement("div"); d.className = "tblock " + (cls || "");
  const l = document.createElement("span"); l.className = "tlabel"; l.textContent = label;
  const body = document.createElement("pre"); body.className = "tbody"; body.textContent = text;
  const c = document.createElement("button"); c.className = "copy"; c.textContent = "复制"; c.dataset.text = text;
  d.append(l, body, c);
  if (text.split("\n").length > 6 && !openByDefault) {
    body.classList.add("short");
    const more = document.createElement("button"); more.className = "more"; more.textContent = "展开";
    more.onclick = () => { const s = body.classList.toggle("short"); more.textContent = s ? "展开" : "收起"; };
    d.append(more);
  }
  return d;
}

function drawTool(card, p) {
  card.textContent = "";
  card.className = "tool " + (!p.done ? "running" : p.error ? "failed" : "ok");
  const head = document.createElement("div"); head.className = "thead";
  const dot = document.createElement("span"); dot.className = "dot";
  const name = document.createElement("span"); name.className = "tname"; name.textContent = p.name;
  const tt = toolTitle(p);
  const isPath = PATH_TOOLS.includes(p.name) && (p.input || {}).file_path;
  const title = document.createElement("span"); title.className = "ttitle"; title.title = tt;
  title.textContent = isPath ? tt.split("/").filter(Boolean).slice(-3).join("/") : tt;
  head.append(dot, name, title);
  const i = p.input || {};
  if (PATH_TOOLS.includes(p.name) && i.file_path) {
    title.classList.add("link");
    title.onclick = () => vs.postMessage({ type: "openFile", path: i.file_path, line: p.patch && p.patch[0] ? p.patch[0].newStart : i.offset });
  }
  card.append(head);
  if (p.name === "ExitPlanMode" || p.name === "AskUserQuestion") {  // the question card shows these; afterwards the plan folds
    if (i.plan) { const d = document.createElement("details"); d.className = "tplan"; d.innerHTML = `<summary>计划</summary><div class="body">${markdown(i.plan)}</div>`; card.append(d); }
    return;
  }
  const body = document.createElement("div"); body.className = "tcontent";
  const diff = diffLines(p);
  if (diff && !p.error) {
    const added = diff.filter(l => l[0] === "+").length, gone = diff.filter(l => l[0] === "-").length;
    const stat = document.createElement("span"); stat.className = "tstat"; stat.textContent = `+${added} −${gone}`; head.append(stat);
    const box = document.createElement("div"); box.className = "diff" + (diff.length > 24 ? " short" : "");
    for (const l of diff) {
      const row = document.createElement("div");
      row.className = l[0] === "+" ? "add" : l[0] === "-" ? "del" : l === "…" ? "gap" : "ctx";
      row.textContent = l === "…" ? "⋯" : l[0] === "+" || l[0] === "-" ? l[0] + " " + l.slice(1) : "  " + l.slice(1);
      box.append(row);
    }
    body.append(box);
    if (diff.length > 24) {
      const more = document.createElement("button"); more.className = "more"; more.textContent = "展开";
      more.onclick = () => { const s = box.classList.toggle("short"); more.textContent = s ? "展开" : "收起"; };
      body.append(more);
    }
  } else if (typeof i.command === "string") {
    body.append(block("IN", i.command, "in", true));
  } else if (i.changes) {
    body.append(block("IN", i.changes.map(c => `${c.kind || "change"} ${c.path || ""}`).join("\n"), "in", true));
  } else if (p.name !== "Read" && Object.keys(i).length) {
    body.append(block("IN", JSON.stringify(i, null, 2), "in"));
  }
  if (p.done && p.output && !(diff && !p.error)) {
    if (p.name === "Read" && !p.error) {
      const d = document.createElement("details"); const s = document.createElement("summary");
      s.textContent = `${p.output.split("\n").length} 行`; d.append(s, block("OUT", p.output, "out", true)); body.append(d);
    } else body.append(block("OUT", p.output, p.error ? "out err" : "out"));
  }
  if (body.children.length) card.append(body);
}

function settle(card, text, cls) {
  card.className = "approval done " + (cls || "");
  card.textContent = text;
  live && live.el && scroll();
}
function askButton(label, cls, fn) {
  const b = document.createElement("button"); b.textContent = label; if (cls) b.className = cls; b.onclick = fn; return b;
}
const pendingCards = new Set();
function addPermission(r, q) {
  const card = document.createElement("div"); card.className = "approval"; pendingCards.add(card);
  const reply = (data, text, cls) => { vs.postMessage({ type: "permissionAnswer", id: q.id, ...data }); pendingCards.delete(card); settle(card, text, cls); };
  const row = document.createElement("div"); row.className = "aactions";
  const reason = document.createElement("input"); reason.className = "areason";
  if (q.tool === "ExitPlanMode") {
    const t = document.createElement("div"); t.className = "atitle"; t.textContent = "计划已就绪，请审阅";
    const plan = document.createElement("div"); plan.className = "aplan body"; plan.innerHTML = markdown(q.input.plan || "");
    reason.placeholder = "想改哪里？写在这里，点“继续修改”";
    row.append(
      askButton("批准并自动改文件", "main", () => reply({ allow: true, updates: [{ type: "setMode", mode: "acceptEdits", destination: "session" }] }, "已批准计划，自动修改文件", "ok")),
      askButton("批准，每步确认", "", () => reply({ allow: true, updates: [{ type: "setMode", mode: "default", destination: "session" }] }, "已批准计划，每步确认", "ok")),
      askButton("继续修改", "", () => reply({ allow: false, message: reason.value.trim() || "先别动手，继续修改计划。" }, "已退回计划" + (reason.value.trim() ? "：" + reason.value.trim() : ""), "no")));
    card.append(t, plan, reason, row);
  } else if (q.tool === "AskUserQuestion") {
    const answers = {};
    const qs = q.input.questions || [];
    const finish = () => reply({ allow: true, input: { ...q.input, answers } }, Object.entries(answers).map(([k, v]) => `${k} ${v}`).join("；"), "ok");
    qs.forEach(item => {
      const t = document.createElement("div"); t.className = "atitle"; t.textContent = item.question; card.append(t);
      const opts = document.createElement("div"); opts.className = "aactions";
      (item.options || []).forEach(o => {
        const b = askButton(o.label, "", () => {
          if (item.multiSelect) { b.classList.toggle("main"); answers[item.question] = [...opts.querySelectorAll("button.main")].map(x => x.textContent).join(", "); return; }
          answers[item.question] = o.label; [...opts.children].forEach(x => x.classList.remove("main")); b.classList.add("main");
          if (Object.keys(answers).length === qs.length) finish();
        });
        b.title = o.description || ""; opts.append(b);
      });
      card.append(opts);
    });
    reason.placeholder = "或者直接写答案";
    row.append(askButton("提交", "main", () => {
      if (reason.value.trim()) qs.forEach(i => { if (!answers[i.question]) answers[i.question] = reason.value.trim(); });
      if (Object.keys(answers).length) finish();
    }));
    card.append(reason, row);
  } else {
    const i = q.input || {};
    const t = document.createElement("div"); t.className = "atitle"; t.textContent = `允许 ${q.tool}？`;
    card.append(t);
    if (q.description && !i.file_path) { const d = document.createElement("div"); d.className = "adesc"; d.textContent = q.description; card.append(d); }
    if (typeof i.command === "string") card.append(block("IN", i.command, "in", true));
    else if (i.file_path) {
      const f = document.createElement("div"); f.className = "adesc"; f.textContent = i.file_path; card.append(f);
      row.append(askButton("差异视图", "", () => vs.postMessage({ type: "previewEdit", tool: q.tool, input: i })));
    } else card.append(block("IN", JSON.stringify(i, null, 2), "in"));
    reason.placeholder = "拒绝的理由（可不填）";
    row.prepend(
      askButton("允许", "main", () => reply({ allow: true }, `已允许 ${q.tool}`, "ok")),
      ...(q.suggestions && q.suggestions.length ? [askButton("这次对话都允许", "", () => reply({ allow: true, always: true }, `已允许 ${q.tool}，这次对话不再询问`, "ok"))] : []),
      askButton("拒绝", "", () => reply({ allow: false, message: reason.value.trim() || "用户拒绝了这个操作。" }, `已拒绝 ${q.tool}` + (reason.value.trim() ? "：" + reason.value.trim() : ""), "no")));
    card.append(reason, row);
  }
  r.box.append(card); r.parts.push({ type: "approval", el: card });
  follow = true; scroll();
}
function dropPending() { for (const c of pendingCards) settle(c, "已结束，没有回答", "no"); pendingCards.clear(); }

// ---------- what a turn changed ----------

function addChanges(r, point) {
  if (!point || !point.files || !point.files.length) return;
  const card = document.createElement("div"); card.className = "changes"; card.dataset.card = ++cardSeq;
  const head = document.createElement("div"); head.className = "chead";
  const label = document.createElement("span"); label.textContent = `这一轮改了 ${point.files.length} 个文件`;
  const keep = askButton("保留", "", () => card.classList.add("kept"));
  const undo = askButton("全部撤销", "", () => vs.postMessage({ type: "undoTurn", cwd: point.cwd, before: point.before, card: card.dataset.card }));
  head.append(label, keep, undo); card.append(head);
  for (const f of point.files) {
    const row = document.createElement("div"); row.className = "cfile"; row.dataset.path = f.path;
    const name = document.createElement("span"); name.className = "cname"; name.textContent = f.path; name.title = "查看差异";
    name.onclick = () => vs.postMessage({ type: "viewChange", cwd: point.cwd, before: point.before, path: f.path, status: f.status });
    const stat = document.createElement("span"); stat.className = "tstat"; stat.textContent = f.status === "A" ? `新建 +${f.added}` : f.status === "D" ? `删除 −${f.removed}` : `+${f.added} −${f.removed}`;
    const u = askButton("撤销", "", () => vs.postMessage({ type: "undoFile", cwd: point.cwd, before: point.before, path: f.path, card: card.dataset.card }));
    row.append(name, stat, u); card.append(row);
  }
  r.box.append(card); scroll();
}

// ---------- usage ----------

// ---------- the room ----------

const COLORS = ["#d97757", "#4c9be8", "#49b37a", "#b77fdb", "#d4a73a", "#e06c8b", "#3fb5b5", "#8a93a6"];
const EFFORT_NAMES = { low: "低", medium: "中", high: "高", xhigh: "超高", max: "最高" };
const MODE_NAMES = { plan: "计划模式（只读）", manual: "每次询问", acceptEdits: "可改文件", auto: "自动", bypassPermissions: "完全放行" };
const SUMMARY = "请总结到目前为止的讨论：达成的共识、仍有的分歧、待定的问题，以及建议的下一步和分工。";
let rooms = [], roles = [], providers = [], models = {}, room = null, entries = [], busy = false, permission = "auto", folder = "";
let to = [];            // member ids the next message is for; empty is everyone
let live = {};          // member id -> the bubble being written
let watching = new Set();   // watching members at work: they don't speak, so they get no bubble
/** New things go above whoever is still speaking, so what's being written stays at the bottom. */
function place(el) { const speaking = logEl.querySelector(".msg.live"); if (speaking) logEl.insertBefore(el, speaking); else logEl.append(el); }
let follow = true, status = "", cardSeq = 0;
const app = $("app");
app.innerHTML = `
<aside id="side">
  <div class="shead"><span>协作室</span><button id="newRoom" class="small" title="新建协作室">＋ 新建</button></div>
  <div id="rooms"></div>
  <div class="shead"><span>成员</span><button id="addMember" class="small" title="添加成员">＋ 添加</button></div>
  <div id="members"></div>
  <div class="shead"><span>设置</span></div>
  <div id="settings">
    <label>发言方式<select id="order"><option value="turns">依次发言（可让部分成员同时）</option><option value="together">全部同时发言</option></select></label>
    <label>每条消息最多讨论<select id="rounds">${[1, 2, 3, 4, 5, 6].map(n => `<option value="${n}">${n} 轮</option>`).join("")}</select></label>
    <label title="一个成员这么久没有任何输出或操作，就判定它卡住了：结束它这一轮，轮到下一个人。等你确认的时间不算。">卡住多久自动跳过<select id="idle"><option value="5">5 分钟</option><option value="10">10 分钟</option><option value="20">20 分钟</option><option value="30">30 分钟</option><option value="60">60 分钟</option><option value="0">不自动跳过</option></select></label>
    <label title="一个成员一轮最多能用多久，到了就结束它这一轮，轮到下一个人。">一轮最长<select id="limit"><option value="15">15 分钟</option><option value="30">30 分钟</option><option value="60">1 小时</option><option value="120">2 小时</option><option value="240">4 小时</option><option value="0">不限</option></select></label>
    <label>权限<select id="permission">${Object.entries(MODE_NAMES).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select></label>
    <button id="roles" class="link">管理角色模板…</button>
    <button id="connections" class="link">连接设置…</button>
  </div>
</aside>
<main id="main">
  <header id="head">
    <div class="trow"><input id="title" spellcheck="false" title="协作室名称"><span id="where"></span><button id="minutes" class="small" title="打开旁听成员写的记录文件">打开记录</button><button id="clear" class="small" title="清空发言记录，成员从头开始">清空记录</button></div>
    <textarea id="topic" rows="1" placeholder="议题或项目说明：大家围绕什么讨论、目标是什么（所有成员都会看到）"></textarea>
    <div id="plan" hidden></div>
  </header>
  <div id="log"></div>
  <div id="bottom">
    <div id="toRow"></div>
    <textarea id="input" placeholder="发给协作室…（Enter 发送，Shift+Enter 换行；讨论进行中发送的消息会插进讨论里）"></textarea>
    <div id="row"><span id="status"></span><button id="summary" class="small" title="让主持人（或第一个成员）总结">请总结</button><button id="send" class="main">发送</button></div>
  </div>
</main>
<div id="modal" hidden><div id="dialog"></div></div>`;

const logEl = $("log");
const input = $("input");
function nearBottom() { return logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 80; }
logEl.addEventListener("scroll", () => { follow = nearBottom(); });
const scroll = () => { if (follow) logEl.scrollTop = logEl.scrollHeight; };

const member = id => room && room.members.find(m => m.id === id);
const colorOf = id => { const i = room ? room.members.findIndex(m => m.id === id) : -1; return i < 0 ? "#888" : COLORS[i % COLORS.length]; };
const providerName = pid => (providers.find(p => p.id === pid) || {}).name || pid;
function modelLabel(m) {
  const list = (models[m.provider] || {}).models || [];
  const id = m.model || (models[m.provider] || {}).selected || "";
  const item = list.find(x => x.id === id);
  return item ? item.name : id;
}
function memberLine(m) { const ml = modelLabel(m); return providerName(m.provider) + (ml ? " · " + ml : ""); }

// ---------- side ----------

function drawRooms() {
  const box = $("rooms"); box.textContent = "";
  if (!rooms.length) { box.innerHTML = `<div class="hint">还没有协作室，点“新建”。</div>`; return; }
  for (const r of rooms) {
    const row = document.createElement("div"); row.className = "roomItem" + (room && r.id === room.id ? " on" : "");
    const t = document.createElement("div"); t.className = "rtitle"; t.textContent = r.title;
    const sub = document.createElement("div"); sub.className = "rsub"; sub.textContent = r.members.map(m => m.name).join("、") || "没有成员";
    const del = document.createElement("button"); del.className = "x"; del.textContent = "×"; del.title = "删除协作室";
    del.onclick = e => { e.stopPropagation(); vs.postMessage({ type: "deleteRoom", id: r.id, title: r.title }); };
    row.append(t, sub, del);
    row.onclick = () => vs.postMessage({ type: "openRoom", id: r.id });
    box.append(row);
  }
}

function drawMembers() {
  const box = $("members"); box.textContent = "";
  $("addMember").disabled = !room;
  if (!room) return;
  if (!room.members.length) box.innerHTML = `<div class="hint">点“添加”拉 AI 进来，可以来自不同厂商，也可以同一家开好几个。</div>`;
  else if (room.members.length > 1) {
    const h = document.createElement("div"); h.className = "hint";
    h.textContent = room.settings.order === "together" ? "现在是全部同时发言。" : "从上到下依次发言；点成员卡片上的 ∥ 让它和上一位同时进行。";
    box.append(h);
  }
  const together = room.settings.order === "together";
  let prevSpeaker = null;      // the speaking member before this one: watchers are no part of the order
  room.members.forEach((m, i) => {
    const canJoin = !m.watch && prevSpeaker && !together;
    const joined = canJoin && m.join;
    if (!m.watch) prevSpeaker = m;
    const card = document.createElement("div"); card.className = "mcard" + (joined ? " joined" : ""); card.style.borderLeftColor = colorOf(m.id);
    card.innerHTML = `<div class="mname"></div><div class="mline"></div>`;
    card.querySelector(".mname").textContent = m.name + (m.title ? `　${m.title}` : "");
    if (DUTY_TAGS[m.duty]) { const t = document.createElement("span"); t.className = "wtag duty"; t.textContent = DUTY_TAGS[m.duty][0]; t.title = DUTY_TAGS[m.duty][1]; card.querySelector(".mname").append(t); }
    if (m.watch && (m.triggers || "").trim()) { const t = document.createElement("span"); t.className = "wtag alarm"; t.textContent = m.on_trigger === "pause" ? "⚠ 触发暂停" : "⚠ 触发发言"; t.title = "触发条件：\n" + m.triggers; card.querySelector(".mname").append(t); }
    if (m.watch) { const t = document.createElement("span"); t.className = "wtag"; t.textContent = "旁听"; t.title = "不参与轮流发言；每个成员说完后，它都能看到这段时间里的全部发言和操作"; card.querySelector(".mname").append(t); }
    card.querySelector(".mline").textContent = memberLine(m);
    card.title = m.role || "";
    const tools = document.createElement("div"); tools.className = "mtools";
    const btn = (label, title, fn) => { const b = document.createElement("button"); b.textContent = label; b.title = title; b.onclick = e => { e.stopPropagation(); fn(); }; tools.append(b); };
    if (canJoin) btn(joined ? "⇥" : "∥", joined ? "改回排在上一位之后" : "和上一位同时发言（并行）", () => saveMembers(room.members.map(x => x.id === m.id ? { ...x, join: !x.join } : x)));
    if (i > 0) btn("↑", "往前排", () => move(i, -1));
    if (i < room.members.length - 1) btn("↓", "往后排", () => move(i, 1));
    btn("×", "移出协作室", () => saveMembers(room.members.filter(x => x.id !== m.id)));
    card.append(tools);
    card.onclick = () => editMember(m);
    if (joined) { const tag = document.createElement("div"); tag.className = "jointag"; tag.textContent = "∥ 与上一位同时"; box.append(tag); }
    box.append(card);
  });
}

function move(i, d) {
  const list = room.members.slice(); const [m] = list.splice(i, 1); list.splice(i + d, 0, m); saveMembers(list);
}
function saveMembers(list) {
  if (busy) return showError("讨论进行中，停下来再改成员。");
  vs.postMessage({ type: "updateRoom", changes: { members: list } });
}

function drawSettings() {
  const off = !room;
  for (const id of ["order", "rounds", "idle", "limit", "title", "topic", "clear", "minutes", "input", "send", "summary"]) $(id).disabled = off;
  if (room) {
    $("order").value = room.settings.order; $("rounds").value = String(room.settings.rounds);
    $("idle").value = String(room.settings.idle ?? 10); $("limit").value = String(room.settings.limit ?? 120);
  }
  $("permission").value = permission;
  $("title").value = room ? room.title : "";
  $("topic").value = room ? room.topic : "";
  fitTopic();
  $("where").textContent = room ? "📁 " + (room.cwd || folder).split("/").filter(Boolean).slice(-2).join("/") : "";
  $("where").title = room ? room.cwd || folder : "";
}

// ---------- recipients ----------

function drawTo() {
  const box = $("toRow"); box.textContent = "";
  if (!room || !room.members.length) return;
  to = to.filter(id => member(id));
  const chip = (label, on, fn, color) => {
    const c = document.createElement("button"); c.className = "to" + (on ? " on" : ""); c.textContent = label; c.onclick = fn;
    if (color) c.style.setProperty("--c", color);
    box.append(c);
  };
  const lab = document.createElement("span"); lab.className = "tolabel"; lab.textContent = "发给"; box.append(lab);
  chip("全体", !to.length, () => { to = []; drawTo(); });
  for (const m of room.members) chip("@" + m.name, to.includes(m.id), () => {
    to = to.includes(m.id) ? to.filter(x => x !== m.id) : [...to, m.id]; drawTo();
  }, colorOf(m.id));
  if (to.length) { const n = document.createElement("span"); n.className = "tonote"; n.textContent = "只有点到的成员回应，一轮"; box.append(n); }
}

// ---------- the record ----------

function drawEmpty() {
  logEl.innerHTML = room
    ? `<div class="empty">${room.members.length ? "发一条消息开始讨论。<br>每个成员依次（或同时）发言，能看到彼此说的话；<br>一轮里没人有新内容，讨论就自动结束。<br>标着“旁听”的成员不发言，全程看着每个人说了什么、做了什么。" : "先在左边添加成员。"}</div>`
    : `<div class="empty">新建一个协作室，拉几个 AI 进来，<br>围绕一个议题或项目讨论、规划、分工。</div>`;
}

function head(m, e) {
  const h = document.createElement("div"); h.className = "who";
  const name = document.createElement("b"); name.textContent = m ? m.name : e.name; name.style.color = m ? colorOf(m.id) : "";
  h.append(name);
  const bits = [];
  if (m && m.title) bits.push(m.title);
  if (e && e.provider) bits.push(providerName(e.provider) + (e.model ? " · " + e.model : ""));
  else if (m) bits.push(memberLine(m));
  if (bits.length) { const s = document.createElement("span"); s.textContent = "　" + bits.join("　"); h.append(s); }
  return h;
}

function toNames(list) { return (list || []).map(id => (member(id) || {}).name || id).join("、"); }

function drawEntry(e) {
  const empty = logEl.querySelector(".empty"); if (empty) empty.remove();
  if (e.kind === "note") {
    const n = document.createElement("div"); n.className = "note"; n.textContent = e.text; place(n); return n;
  }
  if (e.from === "user") {
    const d = document.createElement("div"); d.className = "msg user";
    if (e.to && e.to.length) { const t = document.createElement("div"); t.className = "who"; t.textContent = "→ " + toNames(e.to); d.append(t); }
    const b = document.createElement("div"); b.className = "body"; b.innerHTML = markdown(e.text); d.append(b);
    place(d); return d;
  }
  if (e.kind === "minutes") {    // a recorder's notes: not something said, folded until wanted
    const d = document.createElement("details"); d.className = "minutesLine"; d.style.borderLeftColor = colorOf(e.from);
    const sum = document.createElement("summary");
    const who = document.createElement("b"); who.textContent = (member(e.from) || {}).name || e.name; who.style.color = colorOf(e.from);
    sum.append(who, document.createTextNode(" 记了一条记录（所有成员都能看到）"));
    const b = document.createElement("div"); b.className = "body"; b.innerHTML = markdown(e.text);
    d.append(sum, b); place(d); return d;
  }
  if (e.kind === "alert") {     // a watcher saw what it was told to look out for
    const d = document.createElement("div"); d.className = "msg alert"; d.style.borderLeftColor = colorOf(e.from);
    const h = document.createElement("div"); h.className = "who";
    const b = document.createElement("b"); b.textContent = "⚠️ " + ((member(e.from) || {}).name || e.name) + " 发出警报"; h.append(b);
    if (e.pause) { const s = document.createElement("span"); s.textContent = "　讨论暂停"; h.append(s); }
    const body = document.createElement("div"); body.className = "body"; body.innerHTML = markdown(e.text);
    d.append(h, body); place(d); return d;
  }
  if (e.kind === "plan") {      // what the architect submitted, as it was then; the panel above has it now
    const d = document.createElement("details"); d.className = "planLine"; d.open = true; d.style.borderLeftColor = colorOf(e.from);
    const sum = document.createElement("summary");
    const who = document.createElement("b"); who.textContent = (member(e.from) || {}).name || e.name; who.style.color = colorOf(e.from);
    sum.append("📋 ", who, document.createTextNode(` 提交了执行计划 v${e.version}（提交时：未批准；现在的状态看上方计划栏）`));
    const b = document.createElement("pre"); b.className = "planText"; b.textContent = e.text;
    d.append(sum, b); place(d); return d;
  }
  const m = member(e.from);
  const d = document.createElement("div"); d.className = "msg ai"; d.style.borderLeftColor = colorOf(e.from);
  d.append(head(m, e));
  if (e.tools && e.tools.length) {
    const t = document.createElement("details"); t.className = "used";
    t.innerHTML = `<summary>用了 ${e.tools.length} 个工具</summary>`;
    for (const x of e.tools) { const r = document.createElement("div"); r.className = "useditem" + (x.error ? " err" : ""); r.textContent = `${x.name}  ${x.brief || ""}`; t.append(r); }
    d.append(t);
  }
  const b = document.createElement("div"); b.className = "body"; b.innerHTML = markdown(e.text); d.append(b);
  place(d); return d;
}

function drawLog() {
  logEl.textContent = ""; live = {};
  if (!entries.length) drawEmpty(); else entries.forEach(drawEntry);
  follow = true; scroll();
}

// ---------- a discussion as it happens ----------

function bubble(mid) {
  if (live[mid]) return live[mid];
  const empty = logEl.querySelector(".empty"); if (empty) empty.remove();
  const m = member(mid);
  const el = document.createElement("div"); el.className = "msg ai live"; el.style.borderLeftColor = colorOf(mid);
  el.append(head(m));
  const skip = document.createElement("button"); skip.className = "skipBtn small"; skip.textContent = "跳过";
  skip.title = "结束它这一轮，轮到下一个人；讨论不停";
  skip.onclick = () => { skip.disabled = true; skip.textContent = "正在跳过…"; vs.postMessage({ type: "skip", member: mid }); };
  el.firstChild.append(skip);
  const box = document.createElement("div"); box.className = "lbox";
  const tools = document.createElement("details"); tools.className = "used"; tools.hidden = true; tools.innerHTML = "<summary></summary>";
  const text = document.createElement("div"); text.className = "body";
  const dots = document.createElement("div"); dots.className = "typing"; dots.textContent = "正在思考…";
  box.append(tools, text, dots); el.append(box);
  logEl.append(el);
  const r = live[mid] = { el, box, tools, text, dots, raw: "", toolCards: {}, count: 0, parts: [] };
  scroll(); return r;
}

function onEvent(e) {
  if (e.type === "said") {
    entries.push(e.entry);
    if (e.entry.kind === "minutes") { watching.delete(e.entry.from); drawEntry(e.entry); drawStatus(); scroll(); return; }
    if (e.entry.kind === "alert") { watching.delete(e.entry.from); drawEntry(e.entry); drawStatus(); follow = true; scroll(); return; }
    const r = e.entry.from !== "user" && live[e.entry.from];
    if (r) {        // the bubble already shows it: keep its tool cards, settle the text
      r.text.innerHTML = markdown(e.entry.text); r.dots.remove(); r.el.classList.remove("live");
      if (e.entry.model) r.el.replaceChild(head(member(e.entry.from), e.entry), r.el.firstChild);
      delete live[e.entry.from];
    } else drawEntry(e.entry);
    scroll(); return;
  }
  if (e.type === "round") { status = e.of > 1 ? `第 ${e.n}/${e.of} 轮` : ""; drawStatus(); return; }
  if (e.type === "turn" && e.watch) { watching.add(e.member); drawStatus(); return; }
  if (e.type === "turn") { const r = bubble(e.member); r.dots.textContent = "正在思考…"; drawStatus(); return; }
  if ((e.type === "text" || e.type === "step") && watching.has(e.member)) return;   // its notes arrive whole, folded
  if (e.type === "text") {
    const r = bubble(e.member); r.raw += e.text;
    r.text.innerHTML = markdown(r.raw); r.dots.textContent = "正在输入…"; scroll(); return;
  }
  if (e.type === "step") {
    const r = bubble(e.member);
    if (e.kind === "tool_start") {
      r.count++; r.tools.hidden = false; r.tools.querySelector("summary").textContent = `用了 ${r.count} 个工具`;
      const card = document.createElement("div"); r.tools.append(card);
      r.toolCards[e.id] = { card, p: { name: e.name, input: e.input, done: false } };
      drawTool(card, r.toolCards[e.id].p);
      r.dots.textContent = `正在用 ${e.name}…`;
    } else if (e.kind === "tool_end" && r.toolCards[e.id]) {
      const t = r.toolCards[e.id]; Object.assign(t.p, { output: e.output, error: e.error, patch: e.patch, done: true }); drawTool(t.card, t.p);
    } else if (e.kind === "retry") r.dots.textContent = `服务繁忙，正在重试（${e.attempt}/${e.max}）…`;
    scroll(); return;
  }
  if (e.type === "permission") { const r = bubble(e.member); r.dots.textContent = "等你确认…"; addPermission(r, e); return; }
  if (e.type === "pass") {
    const r = live[e.member];
    if (r) { r.el.remove(); delete live[e.member]; }
    watching.delete(e.member);
    drawStatus();
    if (e.quiet) return;
    const n = document.createElement("div"); n.className = "note"; n.textContent = `${(member(e.member) || {}).name || "成员"} 没有补充`; place(n); scroll(); return;
  }
  if (e.type === "member_error") {
    const r = live[e.member];
    if (r) { r.dots.remove(); r.el.classList.remove("live"); delete live[e.member]; }
    watching.delete(e.member);
    const n = document.createElement("div"); n.className = "note err"; n.textContent = `${(member(e.member) || {}).name || "成员"} 这次没能发言：${e.detail}`; place(n); scroll(); drawStatus(); return;
  }
  if (e.type === "checkpoint") { addChanges({ box: logEl }, e); return; }
  if (e.type === "paused") { status = "警报：等当前发言结束后暂停"; drawStatus(); return; }
  if (e.type === "plan") { if (room) { room.plan = e.plan; drawPlan(); } return; }
  if (e.type === "done") {
    for (const r of Object.values(live)) { r.dots.remove(); r.el.classList.remove("live"); }
    live = {}; watching.clear(); dropPending();
    status = e.status === "stopped" ? "已停止" : e.status === "paused" ? "已因警报暂停，发消息继续" : e.status === "failed" ? "出错：" + (e.detail || "") : "";
    drawStatus();
  }
}

// ---------- the plan ----------

const PLAN_STATES = { pending: "未批准", approved: "已批准待执行", done: "已执行", abandoned: "废弃" };
const DUTY_TAGS = { plan: ["架构师", "提交执行计划；只读，不改文件"], exec: ["执行单元", "只按你批准的计划执行，做完的步骤会在计划上标记"] };
let planOpen = true;

function drawPlan() {
  const box = $("plan"); box.textContent = "";
  const has = room && room.members.some(m => m.duty);
  const p = room && room.plan;
  box.hidden = !has && !p;
  if (box.hidden) return;
  const d = document.createElement("details"); d.open = planOpen; d.ontoggle = () => { planOpen = d.open; };
  const sum = document.createElement("summary");
  if (!p) {
    sum.innerHTML = `<b>执行计划</b><span class="pstate none">还没有</span>`;
    const h = document.createElement("div"); h.className = "hint";
    const who = room.members.filter(m => m.duty === "plan").map(m => m.name).join("、");
    h.textContent = who ? `等架构师（${who}）提交。提交后要你批准，执行单元才会动手。` : "还没有架构师：在成员设置里把一个成员的“计划职责”设为架构师。";
    d.append(sum, h); box.append(d); return;
  }
  const done = p.items.filter(i => i.done).length;
  const b = document.createElement("b"); b.textContent = `执行计划 v${p.version}「${p.title || "未命名"}」`;
  const st = document.createElement("span"); st.className = "pstate " + p.status; st.textContent = PLAN_STATES[p.status] || p.status;
  const pr = document.createElement("span"); pr.className = "pprog"; pr.textContent = `${done}/${p.items.length} 已执行 · 架构师 ${p.author_name}`;
  sum.append(b, st, pr);
  d.append(sum);
  const list = document.createElement("ol"); list.className = "pitems";
  for (const i of p.items) {
    const li = document.createElement("li"); li.className = i.done ? "done" : "";
    const c = document.createElement("input"); c.type = "checkbox"; c.checked = i.done;
    c.disabled = p.status !== "approved";
    c.title = p.status === "approved" ? (i.done ? "改回未执行" : "手动标记为已执行") : "只有已批准的计划能标记";
    c.onchange = () => { c.disabled = true; vs.postMessage({ type: "planMark", steps: [i.n], done: c.checked, version: p.version }); };
    const t = document.createElement("span"); t.className = "ptext"; t.textContent = i.text;
    li.append(c, t);
    if (i.done && i.by) { const by = document.createElement("span"); by.className = "pby"; by.textContent = i.by; li.append(by); }
    list.append(li);
  }
  d.append(list);
  const row = document.createElement("div"); row.className = "prow";
  const act = (label, cls, title, fn) => { const x = document.createElement("button"); x.className = "small " + cls; x.textContent = label; x.title = title; x.onclick = fn; row.append(x); };
  const setStatus = (status, then) => vs.postMessage({ type: "planSet", status, version: p.version, then });
  if (p.status === "pending") {
    act("批准", "main", "批准后执行单元就能按这份计划动手；架构师不能再改它", () => setStatus("approved"));
    if (!busy) act("批准并开始执行", "", "批准，并发一条消息让大家开始按计划执行", () => setStatus("approved", true));
  }
  if (p.status === "pending" || p.status === "approved")
    act("废弃", "", p.status === "approved" ? "没执行的步骤不再执行；之后架构师可以提交新计划" : "不采用这份计划；架构师可以重新提交", () => setStatus("abandoned"));
  const note = document.createElement("span"); note.className = "hint";
  note.textContent = { pending: "要你批准后才会执行。不满意就在下面说，架构师会提交新版替换它。", approved: "执行单元按计划执行，做完的步骤会打勾。", done: "全部执行完了。架构师可以提交下一份计划。", abandoned: "已废弃，没打勾的步骤不再执行。架构师可以提交新计划。" }[p.status] || "";
  row.append(note);
  d.append(row);
  box.append(d);
}

function drawStatus() {
  const names = ids => [...ids].map(id => (member(id) || {}).name).filter(Boolean).join("、");
  const speaking = names(Object.keys(live)), noting = names(watching);
  $("status").textContent = [status, speaking && speaking + " 正在发言", noting && noting + " 正在记录"].filter(Boolean).join(" · ");
}

function setBusy(on) {
  busy = on;
  $("send").textContent = on ? "插话" : "发送";
  $("send").title = on ? "讨论进行中：这条消息会插进讨论，成员下次发言时看到" : "发送";
  $("stop") && $("stop").remove();
  if (on) { const s = document.createElement("button"); s.id = "stop"; s.textContent = "停止"; s.onclick = () => vs.postMessage({ type: "stop" }); $("row").append(s); }
  $("summary").disabled = on || !room;
  drawPlan();
  if (!on) drawStatus();
}

function send(text) {
  text = (text ?? input.value).trim();
  if (!text || !room) return;
  vs.postMessage({ type: "send", text, to });
  if (text === input.value.trim()) input.value = "";
  follow = true;
}

// ---------- dialogs ----------

function showError(text) {
  const n = document.createElement("div"); n.className = "note err"; n.textContent = text; place(n); follow = true; scroll();
}

function dialog(title, body, buttons) {
  const d = $("dialog"); d.textContent = "";
  const h = document.createElement("h3"); h.textContent = title; d.append(h, body);
  const row = document.createElement("div"); row.className = "drow";
  for (const [label, cls, fn] of buttons) { const b = document.createElement("button"); b.textContent = label; if (cls) b.className = cls; b.onclick = fn; row.append(b); }
  d.append(row); $("modal").hidden = false;
}
const closeDialog = () => { $("modal").hidden = true; };
$("modal").onclick = e => { if (e.target.id === "modal") closeDialog(); };

function field(label, el) { const l = document.createElement("label"); l.className = "field"; l.textContent = label; l.append(el); return l; }
function select(options, value) {
  const s = document.createElement("select");
  for (const [v, t] of options) { const o = document.createElement("option"); o.value = v; o.textContent = t; s.append(o); }
  if (value !== undefined) s.value = value;
  return s;
}

function newRoom() {
  const body = document.createElement("div");
  const title = document.createElement("input"); title.placeholder = "比如：重构登录模块";
  const topic = document.createElement("textarea"); topic.rows = 4; topic.placeholder = "议题或项目说明（可以之后再改）";
  body.append(field("名称", title), field("议题", topic));
  const where = document.createElement("div"); where.className = "hint"; where.textContent = "工作目录：" + folder; body.append(where);
  dialog("新建协作室", body, [["取消", "", closeDialog], ["创建", "main", () => {
    vs.postMessage({ type: "newRoom", title: title.value, topic: topic.value }); closeDialog();
  }]]);
  title.focus();
}

function editMember(m) {
  if (busy) return showError("讨论进行中，停下来再改成员。");
  const isNew = !m;
  m = m ? { ...m } : { provider: (providers.find(p => p.ready) || providers[0] || {}).id, name: "", title: "", role: "" };
  const body = document.createElement("div");
  const name = document.createElement("input"); name.value = m.name; name.placeholder = "在讨论里叫什么，比如：老张、GLM-A";
  const prov = select(providers.map(p => [p.id, p.name + (p.ready ? "" : "（未连接）")]), m.provider);
  const model = document.createElement("select");
  const effort = document.createElement("select");
  const effortField = field("思考力度", effort);
  const fillModels = keep => {
    const info = models[prov.value] || {}; model.textContent = "";
    const list = info.models || [];
    for (const x of list) { const o = document.createElement("option"); o.value = x.id; o.textContent = x.name + (x.note ? `（${x.note}）` : ""); model.append(o); }
    if (!list.length) { const o = document.createElement("option"); o.value = ""; o.textContent = "由该连接决定"; model.append(o); }
    model.value = keep && list.some(x => x.id === m.model) ? m.model : (info.selected || (list[0] || {}).id || "");
    fillEfforts(keep);
  };
  const fillEfforts = keep => {
    const info = models[prov.value] || {};
    const item = (info.models || []).find(x => x.id === model.value);
    const list = item ? item.efforts || [] : [];
    effort.textContent = "";
    for (const x of list) { const o = document.createElement("option"); o.value = x; o.textContent = EFFORT_NAMES[x] || x; effort.append(o); }
    effortField.hidden = !list.length;
    effort.value = keep && list.includes(m.effort) ? m.effort : list.includes(info.shown_effort) ? info.shown_effort : list[0] || "";
  };
  prov.onchange = () => fillModels(false);
  model.onchange = () => fillEfforts(false);
  fillModels(true);
  // the list as it is now, not as it was when the page opened: new models show up as they arrive
  refillModels = () => { if (!$("modal").hidden && document.contains(model)) { const v = model.value; m.model = v; fillModels(true); } };
  vs.postMessage({ type: "reloadModels" });
  const tpl = select([["", "选一个角色模板…"], ...roles.map(r => [r.id, r.name]), ["__new", "＋ 新建角色模板…"]], "");
  const title = document.createElement("input"); title.value = m.title || ""; title.placeholder = "角色名，比如：架构师（可留空）";
  const role = document.createElement("textarea"); role.rows = 4; role.value = m.role || ""; role.placeholder = "这个成员负责什么、站在什么立场、说话风格……成员只会看到这里写的描述";
  tpl.onchange = () => {
    if (tpl.value === "__new") { tpl.value = ""; return editRole(null, () => editMember(m)); }
    const r = roles.find(x => x.id === tpl.value); if (r) { title.value = r.name; role.value = r.text; dutySel.value = guessDuty(r.name, r.text); }
  };
  const dutySel = select([["", "无（普通成员）"], ["plan", "架构师：只提交执行计划，只读"], ["exec", "执行单元：只按批准的计划执行"]], m.duty || "");
  const dutyField = field("计划职责", dutySel);
  const dutyHint = document.createElement("div"); dutyHint.className = "hint";
  dutyHint.textContent = "架构师写的计划公开给所有人，要你批准后执行单元才能动手；执行单元做完哪几步就在计划上标记哪几步。旁听成员没有计划职责。";
  const watch = document.createElement("label"); watch.className = "check";
  const watchBox = document.createElement("input"); watchBox.type = "checkbox"; watchBox.checked = !!m.watch;
  const watchText = document.createElement("span");
  watchText.innerHTML = "<b>旁听记录</b>：不参与轮流发言。每个成员说完、或你发消息后，它都会收到这段时间里的全部内容——每个人说的话、运行的命令、读写和编辑的文件、工具的输入和输出——按它的角色描述来记录。它只读，不改文件，不占轮次；写的记录所有成员都能看到，也会追加到记录文件。任何人（你或其他成员）@ 它，它都会单独回答。";
  watch.append(watchBox, watchText);
  const trig = document.createElement("textarea"); trig.rows = 3; trig.value = m.triggers || "";
  trig.placeholder = "要它盯住的情况，一行一条，比如：\n有人删除或覆盖了文件\n测试或命令运行失败\n执行单元做了已批准计划以外的事";
  const onTrig = select([["say", "公开发一条警报，讨论继续"], ["pause", "发警报，并在下一位发言前暂停讨论"]], m.on_trigger || "say");
  const trigBox = document.createElement("div"); trigBox.className = "trigbox";
  const trigHint = document.createElement("div"); trigHint.className = "hint";
  trigHint.textContent = "它每看完一段就会对照这些条件，有确凿依据时发一条醒目的警报，所有人都能看到，可以 @ 要处理的人。由模型判断，可能漏报或误报；它在旁边并行看，警报会比事情稍晚一点。留空就只记录。";
  trigBox.append(field("触发条件", trig), field("触发后", onTrig), trigHint);
  const syncDuty = () => { dutySel.disabled = watchBox.checked; if (watchBox.checked) dutySel.value = ""; trigBox.hidden = !watchBox.checked; };
  watchBox.onchange = syncDuty; syncDuty();
  const saveTpl = document.createElement("button"); saveTpl.className = "link"; saveTpl.textContent = "把这个角色存为模板";
  saveTpl.onclick = () => {
    if (!title.value.trim()) return title.focus();
    const same = roles.find(r => r.name === title.value.trim());
    vs.postMessage({ type: "saveRole", role: { id: same && same.id, name: title.value, text: role.value } });
    saveTpl.textContent = same ? "已更新模板" : "已存为模板";
  };
  body.append(field("名字", name), field("连接", prov), field("模型", model), effortField,
              field("角色模板", tpl), field("角色", title), field("角色描述", role), saveTpl, dutyField, dutyHint, watch, trigBox);
  const isLocal = pid => !!(providers.find(p => p.id === pid) || {}).local;
  const warn = document.createElement("div"); warn.className = "hint warn"; body.append(warn);
  const checkLocal = () => {
    warn.textContent = isLocal(prov.value) && room.members.some(x => x.id !== m.id && isLocal(x.provider))
      ? "已经有一个本地模型成员了。本地模型只能轮流加载，内存紧张时会很慢。" : "";
  };
  prov.addEventListener("change", checkLocal); checkLocal();
  dialog(isNew ? "添加成员" : `编辑成员：${m.name}`, body, [["取消", "", closeDialog], [isNew ? "添加" : "保存", "main", () => {
    const next = { ...m, name: name.value.trim(), provider: prov.value, model: model.value, effort: effortField.hidden ? "" : effort.value, title: title.value.trim(), role: role.value.trim(), watch: watchBox.checked, duty: watchBox.checked ? "" : dutySel.value,
      triggers: watchBox.checked ? trig.value.trim() : "", on_trigger: onTrig.value };
    saveMembers(isNew ? [...room.members, next] : room.members.map(x => x.id === m.id ? next : x));
    closeDialog();
  }]]);
  name.focus();
}

function guessDuty(name, text) {    // as the server guesses for members from before plans
  if (/架构/.test(name || "")) return "plan";
  if (/执行单元|(规划好|批准)\S{0,8}?计划/.test((name || "") + (text || ""))) return "exec";
  return "";
}

function editRole(r, back) {
  const body = document.createElement("div");
  const name = document.createElement("input"); name.value = r ? r.name : ""; name.placeholder = "比如：安全专家";
  const text = document.createElement("textarea"); text.rows = 6; text.value = r ? r.text : ""; text.placeholder = "这个角色负责什么、立场、关注点、说话风格……";
  body.append(field("名称", name), field("描述", text));
  dialog(r ? "编辑角色模板" : "新建角色模板", body, [["取消", "", () => back ? back() : closeDialog()], ["保存", "main", () => {
    if (!name.value.trim()) return name.focus();
    vs.postMessage({ type: "saveRole", role: { id: r && r.id, name: name.value, text: text.value } });
    pendingBack = back || manageRoles;
  }]]);
  name.focus();
}
let pendingBack = null;
let refillModels = () => {};

function manageRoles() {
  const body = document.createElement("div"); body.className = "rolelist";
  if (!roles.length) body.innerHTML = `<div class="hint">没有模板了。新建一个吧。</div>`;
  for (const r of roles) {
    const row = document.createElement("div"); row.className = "rolerow";
    const t = document.createElement("div"); t.innerHTML = `<b></b><div class="hint"></div>`;
    t.querySelector("b").textContent = r.name; t.querySelector(".hint").textContent = r.text;
    const edit = document.createElement("button"); edit.className = "small"; edit.textContent = "编辑"; edit.onclick = () => editRole(r);
    const del = document.createElement("button"); del.className = "small"; del.textContent = "删除";
    del.onclick = () => { pendingBack = manageRoles; vs.postMessage({ type: "deleteRole", id: r.id, name: r.name }); };
    row.append(t, edit, del); body.append(row);
  }
  dialog("角色模板", body, [["新建模板", "", () => editRole(null)], ["关闭", "main", closeDialog]]);
}

// ---------- wiring ----------

$("newRoom").onclick = newRoom;
$("addMember").onclick = () => room && editMember(null);
$("roles").onclick = manageRoles;
$("connections").onclick = () => vs.postMessage({ type: "connections" });
$("minutes").onclick = () => room && vs.postMessage({ type: "openMinutes" });
$("clear").onclick = () => vs.postMessage({ type: "clearRoom" });
$("order").onchange = e => vs.postMessage({ type: "updateRoom", changes: { settings: { order: e.target.value } } });
$("idle").onchange = e => vs.postMessage({ type: "updateRoom", changes: { settings: { idle: +e.target.value } } });
$("limit").onchange = e => vs.postMessage({ type: "updateRoom", changes: { settings: { limit: +e.target.value } } });
$("rounds").onchange = e => vs.postMessage({ type: "updateRoom", changes: { settings: { rounds: +e.target.value } } });
$("permission").onchange = e => vs.postMessage({ type: "permission", mode: e.target.value });
$("title").onchange = e => vs.postMessage({ type: "updateRoom", changes: { title: e.target.value } });
const fitTopic = () => { const t = $("topic"); t.style.height = "auto"; t.style.height = Math.min(160, t.scrollHeight + 2) + "px"; };
$("topic").oninput = fitTopic;
$("topic").onchange = e => vs.postMessage({ type: "updateRoom", changes: { topic: e.target.value } });
$("send").onclick = () => send();
$("summary").onclick = () => {
  if (!room || !room.members.length) return;
  const lead = room.members.find(m => /主持/.test(m.title || "")) || room.members[0];
  to = [lead.id]; drawTo(); send(SUMMARY); to = []; drawTo();
};
input.addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
document.addEventListener("click", e => {
  const b = e.target.closest && e.target.closest("button.copy");
  if (!b) return;
  const code = b.closest(".code");
  vs.postMessage({ type: "copy", text: b.dataset.text !== undefined ? b.dataset.text : code.querySelector("code").textContent });
  b.textContent = "已复制"; setTimeout(() => { b.textContent = "复制"; }, 1200);
});

function drawAll() { drawRooms(); drawMembers(); drawSettings(); drawTo(); drawPlan(); }

window.addEventListener("message", ({ data: m }) => {
  if (m.type === "init") {
    rooms = m.rooms || []; roles = m.roles || []; providers = m.providers || []; models = m.models || {};
    permission = m.permission; folder = m.folder; drawAll(); setBusy(m.busy);
    if (!room) drawEmpty();
  } else if (m.type === "rooms") { rooms = m.items; drawRooms(); }
  else if (m.type === "roles") {
    roles = m.items;
    if (pendingBack) { const b = pendingBack; pendingBack = null; b(); }
  }
  else if (m.type === "room") { room = m.room; entries = m.log || []; to = []; status = ""; drawAll(); drawLog(); drawStatus(); }
  else if (m.type === "roomInfo") { room = m.room; drawAll(); }
  else if (m.type === "models") { models = m.items || models; refillModels(); }
  else if (m.type === "event") onEvent(m.event);
  else if (m.type === "busy") setBusy(m.on);
  else if (m.type === "permission") { permission = m.mode; $("permission").value = m.mode; }
  else if (m.type === "undone") {
    const card = document.querySelector(`.changes[data-card="${CSS.escape(String(m.card))}"]`);
    if (card) for (const row of card.querySelectorAll(".cfile")) if ((m.paths || []).includes(row.dataset.path)) row.classList.add("undone");
  }
  else if (m.type === "planUpdate") {
    if (!room) return;
    room.plan = m.plan; drawPlan();
    const have = new Set(entries.map(e => e.seq));   // the user's own plan changes, noted in the record
    for (const e of m.log || []) if (!have.has(e.seq) && e.from === "user" && e.kind === "note") { entries.push(e); drawEntry(e); }
    scroll();
  }
  else if (m.type === "error") { showError(m.text); drawPlan(); }
});
drawAll(); drawEmpty();
vs.postMessage({ type: "ready" });
