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
IDLE_CHOICES = (0, 5, 10, 20, 30, 60)    # minutes with no sign of life before a turn counts as stuck; 0 never
LIMIT_CHOICES = (0, 15, 30, 60, 120, 240)  # minutes one turn may take at most; 0 no limit
ASK_EVERY = 3                           # seconds between a watcher's looks for questions sent in meanwhile
GUARD_EVERY = 5                         # seconds between the watchdog's looks
WATCH_INPUT_CHARS = 6000                # what a watcher is shown of one tool call's input
WATCH_OUTPUT_CHARS = 4000               # and of its output; all of it is in activity.jsonl
ROLES_FILE = os.path.join(shared.HOME, "room_roles.json")
# Only the first list of templates; after that they're the user's to change or delete
PRESET_ROLES = [
    ("主持人", "主持讨论：理清议题，推动大家收敛，适时总结共识、分歧和下一步。"),
    ("架构师", "负责整体方案和架构取舍，关注可维护性、边界和长期代价。只为效率卡诺发布任务，设定执行计划，并提交给用户以供用户批准。"),
    ("实现者", "负责把方案落到代码，关注可行性、细节和工作量。"),
    ("审查者", "负责审查方案和代码，找出 bug、漏洞和遗漏的情况。"),
    ("挑刺者", "专门提反对意见，找方案里的假设和风险，逼大家把理由讲清楚。"),
    ("产品", "站在用户的角度，关注需求是否真实、体验是否顺畅、优先级是否合理。"),
    ("具有执行经验的原始执行者", "最初执行这个项目的原始执行 agent，对于执行该项目具有相当的经验，了解执行过程中的失败点和尝试过的解决方案以及成功的经验"),
    ("全知卡诺", "负责彻底，完全地阅读所有记录，代码，联网搜索各种相关信息，并基于信息在讨论中给出观点和建议"),
    ("原初卡诺", "最初执行这个项目的原始执行 agent，对于执行该项目具有相当的经验，了解执行过程中的失败点和尝试过的解决方案以及成功的经验"),
    ("洞察卡诺", "负责所有逻辑推导，进行形式逻辑的检查，挖掘未被语言显式提及但客观存在的物理边界，和未被直接说出的前提，并基于这些前提结合逻辑推理能力给出有效洞察"),
    ("记录官", "“我来到，我看见，我记录”忠实记录并存档每一个协作者的话语，代码和文件修改，终端命令，电脑操作等一系列动作，只记录，不评价，不做别的实行，只有在被问到或@到的时候才根据已记录的事实回答。"),
    ("效率卡诺", "只执行已经被批准执行的架构计划中自己的任务，未被批准的不执行，执行完了自己的一个任务就在那个任务上标记已执行，如果无任务可执行就说跳过以跳过发言。"),
    ("审判卡诺", "负责根据记录官的记录，审查方案和代码，找出 bug、漏洞和遗漏的情况。检查有无不当操作或错误观点，可以阅读记录官的公开记录，有不懂的问记录官。审判还需要检查不同成员是否忠实履职以及是否越界做了职责之外的事情。"),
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
           # a watcher's own alarms: what to look out for, and whether the discussion stops for it
           "triggers": "" if not m.get("watch") else str(m["triggers"] or "")[:1500] if "triggers" in m
                       else old.get("triggers", ""),
           "on_trigger": m["on_trigger"] if m.get("on_trigger") in ON_TRIGGER else old.get("on_trigger", "say"),
           "join": bool(m.get("join")),                 # speaks at the same time as the one before it
           # to the plan; a page from before plans sends none, and mustn't wipe it
           "duty": "" if m.get("watch") else (m["duty"] if m.get("duty") in DUTIES else "") if "duty" in m
                   else old.get("duty", guess_duty(m)),
           "watched": old.get("watched", 0),
           "session": old.get("session", m.get("session") if not old else None), "seen": old.get("seen", 0),
           "fork": old.get("fork", bool(m.get("fork")) if not old else False)}
    if out["provider"] != old.get("provider", pid) or out["model"] != old.get("model", out["model"]):
        out["session"], out["seen"], out["fork"], out["watched"] = None, 0, False, 0   # another AI: it starts from the record, not a session it can't open
    return out


def _clean_settings(s, old=None):
    s, old = s or {}, {"order": "turns", "rounds": 2, "idle": 10, "limit": 120, **(old or {})}
    order = s.get("order", old["order"])
    def pick(key, allowed=None, lo=1, hi=MAX_ROUNDS):
        try:
            v = int(s.get(key, old[key]))
        except (TypeError, ValueError):
            v = old[key]
        return (v if v in allowed else old[key]) if allowed else max(lo, min(hi, v))
    return {"order": order if order in ORDERS else "turns", "rounds": pick("rounds"),
            "idle": pick("idle", IDLE_CHOICES), "limit": pick("limit", LIMIT_CHOICES)}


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
    for m in room["members"]:
        if "duty" not in m:          # from before plans: going by the role
            m["duty"] = guess_duty(m)
    room["plan"] = plan(rid)
    return room


def _save(room):
    room = {k: v for k, v in room.items() if k not in ("minutes", "activity", "plan")}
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


# ---------- the plan ----------
# One plan at a time, written by the room's architect, public to all. It does nothing until the
# user approves it; then the executors carry it out and mark the steps they've done. All of them
# done, and it's done; the user may abandon it instead, approved or not.

PLAN_STATES = {"pending": "未批准", "approved": "已批准待执行", "done": "已执行", "abandoned": "废弃"}
DUTIES = ("", "plan", "exec")
ALERT_BLOCK = re.compile(r"<alert>(.*?)</alert>", re.S | re.I)
ON_TRIGGER = ("say", "pause")          # on an alarm: say so; or say so and stop before the next speaker
PLAN_BLOCK = re.compile(r"<plan>(.*?)</plan>", re.S | re.I)
DONE_TAG = re.compile(r"<done>(.*?)</done>", re.S | re.I)
PLAN_ITEM = re.compile(r"^(?:\*\*)?(?:(\d{1,3})\s*[.、:：)）]|第\s*(\d{1,3})\s*步\s*[.、:：]?)(?:\*\*)?\s*(\S.*)$")


CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)


def uncoded(text):
    """Tags quoted as code are talked about, not used."""
    return CODE.sub("", text or "")


def blocks(pattern, text):
    """What a tag encloses, whole, its code included; a tag that is itself quoted as code doesn't count."""
    text = text or ""
    quoted = [m.span() for m in CODE.finditer(text)]
    return [m.group(1) for m in pattern.finditer(text) if not any(a <= m.start() < b for a, b in quoted)]


def done_numbers(text):
    """<done>2</done>, <done>1, 3</done>, <done>4-6</done>: the step numbers, in order, once each."""
    out = []
    for tag in blocks(DONE_TAG, text):
        for a, b in re.findall(r"(\d{1,3})(?:\s*[-~～–]\s*(\d{1,3}))?", tag):
            lo, hi = int(a), int(b or a)
            out += range(lo, min(hi, lo + 100) + 1) if hi >= lo else [lo]
    return list(dict.fromkeys(out))


def plan_path(rid):
    return os.path.join(_dir(rid), "plan.json")


def plans(rid):
    """{"current": the plan, or None; "history": the ones it replaced}"""
    try:
        with open(plan_path(rid), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {"current": data.get("current"), "history": data.get("history") or []}
    except (OSError, ValueError):
        pass
    return {"current": None, "history": []}


def plan(rid):
    return plans(rid)["current"]


def guess_duty(m):
    if m.get("watch"):
        return ""
    if "架构" in (m.get("title") or ""):
        return "plan"
    if re.search(r"执行单元|(规划好|批准)\S{0,8}?计划", (m.get("title") or "") + (m.get("role") or "")):
        return "exec"
    return ""


def duty(m):
    """What a member is to the plan: "plan" writes it, "exec" carries it out, "" neither."""
    return m.get("duty") if m.get("duty") in DUTIES else ""


def parse_plan(body):
    """A title line, if any, then numbered steps; lines under a step belong to it."""
    title, items = "", []
    for line in body.strip().splitlines():
        hit = PLAN_ITEM.match(line)
        if hit:
            items.append({"n": len(items) + 1, "text": hit.group(3).strip(), "done": False, "by": None, "at": None})
        elif items:
            if line.strip():
                items[-1]["text"] += "\n" + line.rstrip()
        elif line.strip() and not title:
            title = re.sub(r"^\s*(#+\s*|标题\s*[:：]\s*)", "", line).strip()[:120]
    return title, items


def render_plan(p, short=False):
    if not p:
        return "（还没有执行计划）"
    done = sum(i["done"] for i in p["items"])
    head = (f"执行计划 v{p['version']}「{p['title'] or '未命名'}」 · 架构师 {p['author_name']} · "
            f"状态：{PLAN_STATES[p['status']]} · 已执行 {done}/{len(p['items'])}")
    lines = [head]
    for i in p["items"]:
        mark = "[x]" if i["done"] else "[ ]"
        by = f"（{i['by']} 标记已执行）" if i["done"] and i.get("by") else ""
        first, _, rest = i["text"].partition("\n")
        lines.append(f"{i['n']}. {mark} {first}{by}" + ("" if short or not rest else "\n" + rest))
    return "\n".join(lines)


def _write_plans(rid, data):
    _write_json(plan_path(rid), data)


def submit_plan(rid, mid, body):
    """The architect's plan, from its words. Returns (plan or None, what to tell the room)."""
    with _Locked(rid):
        room = get(rid)
        me = next((m for m in room["members"] if m["id"] == mid), None)
        if not me or duty(me) != "plan":
            return None, f"{me['name'] if me else mid} 不是架构师，它写的计划不算数。"
        title, items = parse_plan(body)
        if not items:
            return None, f"{me['name']} 提交的计划里没有编号的步骤（1. 2. 3. …），没有收下。"
        data = plans(rid)
        cur = data["current"]
        if cur and cur["status"] == "approved":
            return None, (f"{me['name']} 又提交了一份计划，没有收下：v{cur['version']} 已经批准，正在执行。"
                          "要换计划，先请用户把它废弃。")
        version = max([p["version"] for p in data["history"]] + [cur["version"] if cur else 0]) + 1
        if cur and cur["status"] == "pending":
            revised = cur["version"]       # not approved yet: the new one takes its place
            data["history"].append(dict(cur, status="abandoned", closed=time.time(), replaced_by=version))
        else:
            revised = None
            if cur:
                data["history"].append(cur)
        p = {"id": "p" + secrets.token_hex(3), "version": version, "title": title, "items": items[:60],
             "author": mid, "author_name": me["name"], "status": "pending", "t": time.time()}
        data["current"] = p
        _write_plans(rid, data)
    word = f"修订了执行计划（v{revised} → v{version}）" if revised else f"提交了执行计划 v{version}"
    append(rid, mid, render_plan(p), kind="plan", version=version, status="pending")
    record(rid, {"kind": "plan", "event": "submitted", "who": me["name"],
                 "text": f"{me['name']} {word}，等待用户批准", "plan": render_plan(p)})
    return p, f"{me['name']} {word}，等待用户批准。"


def mark_plan(rid, who, numbers, done=True, mid=None):
    """Steps marked done (or not) by an executor (mid) or the user. Returns (plan, what to tell)."""
    with _Locked(rid):
        room = get(rid)
        me = next((m for m in room["members"] if m["id"] == mid), None) if mid else None
        if mid and (not me or duty(me) != "exec"):
            return None, f"{who} 不是执行单元，它的标记不算数。"
        data = plans(rid)
        p = data["current"]
        if not p or p["status"] != "approved":
            state = PLAN_STATES[p["status"]] if p else "没有计划"
            return None, f"{who} 标记的步骤没有记上：现在{'的计划是' if p else ''}「{state}」，只有已批准的计划才能标记。"
        valid = {i["n"]: i for i in p["items"]}
        bad = [n for n in numbers if n not in valid]
        changed = []
        for n in numbers:
            i = valid.get(n)
            if i and i["done"] != done:
                i.update(done=done, by=who if done else None, at=time.time() if done else None)
                changed.append(n)
        finished = all(i["done"] for i in p["items"])
        if finished:
            p.update(status="done", closed=time.time())
        _write_plans(rid, data)
    msgs = []
    if changed:
        steps_ = "、".join(map(str, changed))
        msgs.append(f"{who} 把计划 v{p['version']} 的第 {steps_} 步标记为{'已执行' if done else '未执行'}"
                    f"（{sum(i['done'] for i in p['items'])}/{len(p['items'])}）。")
    if bad:
        msgs.append(f"计划里没有第 {'、'.join(map(str, bad))} 步，这几个标记没有记上。")
    if finished and changed:
        msgs.append(f"计划 v{p['version']} 全部执行完，状态变为「已执行」。")
    text = "".join(msgs)
    if text:
        append(rid, mid or "user", text, kind="note")
    if changed:
        record(rid, {"kind": "plan", "event": "done" if finished else "marked", "who": who, "text": text,
                     "plan": render_plan(p)})
    return p, text


def set_plan_status(rid, status, version=None):
    """The user's say: approve a pending plan, or abandon one that's pending or approved."""
    with _Locked(rid):
        data = plans(rid)
        p = data["current"]
        if not p or (version and p["version"] != version):
            raise ValueError("计划已经变了，刷新后再试")
        if status == "approved" and p["status"] != "pending":
            raise ValueError(f"只有未批准的计划能批准，这份是「{PLAN_STATES[p['status']]}」")
        if status == "abandoned" and p["status"] not in ("pending", "approved"):
            raise ValueError(f"这份计划已经是「{PLAN_STATES[p['status']]}」了")
        if status not in ("approved", "abandoned"):
            raise ValueError("不认识的计划状态")
        p["status"] = status
        p["approved" if status == "approved" else "closed"] = time.time()
        _write_plans(rid, data)
    done = sum(i["done"] for i in p["items"])
    text = (f"用户批准了执行计划 v{p['version']}，执行单元可以按计划开始执行。" if status == "approved" else
            f"用户废弃了执行计划 v{p['version']}（已执行 {done}/{len(p['items'])}，其余不再执行）。")
    append(rid, "user", text, kind="note")
    record(rid, {"kind": "plan", "event": status, "who": "用户", "text": text, "plan": render_plan(p)})
    return p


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
## 发言顺序
{order_line(room)}
标“∥”的几位在同一步里同时进行：同一步里互相看不到对方这一步的发言和操作，下一次发言时才看到。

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
        lines.append("8. 标着“旁听”的成员不参与轮流发言，只在旁边看着每个人说的话和做的每个操作，并写下记录。"
                     "它的记录会以“【名字 的记录】”出现在新消息里，你可以直接据此核对别人说的和做的是否一致。"
                     "对记录有不理解或需要细节的地方，在发言里写 @它的名字 提问，它会单独回答，你下次发言时能看到。"
                     "旁听成员发现用户要它盯住的情况时，会发一条“【名字 的警报】”；看到了先回应警报，尤其是 @ 到你的。")
    lines += plan_rules(room, me)
    return "\n".join(lines)


def plan_rules(room, me):
    planners = [m["name"] for m in room["members"] if duty(m) == "plan"]
    doers = [m["name"] for m in room["members"] if duty(m) == "exec"]
    if not planners and not doers:
        return []
    out = [f"""
## 执行计划
架构师：{'、'.join(planners) or '（没有）'}；执行单元：{'、'.join(doers) or '（没有）'}。
协作室里同一时间只有一份公开的执行计划，由架构师提交，所有人都能看到。计划的状态：
- 未批准：用户还没批准，谁都不能按它动手；架构师可以根据讨论提交新版替换它。
- 已批准待执行：用户批准了，执行单元按它执行，做完哪几步就标记哪几步。架构师不能再提交新计划。
- 已执行：所有步骤都标记了已执行。
- 废弃：用户决定不再执行（没做完的步骤就不做了）。之后架构师可以提交新计划。
只有用户能批准或废弃计划。每次轮到你时，新消息的最后会附上计划的最新状态。"""]
    d = duty(me)
    if d == "plan":
        out.append("""
## 你是架构师
1. 你只负责计划：你是只读的，可以读文件、查资料，但不要修改项目文件，不要运行会改动东西的命令，也不要调用 ExitPlanMode 之类的工具。
2. 提交计划的方法：在发言里写一个 <plan> … </plan> 块。块里第一行是标题，后面每一步一行，用 1. 2. 3. 编号；一步下面可以有不编号的补充说明行。每一步要具体到执行单元能直接照做、做完能核对的程度，写清楚谁做（如果要分工）、改哪里、怎么验证。
3. 一次发言只写一个 <plan> 块，块外可以简短说明思路；提到计划时不要再写出 <plan> 标签。计划未批准时，再写一个 <plan> 块就是提交新版，整份替换旧版；计划已批准时写的 <plan> 不会被收下。
4. 计划执行中发现需要调整，就说明原因，请用户废弃当前计划后再提交新的。""")
    elif d == "exec":
        out.append("""
## 你是执行单元
1. 只有在计划是「已批准待执行」时你才能动手，而且只做计划里的步骤；计划外的事不要做，觉得需要就提出来，由架构师修订、用户批准。
2. 没有已批准的计划时，你这一轮是只读的：不要修改任何文件，没有要说的就回复 [PASS]。
3. 做完并核对过某几步后，在发言里写 <done>2</done> 或 <done>2,3</done>（写步骤编号）把它们标记为已执行。只标记你自己这一轮确实做完、验证过的步骤；没做完的不要标。
   这个标签一写就生效：提到别人的标记、或者说“等第 2 步做完”这类话时，用文字写“第 2 步”，不要写出 <done> 标签。
4. 和其他执行单元同时进行时，按计划里的分工只做自己那部分，不要重复做别人的步骤。""")
    return out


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
2. 每段都标了起止时间；标着“与某某同时进行”的几段是并行发生的，时间上互相重叠，按各自的起止时间记，不要把它们写成先后关系，也不要把一个人的操作记到另一个人名下。按你的角色要求处理这些材料。角色没有别的要求时，就忠实记录：谁、什么时候、说了什么、做了什么、结果如何。不要编造材料里没有的内容，不要漏掉操作；材料里标明被截断的地方照实注明。
3. 你写的记录所有成员都能看到：它会出现在每个成员下次收到的新消息里，同时原样追加到记录文件 {minutes_path(room['id'])}。它不算发言，不占轮次。直接写记录本身，不要写“记录一条”之类的开场白。
4. 如果这批材料里没有任何需要记录的内容，只回复 [PASS] 这一个词。
5. 有人 @ 你提问时，你会单独收到问题，到时根据你看到的全部内容回答。记录的时候不用回答问题。
6. 执行计划的提交、批准、步骤标记和废弃也会作为单独一段出现在材料里，照实记下是谁、在什么时候、改成了什么状态。
7. 你是只读的，不要修改项目文件。需要核对时可以读取文件；所有操作的完整原始记录在 {activity_path(room['id'])}（每行一条 JSON，字段 aseq 是编号）。""")
    if (me.get("triggers") or "").strip():
        stop = "讨论会在下一位发言前暂停，等用户处理" if me.get("on_trigger") == "pause" else "讨论照常继续"
        lines.append(f"""
## 触发条件
用户要你在记录的同时盯住下面这些情况：
{me['triggers'].strip()}

处理每批材料时，先照常写记录；如果材料里出现了符合上面任一条件的情况，再在回复最后另写一个 <alert> … </alert> 块。块里写清楚：触发了哪一条条件；是谁、在什么时候、做了什么；依据是材料里的哪一段（引用原文或命令输出）；需要谁处理就写 @名字。
- 只在材料里有确凿依据时才写 <alert>，推测和“可能”不算；没有触发就不要写，也不要写“没有触发”。
- 一批材料里触发了几条，就在一个 <alert> 块里逐条写。
- <alert> 会作为一条醒目的警报公开发给所有成员和用户，{stop}。""")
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
    if e["kind"] == "alert":
        return f"## [{_when(e['t'])}] {e.get('name', '')} 发出警报\n{e['text']}"
    if e["kind"] == "plan":
        return f"## [{_when(e['t'])}] 执行计划变动（{e.get('who', '')}）\n{e['text']}\n计划现在是：\n{e['plan']}"
    if e["kind"] == "user":
        to = f" → 只发给 {'、'.join(names[i]['name'] for i in e['to'] if i in names)}" if e.get("to") else " → 全体"
        return f"## [{_when(e['t'])}] 用户{to}\n{e['text']}"
    m = names.get(e["member"]) or {"name": e.get("name", "?"), "provider": e.get("provider", ""), "model": e.get("model", "")}
    result = {"ok": "完成", "stopped": "被停止", "pass": "没有补充（PASS）",
              "cut": f"被中止：{e.get('detail', '')}"}.get(e.get("status"), f"出错：{e.get('detail', '')}")
    span = f"{_when(e['started'])}–{_when(e['t'])}" if e.get("started") else _when(e["t"])
    along = f"（与 {'、'.join(e['with'])} 同时进行）" if e.get("with") else ""
    out = [f"## [{span}] {label(dict(m, model=e.get('model') or m.get('model')))} 第 {e.get('round', 1)} 轮{along}，结果：{result}"]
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


def mentioned(room, text):
    """The watching members a message calls on, by name or by role name: @记录官 works too."""
    out = []
    for m in room["members"]:
        if m.get("watch") and any(re.search("@" + re.escape(n) + r"(?![A-Za-z0-9_])", text or "")
                                  for n in (m["name"], m.get("title")) if n):
            out.append(m["id"])
    return out


def answer_prompt(questions):
    asks = "\n\n".join(f"【{who}】\n{text}" for who, text in questions)
    return (f"# 有人 @ 了你\n\n{asks}\n\n---\n请根据你看到和记录下来的全部内容回答。"
            "你的回答会作为一条正常发言，所有成员和用户都能看到。只说事实，材料里没有的就说没有记录到。")


def watch_prompt(room, me, entries, answer):
    blocks = [_render_activity(room, e) for e in entries
              if not (e["kind"] == "alert" and e.get("member") == me["id"])]   # its own alarm isn't news to it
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
    if e.get("kind") == "minutes":
        return f"【{who} 的记录】\n{e['text']}"
    if e.get("kind") == "alert":
        return f"【{who} 的警报】\n{e['text']}"
    if e.get("kind") == "plan":
        return f"【{who} 提交的执行计划 v{e.get('version', '?')}，等待用户批准】\n{e['text']}"
    return f"【{who}{to}】\n{e['text']}"


def turn_prompt(room, me, round_no, rounds, partners=()):
    """What happened since this member last spoke, and that it's its turn."""
    entries = [e for e in read_log(room["id"], me.get("seen", 0) if me.get("session") else 0) if e["from"] != me["id"]]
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
    names = {m["id"]: m["name"] for m in room["members"]}
    together = ""
    if partners:
        who = "、".join(names.get(i, i) for i in partners)
        together = (f"\n这一步你和 {who} 同时进行，你们这一步互相看不到对方在说什么、做什么。"
                    "按分工只做你自己那部分；不要改别人负责的文件，必须动同一个文件时先说明，留给下一步协调。")
    now = plan_now(room, me)
    return f"{head}\n\n{body}{now}\n\n---\n现在轮到你（{me['name']}）发言，{where}。{together}没有新内容就只回复 [PASS]。"


def plan_now(room, me):
    if not any(duty(m) for m in room["members"]):
        return ""
    p = plan(room["id"])
    out = f"\n\n# 执行计划的最新状态\n{render_plan(p)}"
    d, state = duty(me), p and p["status"]
    if d == "exec":
        out += ("\n\n计划已批准：按计划执行，做完的步骤用 <done>编号</done> 标记。" if state == "approved" else
                "\n\n现在没有已批准的计划：你这一轮是只读的，不要动手。")
    elif d == "plan":
        out += {"approved": "\n\n计划已批准，正在执行：不能再提交新计划。",
                "pending": "\n\n计划等待用户批准；需要修改就写新的 <plan> 块替换它。"}.get(state, "\n\n现在可以提交新计划（写 <plan> 块）。")
    return out


def steps(room, only=None):
    """The order of speaking: a list of steps, each the member ids that speak at the same time.
    In turns, a member marked join goes with the step before it; all together is one step."""
    out = []
    for m in room["members"]:
        if m.get("watch"):
            continue
        if out and (m.get("join") or room["settings"]["order"] == "together"):
            out[-1].append(m["id"])
        else:
            out.append([m["id"]])
    if only is not None:
        out = [[i for i in step if i in only] for step in out]
    return [step for step in out if step]


def order_line(room):
    names = {m["id"]: m["name"] for m in room["members"]}
    return " → ".join(" ∥ ".join(names[i] for i in step) + ("（同时）" if len(step) > 1 else "") for step in steps(room))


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
        self.beat = {}           # member id -> when it last showed a sign of life
        self.waiting = {}        # member id -> questions of its that wait for the user
        self.cut = {}            # member id -> why its turn was ended for it
        self.paused = None       # (who, what) when a watcher's alarm stops the discussion

    def skip(self, mid):
        """Ends one member's turn; the discussion goes on without it."""
        agent = self.agents.get(mid)
        if agent:
            self.cut[mid] = "被你跳过了"
            agent.stop()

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
        last = read_activity(self.rid)
        self._asks_from = last[-1]["aseq"] if last else 0   # the user's questions from here on get answers
        if text.strip():
            self.out({"type": "said", "entry": say(self.rid, text.strip(), to)})
        if not ids:
            return "empty"
        speakers = [i for i in to] if to else [i for i in ids if i not in watchers]
        speakers = [i for i in speakers if i not in watchers]
        watching = None
        if watchers:
            self._news = queue.SimpleQueue()
            watching = threading.Thread(target=self._watch, daemon=True)
            watching.start()
            self._news.put("news")
        try:
            return self._rounds(room, speakers, 1 if to else room["settings"]["rounds"])
        finally:
            if watching:                      # they see the last turns too before it's over
                self._news.put(None)
                watching.join()

    def _rounds(self, room, speakers, rounds):
        order = steps(room, set(speakers))
        if not order:
            return "ok"
        for r in range(1, rounds + 1):
            self.out({"type": "round", "n": r, "of": rounds})
            said = []
            for step in order:
                if self.stopping or self.paused:
                    break
                if len(step) == 1:
                    said.append(self.turn(step[0], r, rounds))
                    continue
                results = {}
                threads = [threading.Thread(target=lambda i=i: results.__setitem__(
                    i, self.turn(i, r, rounds, partners=[j for j in step if j != i])), daemon=True) for i in step]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                said += [results.get(i) for i in step]
            if self.stopping:
                return "stopped"
            if self.paused:
                return "paused"
            if "said" not in said:      # nobody added anything, or nobody could
                break
        return "ok"

    def _agent(self, me, permission, system, on_text, asks=True):
        import agent_core          # here, so the rest of this module needs no CLI
        mid = me["id"]
        def alive():
            self.beat[mid] = time.time()
        def text(t):
            alive()
            on_text(t)
        def step(s):
            alive()
            self.out({"type": "step", "member": mid, **s})
        def question(q):      # the user may take their time: that isn't being stuck
            self.waiting[mid] = self.waiting.get(mid, 0) + 1
            try:
                return self.ask(mid, q)
            finally:
                self.waiting[mid] -= 1
                alive()
        return agent_core.Agent(
            me["provider"], self.cwd, permission, system=system, session=me.get("session"),
            add_dirs=[_dir(self.rid)], model=me.get("model") or None, effort=me.get("effort") or None,
            on_text=text, on_step=step,
            on_permission=question if self.ask and asks else None,
            on_session=lambda s: set_member(self.rid, mid, session=s, fork=False), fork=bool(me.get("fork")),
            on_log=lambda m: self.log(f"[room {me['name']}] {m}"), may_schedule=False)

    def _go(self, me, agent, prompt):
        """Runs one turn with a watchdog: no sign of life for settings.idle minutes, or more than
        settings.limit minutes in all, and the turn is ended for it. Returns ("cut", why) then."""
        mid = me["id"]
        settings = _clean_settings((get(self.rid) or {}).get("settings"))
        idle, limit = settings["idle"] * 60, settings["limit"] * 60
        local = providers.PROVIDERS[me["provider"]].get("local")
        self.agents[mid] = agent
        self.cut.pop(mid, None)
        over = threading.Event()
        def guard():
            start = self.beat[mid] = time.time()
            while not over.wait(GUARD_EVERY):
                now = time.time()
                if self.waiting.get(mid):
                    self.beat[mid] = now
                    continue
                if idle and now - self.beat[mid] > idle:
                    self.cut[mid] = f"{settings['idle']} 分钟没有任何输出或操作，判定为卡住了"
                elif limit and now - start > limit:
                    self.cut[mid] = f"这一轮超过了 {settings['limit']} 分钟的上限"
                else:
                    continue
                self.log(f"[room {me['name']}] cut: {self.cut[mid]}")
                agent.stop()
                return
        try:
            if local:
                self._local.acquire()
            if self.stopping:
                return "stopped", ""
            threading.Thread(target=guard, daemon=True).start()
            status, detail = agent.run(prompt)
        finally:
            over.set()
            if local:
                self._local.release()
            self.agents.pop(mid, None)
        if self.cut.get(mid) and not self.stopping:
            return "cut", self.cut[mid]
        return status, detail

    def _failed(self, me, status, detail):
        why = {"auth": "登录或 key 有问题", "missing": f"没有安装 {detail}"}.get(status, detail)
        self.out({"type": "member_error", "member": me["id"], "status": status, "detail": why})
        if status == "cut":
            append(self.rid, me["id"], f"{me['name']} 这一轮被中止：{why}。它已做的操作照常保留，讨论继续。", kind="note")
        else:
            append(self.rid, me["id"], f"{me['name']} 这次没能发言：{why}", kind="note")

    def turn(self, mid, round_no, rounds, retried=False, partners=()):
        import agent_core
        room = get(self.rid)
        me = next((m for m in room["members"] if m["id"] == mid), None)
        if not me or self.stopping:
            return "gone"
        if not retried:
            self.out({"type": "turn", "member": mid, "round": round_no, "with": list(partners)})
        seen = _last_seq(self.rid)
        started = time.time()
        said = []
        def on_text(t):
            said.append(t)
            self.out({"type": "text", "member": mid, "text": t})
        # the architect only plans; an executor only acts on a plan the user approved
        p = plan(self.rid)
        hands_off = duty(me) == "plan" or (duty(me) == "exec" and not (p and p["status"] == "approved"))
        agent = self._agent(me, "plan" if hands_off else self.permission, system_prompt(room, me), on_text,
                            asks=not hands_off)
        status, detail = self._go(me, agent, turn_prompt(room, me, round_no, rounds, partners))
        if status == "no_conversation" and not retried:   # the CLI lost the session: start over from the record
            set_member(self.rid, mid, session=None, seen=0)
            return self.turn(mid, round_no, rounds, retried=True, partners=partners)
        text = "".join(said).strip()
        passed = status == "ok" and is_pass(text)
        if status == "ok":
            set_member(self.rid, mid, seen=seen)
        entry = None
        found = blocks(PLAN_BLOCK, text) if text and not passed else []
        marks = done_numbers(text) if text and not passed else []
        if text and not passed:
            tools = [{"name": x["name"], "brief": agent_core.brief(x.get("input"))[:80], "error": x.get("error", False)}
                     for x in agent.parts if x["type"] == "tool"][:40]
            shown = PLAN_BLOCK.sub("（这里提交了执行计划，见计划卡片和上方计划栏）", text) if found and duty(me) == "plan" else text
            entry = append(self.rid, mid, shown, tools=tools, provider=me["provider"], model=agent.resolve()[0] or "")
            self.out({"type": "said", "entry": entry})
        record(self.rid, {"kind": "turn", "member": mid, "name": me["name"], "provider": me["provider"],
                          "model": agent.resolve()[0] or "", "round": round_no, "started": started,
                          "with": [n["name"] for n in room["members"] if n["id"] in partners],
                          "status": "pass" if passed else status, "detail": detail,
                          "parts": [p for p in agent.parts if p["type"] in ("text", "tool")],
                          "said": entry["seq"] if entry else None})
        if status in ("ok", "cut") and (found or marks):   # after its turn, so the record keeps the order
            self.plan_from(me, found, marks)
        if self._news:
            called = mentioned(room, text) if entry else []
            self._news.put(("asked", [(i, me["name"], text) for i in called]) if called else "news")
        if passed:
            self.out({"type": "pass", "member": mid})
            return "pass"
        if status not in ("ok", "stopped"):
            self._failed(me, status, detail)
            return "error"
        if status == "stopped":
            return "stopped"
        return "said" if text else "pass"

    def plan_from(self, me, blocks, marks):
        """What a turn's words did to the plan: a <plan> block submits, <done> marks steps."""
        before = len(read_log(self.rid))
        if blocks:
            if len(blocks) > 1 and duty(me) == "plan":
                append(self.rid, me["id"], f"{me['name']} 一次写了 {len(blocks)} 个 <plan> 块，只收下最后一个。", kind="note")
            p, msg = submit_plan(self.rid, me["id"], blocks[-1])
            if not p:
                append(self.rid, me["id"], msg, kind="note")
        if marks:
            p, msg = mark_plan(self.rid, me["name"], marks, mid=me["id"])
            if not p and msg:
                append(self.rid, me["id"], msg, kind="note")
        for e in read_log(self.rid)[before:]:   # what this did, not what others said meanwhile
            if e["from"] == me["id"] and e.get("kind") in ("note", "plan"):
                self.out({"type": "said", "entry": e})
        self.out({"type": "plan", "plan": plan(self.rid)})

    # ---------- watching ----------

    def user_asks(self, room):
        """What the user put to the watchers since last looked: the message that began this, and any
        sent while it runs, from the page's other process too. [(watcher id, (who, text))]"""
        out = []
        watchers = [m["id"] for m in room["members"] if m.get("watch")]
        for e in read_activity(self.rid, self._asks_from):
            self._asks_from = e["aseq"]
            if e["kind"] == "user":
                for wid in dict.fromkeys([i for i in e.get("to") or [] if i in watchers] + mentioned(room, e["text"])):
                    out.append((wid, ("用户", e["text"])))
        return out

    def _watch(self):
        done = False
        while not done and not self.stopping:
            try:                          # a look every few seconds: a question may come in from outside
                items = [self._news.get(timeout=ASK_EVERY)]
            except queue.Empty:
                items = []
            while True:                  # whatever piled up while it was writing goes in one go
                try:
                    items.append(self._news.get_nowait())
                except queue.Empty:
                    break
            done = None in items
            room = get(self.rid)
            asked = {}
            for x in items:
                if isinstance(x, tuple):
                    for wid, who, text in x[1]:
                        asked.setdefault(wid, []).append((who, text))
            for wid, q in self.user_asks(room) if room else []:
                asked.setdefault(wid, []).append(q)
            if not items and not asked:
                continue
            for m in room["members"] if room else []:
                if m.get("watch") and not self.stopping:
                    if m["id"] in asked:        # whoever asked is waiting: the answer first, with the news in it
                        self.watch_turn(m["id"], asked[m["id"]])
                    if not self.stopping:       # then the record, which nobody waits for
                        self.watch_turn(m["id"])

    def alarm(self, me, text, model):
        pause = me.get("on_trigger") == "pause"
        entry = append(self.rid, me["id"], text, kind="alert", pause=pause, provider=me["provider"], model=model)
        add_minutes(self.rid, me["name"], "⚠️ 警报\n\n" + text)
        record(self.rid, {"kind": "alert", "member": me["id"], "name": me["name"], "text": text, "said": entry["seq"]})
        self.out({"type": "said", "entry": entry})
        if pause and not self.paused and not self.stopping:
            self.paused = (me["name"], text)
            note = append(self.rid, me["id"], f"{me['name']} 发出警报，讨论在下一位发言前暂停。处理好后发一条消息即可继续。", kind="note")
            self.out({"type": "said", "entry": note})
            self.out({"type": "paused", "member": me["id"]})

    def watch_turn(self, mid, answer=None, retried=False):
        """answer: the questions put to it, [(who, text)]; none, and it writes the record."""
        room = get(self.rid)
        me = next((m for m in room["members"] if m["id"] == mid), None)
        if not me:
            return
        entries = read_activity(self.rid, me.get("watched", 0))
        last = entries[-1]["aseq"] if entries else me.get("watched", 0)
        if not answer and not [e for e in entries if not (e["kind"] == "alert" and e.get("member") == mid)]:
            if entries:
                set_member(self.rid, mid, watched=last)     # only its own alarm: nothing to look at
            return
        if not retried:
            self.out({"type": "turn", "member": mid, "watch": not answer})   # asked, it answers like anyone
        said = []
        def on_text(t):
            said.append(t)
            self.out({"type": "text", "member": mid, "text": t})
        # it watches and doesn't touch; nothing it does may wait for an answer, or the room would wait with it
        agent = self._agent(me, "plan", watch_system_prompt(room, me), on_text, asks=False)
        if not answer:
            prompt = watch_prompt(room, me, entries, False)
        else:   # what it hasn't seen yet comes with the question, so the answer is up to date in one go
            news = entries if me.get("session") else read_activity(self.rid)
            news = [e for e in news if not (e["kind"] == "alert" and e.get("member") == mid)]
            prompt = ((watch_prompt(room, me, news, False).rsplit("\n---\n", 1)[0] + "\n\n" if news else "")
                      + answer_prompt(answer) + "\n（上面的新动态稍后你还会单独收到一次用来写记录，这次只回答问题。）")
        status, detail = self._go(me, agent, prompt)
        if status == "no_conversation" and not retried:
            set_member(self.rid, mid, session=None)
            return self.watch_turn(mid, answer, retried=True)
        text = "".join(said).strip()
        if status == "ok" and not answer:
            set_member(self.rid, mid, watched=last)
        if status == "ok" and is_pass(text):
            self.out({"type": "pass", "member": mid, "quiet": True})
            return
        alarms = [] if answer else [a.strip() for a in blocks(ALERT_BLOCK, text) if a.strip()]
        if alarms:     # the record keeps only the record; the alarm goes out on its own
            text = ALERT_BLOCK.sub("", text).strip()
        if text and not (alarms and is_pass(text)):
            entry = append(self.rid, mid, text, kind="msg" if answer else "minutes",
                           provider=me["provider"], model=agent.resolve()[0] or "")
            if not answer:
                add_minutes(self.rid, me["name"], text)
            self.out({"type": "said", "entry": entry})
        if alarms and (me.get("triggers") or "").strip():
            self.alarm(me, "\n\n".join(alarms), agent.resolve()[0] or "")
        if status not in ("ok", "stopped"):
            self._failed(me, status, detail)
