"""Collaboration rooms: several AIs, from any providers (the same one more than once is fine),
talking over one topic or project. Each member is its own CLI session; what the others said since
its last turn comes with its next one, so everyone sees everyone, whichever CLI runs them.

    ~/.carnot/rooms/<id>/room.json   title, topic, members (with their sessions), settings
    ~/.carnot/rooms/<id>/log.jsonl   what was said, in order; the members may read it too
    ~/.carnot/rooms/<id>/activity.jsonl   every turn in full: its words and each tool call, in and out
    ~/.carnot/rooms/<id>/minutes.md   what the watching members (recorders) wrote

A watching member takes no turns. After each turn, and each message from the user, it gets all of
what happened, actions included, and writes what its role asks for. It works alongside the
discussion, which doesn't wait for it.
"""
import contextlib
import fcntl
import json
import os
import queue
import re
import secrets
import shutil
import threading
import time

import providers
import shared

ROOMS = os.path.join(shared.HOME, "rooms")
SAFE_ID = re.compile(r"[a-z0-9]{6,32}")
ORDERS = ("turns", "together")          # one after another, seeing each other; or all at once
MAX_ROUNDS = 6
PASS = re.compile(r"^\s*\[?PASS\]?\s*[。.]?\s*$", re.I)
CATCH_UP_CHARS = 40000                  # a member new to the room gets at most this much of the past
WATCH_INPUT_CHARS = 6000                # what a watcher is shown of one tool call's input
WATCH_OUTPUT_CHARS = 4000               # and of its output; all of it is in activity.jsonl
ROLES_FILE = os.path.join(shared.HOME, "room_roles.json")
# Only the first list of templates; after that they're the user's to change or delete
PRESET_ROLES = [
    ("主持人", "主持讨论：理清议题，推动大家收敛，适时总结共识、分歧和下一步。"),
    ("架构师", "负责整体方案和架构取舍，关注可维护性、边界和长期代价。"),
    ("实现者", "负责把方案落到代码，关注可行性、细节和工作量。"),
    ("审查者", "负责审查方案和代码，找出 bug、漏洞和遗漏的情况。"),
    ("挑刺者", "专门提反对意见，找方案里的假设和风险，逼大家把理由讲清楚。"),
    ("产品", "站在用户的角度，关注需求是否真实、体验是否顺畅、优先级是否合理。"),
    ("具有执行经验的原始执行者", "最初执行这个项目的原始执行 agent，对于执行该项目具有相当的经验，了解执行过程中的失败点和尝试过的解决方案以及成功的经验"),
    ("全知卡诺", "负责彻底，完全地阅读所有记录，代码，联网搜索各种相关信息，并基于信息在讨论中给出观点和建议"),
    ("原初卡诺", "最初执行这个项目的原始执行 agent，对于执行该项目具有相当的经验，了解执行过程中的失败点和尝试过的解决方案以及成功的经验"),
    ("洞察卡诺", "负责所有逻辑推导，进行形式逻辑的检查，挖掘未被语言显式提及但客观存在的物理边界，和未被直接说出的前提，并基于这些前提结合逻辑推理能力给出有效洞察"),
    ("记录官", "“我来到，我看见，我记录”忠实记录并存档每一个协作者的话语，代码和文件修改，终端命令，电脑操作等一系列动作，只记录，不评价，不做别的实行，只有在被问到或@到的时候才根据已记录的事实回答。"),
    ("效率卡诺", "按照已经规划好的执行计划执行任务，在架构师未敲定执行计划前直接说跳过，然后跳过发言"),
    ("审判卡诺", "负责审查方案和代码，找出 bug、漏洞和遗漏的情况。"),
]
_lock = threading.RLock()


def _dir(rid):
    if not SAFE_ID.fullmatch(rid or ""):
        raise ValueError("协作室的编号不对")
    return os.path.join(ROOMS, rid)


def log_path(rid):
    return os.path.join(_dir(rid), "log.jsonl")


def activity_path(rid):
    return os.path.join(_dir(rid), "activity.jsonl")


def minutes_path(rid):
    return os.path.join(_dir(rid), "minutes.md")


def _write_json(path, data):
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class _Locked:
    """Across processes: the extension may post while a discussion is running."""
    def __init__(self, rid):
        self.path = os.path.join(_dir(rid), ".lock")

    def __enter__(self):
        _lock.acquire()
        self.f = open(self.path, "a")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()
        _lock.release()


# ---------- role templates ----------

def roles():
    try:
        with open(ROLES_FILE, encoding="utf-8") as f:
            items = json.load(f)
        if isinstance(items, list):
            return items
    except (OSError, ValueError):
        pass
    items = [{"id": "r" + secrets.token_hex(3), "name": n, "text": t} for n, t in PRESET_ROLES]
    os.makedirs(shared.HOME, exist_ok=True)
    _write_json(ROLES_FILE, items)
    return items


def save_role(name, text, rid=None):
    name, text = str(name or "").strip()[:24], str(text or "").strip()[:600]
    if not name:
        raise ValueError("角色要有个名字")
    with _lock:
        items = roles()
        for r in items:
            if r["id"] == rid:
                r.update(name=name, text=text)
                break
        else:
            items.append({"id": "r" + secrets.token_hex(3), "name": name, "text": text})
        _write_json(ROLES_FILE, items)
        return items


def delete_role(rid):
    with _lock:
        items = [r for r in roles() if r["id"] != rid]
        _write_json(ROLES_FILE, items)
        return items


# ---------- rooms ----------

def _clean_member(m, old=None):
    old = old or {}
    pid = m.get("provider") or old.get("provider")
    if pid not in providers.PROVIDERS:
        raise ValueError(f"没有这个连接：{pid}")
    name = str(m.get("name") or "").strip()[:24] or providers.PROVIDERS[pid]["name"]
    out = {"id": old.get("id") or m.get("id") or "m" + secrets.token_hex(3),
           "name": name, "provider": pid,
           "model": str(m.get("model") or "")[:120], "effort": str(m.get("effort") or "")[:20],
           "title": str(m.get("title") or "")[:24],     # the role's name, as shown
           "role": str(m.get("role") or "")[:2000],     # what it is told the role is
           "watch": bool(m.get("watch")),               # takes no turns; sees every turn in full
           "watched": old.get("watched", 0),
           "session": old.get("session", m.get("session") if not old else None), "seen": old.get("seen", 0),
           "fork": old.get("fork", bool(m.get("fork")) if not old else False)}
    if out["provider"] != old.get("provider", pid) or out["model"] != old.get("model", out["model"]):
        out["session"], out["seen"], out["fork"], out["watched"] = None, 0, False, 0   # another AI: it starts from the record, not a session it can't open
    return out


def _clean_settings(s, old=None):
    s, old = s or {}, old or {"order": "turns", "rounds": 2}
    order = s.get("order", old["order"])
    try:
        rounds = int(s.get("rounds", old["rounds"]))
    except (TypeError, ValueError):
        rounds = old["rounds"]
    return {"order": order if order in ORDERS else "turns", "rounds": max(1, min(MAX_ROUNDS, rounds))}


def _unique_names(members):
    seen = {}
    for m in members:
        base, n = m["name"], 1
        while m["name"] in seen:
            n += 1
            m["name"] = f"{base}{n}"
        seen[m["name"]] = True
    return members


def create(title, topic, cwd, members=(), settings=None):
    rid = secrets.token_hex(6)
    os.makedirs(_dir(rid), exist_ok=True)
    room = {"id": rid, "title": (title or "").strip()[:60] or "新协作室", "topic": (topic or "").strip()[:4000],
            "cwd": cwd, "created": time.time(), "updated": time.time(),
            "members": _unique_names([_clean_member(m) for m in members]), "settings": _clean_settings(settings)}
    _write_json(os.path.join(_dir(rid), "room.json"), room)
    open(log_path(rid), "a").close()
    return room


def get(rid):
    try:
        with open(os.path.join(_dir(rid), "room.json"), encoding="utf-8") as f:
            room = json.load(f)
    except (OSError, ValueError):
        return None
    room["minutes"], room["activity"] = minutes_path(rid), activity_path(rid)
    return room


def _save(room):
    room = {k: v for k, v in room.items() if k not in ("minutes", "activity")}
    room["updated"] = time.time()
    _write_json(os.path.join(_dir(room["id"]), "room.json"), room)


def update(rid, changes):
    with _Locked(rid):
        room = get(rid)
        if not room:
            raise ValueError("没有这个协作室")
        if "title" in changes:
            room["title"] = str(changes["title"]).strip()[:60] or room["title"]
        if "topic" in changes:
            room["topic"] = str(changes["topic"]).strip()[:4000]
        if "cwd" in changes and changes["cwd"]:
            room["cwd"] = changes["cwd"]
        if "members" in changes:
            old = {m["id"]: m for m in room["members"]}
            room["members"] = _unique_names([_clean_member(m, old.get(m.get("id"))) for m in changes["members"]])
        if "settings" in changes:
            room["settings"] = _clean_settings(changes["settings"], room["settings"])
        _save(room)
        return room


def set_member(rid, mid, **values):
    """A running discussion's bookkeeping: a member's session and how far it has read."""
    with _Locked(rid):
        room = get(rid)
        for m in room["members"] if room else []:
            if m["id"] == mid:
                m.update(values)
                _save(room)
                return


def delete(rid):
    shutil.rmtree(_dir(rid), ignore_errors=True)


def listing():
    out = []
    if os.path.isdir(ROOMS):
        for rid in os.listdir(ROOMS):
            room = SAFE_ID.fullmatch(rid) and get(rid)
            if room:
                out.append({k: room[k] for k in ("id", "title", "topic", "cwd", "updated")} |
                           {"members": [{k: m[k] for k in ("name", "provider", "model")} for m in room["members"]]})
    return sorted(out, key=lambda r: -r["updated"])


# ---------- what was said ----------

def read_log(rid, since=0):
    out = []
    try:
        with open(log_path(rid), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("seq", 0) > since:
                    out.append(e)
    except OSError:
        pass
    return out


def _last_seq(rid):
    entries = read_log(rid)
    return entries[-1]["seq"] if entries else 0


def append(rid, sender, text, to=None, kind="msg", name=None, **extra):
    """sender: "user", or a member id. to: member ids it's meant for; None is everyone."""
    with _Locked(rid):
        room = get(rid)
        if not room:
            raise ValueError("没有这个协作室")
        name = name or "用户" if sender == "user" else name or next((m["name"] for m in room["members"] if m["id"] == sender), sender)
        entry = {"seq": _last_seq(rid) + 1, "t": time.time(), "from": sender, "name": name, "text": text,
                 "to": list(to) if to else None, "kind": kind, **extra}
        with open(log_path(rid), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _save(room)
        return entry


def say(rid, text, to=None):
    """A message from the user: in the record everyone reads, and in the full account watchers get."""
    entry = append(rid, "user", text, to)
    record(rid, {"kind": "user", "text": text, "to": entry["to"], "said": entry["seq"]})
    return entry


def read_activity(rid, since=0):
    out = []
    with contextlib.suppress(OSError), open(activity_path(rid), encoding="utf-8") as f:
        for line in f:
            with contextlib.suppress(ValueError):
                e = json.loads(line)
                if e.get("aseq", 0) > since:
                    out.append(e)
    return out


def record(rid, entry):
    with _Locked(rid):
        last = read_activity(rid)
        entry = {"aseq": (last[-1]["aseq"] if last else 0) + 1, "t": time.time(), **entry}
        with open(activity_path(rid), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry


def add_minutes(rid, name, text):
    with _Locked(rid), open(minutes_path(rid), "a", encoding="utf-8") as f:
        f.write(f"\n## {time.strftime('%Y-%m-%d %H:%M:%S')} · {name}\n\n{text.strip()}\n")


def from_conversation(sid, provider, cwd):
    """A room that carries on a chat: what was said becomes its record, and the chat's AI its first
    member, on a copy of its own session where the CLI can make one, so it remembers everything."""
    import sessions
    conv = sessions.get(sid)
    if not conv:
        raise ValueError("没有这个对话")
    session = sessions.native(sid, provider)
    first = {"name": providers.PROVIDERS[provider]["name"], "provider": provider,
             "session": session, "fork": bool(session) and providers.PROVIDERS[provider]["engine"] == "claude"}
    room = create(conv.get("title") or "转入的对话", "", cwd, [first])
    mid = room["members"][0]["id"]
    names = {pid: p["name"] for pid, p in providers.PROVIDERS.items()}
    append(room["id"], "user", f"以下是从对话「{conv.get('title') or ''}」转入的记录。", kind="note")
    for m in sessions.history(sid, 100000):
        text = (m.get("text") or "").strip()
        if not text:
            continue
        if m["role"] == "user":
            append(room["id"], "user", text)
        else:
            pid = m.get("provider") or provider
            # its own words are in its session already; another AI's are only in the record
            sender = mid if pid == provider else f"past:{pid}"
            append(room["id"], sender, text, provider=pid, imported=True,
                   name=None if sender == mid else f"{names.get(pid, pid)}（之前）")
    if session:   # it has read all of that, in its own session
        set_member(room["id"], mid, seen=_last_seq(room["id"]))
    return get(room["id"])


def clear_log(rid):
    """A fresh start: the record goes, and every member forgets its session."""
    with _Locked(rid):
        room = get(rid)
        open(log_path(rid), "w").close()
        open(activity_path(rid), "w").close()     # minutes.md stays: it's what the recorders made
        for m in room["members"]:
            m["session"], m["seen"], m["watched"] = None, 0, 0
        _save(room)
        return room


# ---------- what a member is told ----------

def label(m):
    p = providers.PROVIDERS.get(m["provider"], {})
    return f"{m['name']}（{p.get('name', m['provider'])}{' · ' + m['model'] if m.get('model') else ''}）"


def system_prompt(room, me):
    lines = [f"# 你在 Carnot 协作室「{room['title']}」里",
             "这是一个多个 AI 和用户一起讨论、规划、分工干活的群聊。每个成员是一个独立的 AI，可能来自不同厂商。"
             "你能看到其他成员的发言，你的发言他们也都能看到。"]
    if room.get("topic"):
        lines.append(f"\n## 议题\n{room['topic']}")
    lines.append("\n## 成员\n- 用户：发起人，最终做决定的人")
    for m in room["members"]:
        mine = "  ← 这是你" if m["id"] == me["id"] else ""
        lines.append(f"- {label(m)}：{(m.get('title') + '，') if m.get('title') else ''}{m.get('role') or '普通成员'}{mine}")
    lines.append(f"""
## 你是「{me['name']}」{('，角色：' + me['title']) if me.get('title') else ''}
{me.get('role') or '以你自己的判断参与讨论。'}

## 规则
1. 只代表你自己发言，不要替别人说话，不要模仿其他成员的格式写出他们的发言。
2. 不要复述别人已经说过的内容。直接回应、补充或反驳；有分歧就讲清楚理由。同意就简单说同意，把篇幅留给新东西。
3. 发言要简洁，一次聚焦几个要点。想让某个成员回应，就写 @名字。
4. 如果这一轮你没有新的、有价值的内容，只回复 [PASS] 这一个词，不要写别的。
5. 需要动手时，可以在项目目录 {room.get('cwd') or '（未指定）'} 里读写文件、运行命令。其他成员可能也在改同一个项目，改之前先看文件现状；分了工就只做分给你的部分。
6. 用户发的消息里如果点名只给某些成员，没点到你的就不用回应用户那条。
7. 完整的发言记录在 {log_path(room['id'])}（每行一条 JSON），需要回看时可以读取。""")
    if any(m.get("watch") for m in room["members"]):
        lines.append(f"8. 标着“旁听”的成员不参与轮流发言，只在旁边看着并记录；它写的记录在 {minutes_path(room['id'])}，需要时可以读取。")
    return "\n".join(lines)


def watch_system_prompt(room, me):
    lines = [f"# 你在 Carnot 协作室「{room['title']}」里旁听",
             "这是一个多个 AI 和用户一起讨论、规划、分工干活的群聊。每个成员是一个独立的 AI，可能来自不同厂商。"]
    if room.get("topic"):
        lines.append(f"\n## 议题\n{room['topic']}")
    lines.append("\n## 成员\n- 用户：发起人，最终做决定的人")
    for m in room["members"]:
        mine = "  ← 这是你" if m["id"] == me["id"] else ""
        tag = "（旁听）" if m.get("watch") else ""
        lines.append(f"- {label(m)}{tag}：{(m.get('title') + '，') if m.get('title') else ''}{m.get('role') or '普通成员'}{mine}")
    lines.append(f"""
## 你是「{me['name']}」{('，角色：' + me['title']) if me.get('title') else ''}
{me.get('role') or '忠实记录协作室里发生的一切。'}

## 你的工作方式
1. 你不参与轮流发言。每当有成员说完一段、或者用户发了消息，你都会收到这段时间里的全部材料：每个人说的话，以及他们做的每一个操作（运行的命令、读写和编辑的文件、调用的工具，连同输入和输出），按发生的顺序排列。
2. 按你的角色要求处理这些材料。角色没有别的要求时，就忠实记录：谁、什么时候、说了什么、做了什么、结果如何。不要编造材料里没有的内容，不要漏掉操作；材料里标明被截断的地方照实注明。
3. 你写的内容会原样追加到记录文件 {minutes_path(room['id'])}，在协作室里折叠显示，不算发言，其他成员不会自动收到，需要时他们会去读这个文件。直接写记录本身，不要写“记录一条”之类的开场白。
4. 如果这批材料里没有任何需要记录的内容，只回复 [PASS] 这一个词。
5. 用户 @ 你提问时，根据你看到的全部内容直接回答。
6. 你是只读的，不要修改项目文件。需要核对时可以读取文件；所有操作的完整原始记录在 {activity_path(room['id'])}（每行一条 JSON，字段 aseq 是编号）。""")
    return "\n".join(lines)


def _clip(text, limit, what, where):
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, indent=1)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（{what}共 {len(text)} 字，这里只给前 {limit} 字；完整内容见 {where}）"


def _when(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def _render_activity(room, e):
    names = {m["id"]: m for m in room["members"]}
    where = f"{activity_path(room['id'])} 第 {e['aseq']} 条"
    if e["kind"] == "user":
        to = f" → 只发给 {'、'.join(names[i]['name'] for i in e['to'] if i in names)}" if e.get("to") else " → 全体"
        return f"## [{_when(e['t'])}] 用户{to}\n{e['text']}"
    m = names.get(e["member"]) or {"name": e.get("name", "?"), "provider": e.get("provider", ""), "model": e.get("model", "")}
    result = {"ok": "完成", "stopped": "被停止", "pass": "没有补充（PASS）"}.get(e.get("status"), f"出错：{e.get('detail', '')}")
    out = [f"## [{_when(e['t'])}] {label(dict(m, model=e.get('model') or m.get('model')))} 第 {e.get('round', 1)} 轮，结果：{result}"]
    n = 0
    for p in e.get("parts", []):
        if p["type"] == "text" and p["text"].strip():
            out.append(f"说：\n{p['text'].strip()}")
        elif p["type"] == "tool":
            n += 1
            inp = p.get("input") or {}
            shown = inp.get("command") if isinstance(inp, dict) and isinstance(inp.get("command"), str) else inp
            out.append(f"操作 {n}：{p['name']}{'（失败）' if p.get('error') else ''}\n输入：\n```\n{_clip(shown, WATCH_INPUT_CHARS, '输入', where)}\n```")
            if p.get("output"):
                out.append(f"输出：\n```\n{_clip(p['output'], WATCH_OUTPUT_CHARS, '输出', where)}\n```")
            elif not p.get("done"):
                out.append("（没有结果：这个操作没有完成）")
    if n == 0:
        out.append("（这一轮没有操作）")
    return "\n".join(out)


def watch_prompt(room, me, entries, answer):
    blocks = [_render_activity(room, e) for e in entries]
    if not me.get("session"):        # new here: what was said before the full account began
        covered = {e.get("said") for e in read_activity(room["id"])}
        earlier = [_format(e) for e in read_log(room["id"]) if e["seq"] not in covered
                   and e.get("kind") != "minutes" and e["from"] != me["id"]]
        kept, size = [], 0
        for b in reversed(earlier):
            size += len(b)
            if size > CATCH_UP_CHARS:
                kept.append(f"（更早的发言省略了，见 {log_path(room['id'])}）")
                break
            kept.append(b)
        if kept:
            blocks.insert(0, "# 你加入之前的发言（只有文字，没有操作记录）\n\n" + "\n\n".join(reversed(kept)))
    body = "\n\n".join(blocks) if blocks else "（没有新的动态）"
    ask = ("用户在上面 @ 了你，请回答用户。" if answer
           else "请按你的角色处理这批材料。没有需要记录的内容就只回复 [PASS]。")
    return f"# 新的动态（按时间顺序）\n\n{body}\n\n---\n{ask}"


def _format(e):
    to = f" → {'、'.join(e['to_names'])}" if e.get("to_names") else ""
    who = "用户" if e["from"] == "user" else e["name"]
    if e.get("kind") == "note":
        return f"（{e['text']}）"
    return f"【{who}{to}】\n{e['text']}"


def turn_prompt(room, me, round_no, rounds):
    """What happened since this member last spoke, and that it's its turn."""
    entries = [e for e in read_log(room["id"], me.get("seen", 0) if me.get("session") else 0)
               if e["from"] != me["id"] and e.get("kind") != "minutes"]
    names = {m["id"]: m["name"] for m in room["members"]}
    for e in entries:
        if e.get("to"):
            e["to_names"] = [names.get(i, i) for i in e["to"]]
    blocks = [_format(e) for e in entries]
    if not me.get("session"):        # new here: as much of the past as fits, newest kept
        kept, size = [], 0
        for b in reversed(blocks):
            size += len(b)
            if size > CATCH_UP_CHARS:
                kept.append(f"（更早的发言省略了，见 {log_path(room['id'])}）")
                break
            kept.append(b)
        blocks = list(reversed(kept))
    head = "# 自你上次发言以来的新消息" if me.get("session") else "# 到目前为止的发言"
    body = "\n\n".join(blocks) if blocks else "（没有新消息）"
    where = f"第 {round_no} 轮（最多 {rounds} 轮）" if rounds > 1 else "这一轮"
    return f"{head}\n\n{body}\n\n---\n现在轮到你（{me['name']}）发言，{where}。没有新内容就只回复 [PASS]。"


def is_pass(text):
    return bool(PASS.match(text or ""))


# ---------- a discussion ----------

class Discussion:
    """Runs one message from the user through the room: up to settings.rounds rounds, each member
    once a round, in turn or all at once. A round where nobody has anything new ends it. Watching
    members get every turn in full as it ends, in a thread of their own.
    out(dict) gets what happens, each event tagged with its member; ask(member_id, request)
    answers Claude Code's questions."""

    _local = threading.Lock()   # one local model at a time: they share the GPU's memory

    def __init__(self, rid, cwd, permission, out, ask=None, log=None):
        self.rid, self.cwd, self.permission = rid, cwd, permission
        self.out, self.ask, self.log = out, ask, log or (lambda m: None)
        self.stopping = False
        self.agents = {}
        self._news = None        # tells the watchers there's more to see

    def stop(self):
        self.stopping = True
        for a in list(self.agents.values()):
            a.stop()
        if self._news:
            self._news.put(None)

    def run(self, text="", to=None):
        room = get(self.rid)
        if not room:
            raise ValueError("没有这个协作室")
        ids = [m["id"] for m in room["members"]]
        watchers = [m["id"] for m in room["members"] if m.get("watch")]
        to = [i for i in (to or []) if i in ids] or None
        if text.strip():
            self.out({"type": "said", "entry": say(self.rid, text.strip(), to)})
        if not ids:
            return "empty"
        asked = [i for i in to or [] if i in watchers]
        speakers = [i for i in to] if to else [i for i in ids if i not in watchers]
        speakers = [i for i in speakers if i not in watchers]
        watching = None
        if watchers:
            self._news = queue.SimpleQueue()
            watching = threading.Thread(target=self._watch, daemon=True)
            watching.start()
            self._news.put(("asked", asked) if asked else "news")
        try:
            return self._rounds(room, speakers, 1 if to else room["settings"]["rounds"])
        finally:
            if watching:                      # they see the last turns too before it's over
                self._news.put(None)
                watching.join()

    def _rounds(self, room, speakers, rounds):
        if not speakers:
            return "ok"
        together = room["settings"]["order"] == "together" and len(speakers) > 1
        for r in range(1, rounds + 1):
            self.out({"type": "round", "n": r, "of": rounds})
            if together:
                results = {}
                threads = [threading.Thread(target=lambda i=i: results.__setitem__(i, self.turn(i, r, rounds)), daemon=True)
                           for i in speakers]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                said = [results.get(i) for i in speakers]
            else:
                said = []
                for i in speakers:
                    if self.stopping:
                        break
                    said.append(self.turn(i, r, rounds))
            if self.stopping:
                return "stopped"
            if "said" not in said:      # nobody added anything, or nobody could
                break
        return "ok"

    def _agent(self, me, permission, system, on_text, asks=True):
        import agent_core          # here, so the rest of this module needs no CLI
        mid = me["id"]
        return agent_core.Agent(
            me["provider"], self.cwd, permission, system=system, session=me.get("session"),
            add_dirs=[_dir(self.rid)], model=me.get("model") or None, effort=me.get("effort") or None,
            on_text=on_text, on_step=lambda s: self.out({"type": "step", "member": mid, **s}),
            on_permission=(lambda q: self.ask(mid, q)) if self.ask and asks else None,
            on_session=lambda s: set_member(self.rid, mid, session=s, fork=False), fork=bool(me.get("fork")),
            on_log=lambda m: self.log(f"[room {me['name']}] {m}"), may_schedule=False)

    def _go(self, me, agent, prompt):
        local = providers.PROVIDERS[me["provider"]].get("local")
        self.agents[me["id"]] = agent
        try:
            if local:
                self._local.acquire()
            return ("stopped", "") if self.stopping else agent.run(prompt)
        finally:
            if local:
                self._local.release()
            self.agents.pop(me["id"], None)

    def _failed(self, me, status, detail):
        why = {"auth": "登录或 key 有问题", "missing": f"没有安装 {detail}"}.get(status, detail)
        self.out({"type": "member_error", "member": me["id"], "status": status, "detail": why})
        append(self.rid, me["id"], f"{me['name']} 这次没能发言：{why}", kind="note")

    def turn(self, mid, round_no, rounds, retried=False):
        import agent_core
        room = get(self.rid)
        me = next((m for m in room["members"] if m["id"] == mid), None)
        if not me or self.stopping:
            return "gone"
        if not retried:
            self.out({"type": "turn", "member": mid, "round": round_no})
        seen = _last_seq(self.rid)
        said = []
        def on_text(t):
            said.append(t)
            self.out({"type": "text", "member": mid, "text": t})
        agent = self._agent(me, self.permission, system_prompt(room, me), on_text)
        status, detail = self._go(me, agent, turn_prompt(room, me, round_no, rounds))
        if status == "no_conversation" and not retried:   # the CLI lost the session: start over from the record
            set_member(self.rid, mid, session=None, seen=0)
            return self.turn(mid, round_no, rounds, retried=True)
        text = "".join(said).strip()
        passed = status == "ok" and is_pass(text)
        if status == "ok":
            set_member(self.rid, mid, seen=seen)
        entry = None
        if text and not passed:
            tools = [{"name": p["name"], "brief": agent_core.brief(p.get("input"))[:80], "error": p.get("error", False)}
                     for p in agent.parts if p["type"] == "tool"][:40]
            entry = append(self.rid, mid, text, tools=tools, provider=me["provider"], model=agent.resolve()[0] or "")
            self.out({"type": "said", "entry": entry})
        record(self.rid, {"kind": "turn", "member": mid, "name": me["name"], "provider": me["provider"],
                          "model": agent.resolve()[0] or "", "round": round_no,
                          "status": "pass" if passed else status, "detail": detail,
                          "parts": [p for p in agent.parts if p["type"] in ("text", "tool")],
                          "said": entry["seq"] if entry else None})
        if self._news:
            self._news.put("news")
        if passed:
            self.out({"type": "pass", "member": mid})
            return "pass"
        if status not in ("ok", "stopped"):
            self._failed(me, status, detail)
            return "error"
        if status == "stopped":
            return "stopped"
        return "said" if text else "pass"

    # ---------- watching ----------

    def _watch(self):
        done = False
        while not done and not self.stopping:
            items = [self._news.get()]
            while True:                  # whatever piled up while it was writing goes in one go
                try:
                    items.append(self._news.get_nowait())
                except queue.Empty:
                    break
            done = None in items
            asked = {i for x in items if isinstance(x, tuple) for i in x[1]}
            room = get(self.rid)
            for m in room["members"] if room else []:
                if m.get("watch") and not self.stopping:
                    self.watch_turn(m["id"], m["id"] in asked)

    def watch_turn(self, mid, answer=False, retried=False):
        room = get(self.rid)
        me = next((m for m in room["members"] if m["id"] == mid), None)
        if not me:
            return
        entries = read_activity(self.rid, me.get("watched", 0))
        if not entries and not answer:
            return
        last = entries[-1]["aseq"] if entries else me.get("watched", 0)
        if not retried:
            self.out({"type": "turn", "member": mid, "watch": not answer})   # asked, it answers like anyone
        said = []
        def on_text(t):
            said.append(t)
            self.out({"type": "text", "member": mid, "text": t})
        # it watches and doesn't touch; nothing it does may wait for an answer, or the room would wait with it
        agent = self._agent(me, "plan", watch_system_prompt(room, me), on_text, asks=False)
        status, detail = self._go(me, agent, watch_prompt(room, me, entries, answer))
        if status == "no_conversation" and not retried:
            set_member(self.rid, mid, session=None)
            return self.watch_turn(mid, answer, retried=True)
        text = "".join(said).strip()
        if status == "ok":
            set_member(self.rid, mid, watched=last)
        if status == "ok" and is_pass(text):
            self.out({"type": "pass", "member": mid, "quiet": True})
            return
        if text:
            entry = append(self.rid, mid, text, kind="msg" if answer else "minutes",
                           provider=me["provider"], model=agent.resolve()[0] or "")
            if not answer:
                add_minutes(self.rid, me["name"], text)
            self.out({"type": "said", "entry": entry})
        if status not in ("ok", "stopped"):
            self._failed(me, status, detail)
