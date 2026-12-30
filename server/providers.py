"""The AI services Carnot can work through, and how each one signs in.

Claude, ChatGPT and Gemini run through their own official CLI, signed in with a subscription or an
API key. ZCode (GLM Coding Plan), DeepSeek and Doubao (Ark Coding Plan) take an API key and run
through Claude Code against their Anthropic-compatible endpoints, so tools keep working.
Local models run in Ollama on this Mac, also through Claude Code, against Ollama's Anthropic-compatible
endpoint; they need no key. Keys live in the macOS keychain, never in a file, and reach the CLI only through its environment.
"""
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CURRENT_FILE = os.path.join(HERE, ".provider")
PERMISSION_FILE = os.path.join(HERE, ".permission")
# What the AI may do unasked, in Claude Code's words. Nobody can answer a prompt from here, so a
# mode that would ask ("manual") is left out: it would only fail.
PERMISSIONS = ("plan", "acceptEdits", "auto", "bypassPermissions")
DEFAULT_PERMISSION = "auto"
KEYCHAIN = "carnot-voice"
PATH_CACHE_SECONDS = 86400
MIRROR_FILE = os.path.join(HERE, "mirror.json")   # only the China edition has it
CLAUDE_CODE = "@anthropic-ai/claude-code"
AGY_PACKAGE = "antigravity-cli"       # not on npm: Google's own installer, see cli_install.py
AGY_INSTALLER = "https://antigravity.google/cli/install.sh"

PROVIDERS = {
    "claude": {"name": "Claude", "engine": "claude", "cli": "claude", "login": True, "package": CLAUDE_CODE, "key_env": "ANTHROPIC_API_KEY",
               "key_url": "https://console.anthropic.com/settings/keys"},
    "chatgpt": {"name": "ChatGPT", "engine": "codex", "cli": "codex", "login": True, "package": "@openai/codex",
                "key_env": "CODEX_API_KEY", "key_url": "https://platform.openai.com/api-keys"},
    # Google stopped serving personal accounts in Gemini CLI (2026-06-18); Antigravity CLI took its place
    "gemini": {"name": "Gemini", "engine": "antigravity", "cli": "agy", "login": True, "package": AGY_PACKAGE,
               "key_env": "GEMINI_API_KEY", "key_url": "https://aistudio.google.com/apikey"},
    "zcode": {"name": "ZCode", "engine": "claude", "cli": "claude", "login": False, "package": CLAUDE_CODE, "key_env": "ANTHROPIC_AUTH_TOKEN",
              "endpoints": [("https://api.z.ai/api/anthropic", "海外 Z.ai"), ("https://open.bigmodel.cn/api/anthropic", "国内智谱")],
              "model": "glm-5.3", "newest": r"glm-(\d+(?:\.\d+)*)",
              "key_url": "https://z.ai/manage-apikey/apikey-list", "key_url_china": "https://open.bigmodel.cn/usercenter/proj-mgmt/apikeys"},
    "deepseek": {"name": "DeepSeek", "engine": "claude", "cli": "claude", "login": False, "package": CLAUDE_CODE, "key_env": "ANTHROPIC_AUTH_TOKEN",
                 "base_url": "https://api.deepseek.com/anthropic", "model": "deepseek-v4-pro", "newest": r"deepseek-v(\d+(?:\.\d+)*)-pro",
                 "key_url": "https://platform.deepseek.com/api_keys"},
    "doubao": {"name": "豆包", "engine": "claude", "cli": "claude", "login": False, "package": CLAUDE_CODE, "key_env": "ANTHROPIC_AUTH_TOKEN",
               "base_url": "https://ark.cn-beijing.volces.com/api/coding", "model": "ark-code-latest",
               "key_url": "https://console.volcengine.com/ark"},
    "ollama": {"name": "本地 Ollama", "engine": "claude", "cli": "claude", "login": False, "package": CLAUDE_CODE, "key_env": "ANTHROPIC_AUTH_TOKEN",
               "base_url": "http://127.0.0.1:11434", "model": "", "local": True,
               "key_url": "https://ollama.com/search?c=tools"},
}
# Claude Code under 64k tokens of context loses its own instructions; see ollama_setup.py
LOCAL_MIN_CONTEXT = 65536


def local_models(pid="ollama"):
    """The models Ollama has, or None if it isn't running."""
    try:
        r = subprocess.run(["/usr/bin/curl", "-sS", "--max-time", "3", PROVIDERS[pid]["base_url"] + "/api/tags"],
                           capture_output=True, text=True, timeout=6)
        return [m["name"] for m in json.loads(r.stdout).get("models", [])] if r.returncode == 0 else None
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def vendor_request(url, key, data=None):
    """(status, body), 0 if it can't be reached. curl because the key goes in over stdin, out of any
    process list, and it trusts what the system trusts."""
    config = f'header = "x-api-key: {key}"\nheader = "Authorization: Bearer {key}"\n'
    cmd = ["/usr/bin/curl", "-sS", "--max-time", "12", "-K", "-", "-w", "\n%{http_code}", "-H", "anthropic-version: 2023-06-01"]
    if data is not None:
        cmd += ["-H", "content-type: application/json", "--data-binary", json.dumps(data)]
    try:
        r = subprocess.run(cmd + [url], input=config, capture_output=True, text=True, timeout=20)
        body, _, code = r.stdout.rpartition("\n")
        return int(code or 0), body
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0, ""


def _endpoints(pid):
    """Mainland networks and accounts first in the China edition."""
    found = PROVIDERS[pid].get("endpoints") or []
    return list(reversed(found)) if os.path.exists(MIRROR_FILE) else list(found)


def base_url(pid):
    p = PROVIDERS[pid]
    if not p.get("endpoints"):
        return p.get("base_url")
    urls = [u for u, _ in _endpoints(pid)]
    with contextlib.suppress(OSError, ValueError, AttributeError):
        with open(ENDPOINTS_FILE, encoding="utf-8") as f:
            saved = json.load(f).get(pid)
        if saved in urls:
            return saved
    return urls[0]


def detect_endpoint(pid):
    """A key belongs to one of a service's platforms, or to both: the first that takes it is kept."""
    key, reachable = get_key(pid), None
    for url, _ in _endpoints(pid):
        code, _ = vendor_request(url + "/v1/messages", key, {"model": PROVIDERS[pid]["model"], "max_tokens": 1,
                                                              "messages": [{"role": "user", "content": "hi"}]})
        if code == 200:
            reachable = url
            break
        if code and code not in (401, 403) and not reachable:   # the key is fine, the plan or model isn't
            reachable = url
    if reachable:
        os.makedirs(CARNOT_HOME, exist_ok=True)
        saved = {}
        with contextlib.suppress(OSError, ValueError):
            with open(ENDPOINTS_FILE, encoding="utf-8") as f:
                saved = json.load(f)
        saved[pid] = reachable
        with open(ENDPOINTS_FILE, "w", encoding="utf-8") as f:
            json.dump(saved, f)
    return reachable


def endpoint_label(pid):
    return dict(PROVIDERS[pid].get("endpoints") or []).get(base_url(pid), "")


def _shell_path(fresh):
    """What an interactive shell says, remembered for a day: asking costs most of a second, every turn."""
    cache = os.path.join(CARNOT_HOME, "shell_path")
    if not fresh:
        with contextlib.suppress(OSError):
            if time.time() - os.path.getmtime(cache) < PATH_CACHE_SECONDS:
                with open(cache, encoding="utf-8") as f:
                    return f.read().strip().split(":")
    try:
        r = subprocess.run(["/bin/zsh", "-ilc", 'print -r -- "__PATH__$PATH"'], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    m = re.search(r"__PATH__(.*)", r.stdout)
    if not m:
        return []
    with contextlib.suppress(OSError):
        with open(cache, "w", encoding="utf-8") as f:
            f.write(m.group(1))
    return m.group(1).split(":")


def fix_path(fresh=False):
    """An app started from Finder or at login has a bare PATH, and a login shell doesn't help when
    the user's PATH is set in ~/.zshrc. Ask an interactive shell, then add the usual places."""
    found = _shell_path(fresh)
    home = os.path.expanduser("~")
    usual = ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", f"{home}/.local/bin", f"{home}/bin",
             f"{home}/.npm-global/bin"]
    merged = found + os.environ.get("PATH", "").split(":") + usual
    os.environ["PATH"] = ":".join(dict.fromkeys(p for p in merged if p))


def current():
    try:
        pid = open(CURRENT_FILE).read().strip()
    except OSError:
        return "claude"
    return pid if pid in PROVIDERS else "claude"


def set_current(pid):
    with open(CURRENT_FILE, "w") as f:
        f.write(pid)


def normalize_permission(mode):
    return mode if mode in PERMISSIONS else DEFAULT_PERMISSION


def current_permission(default=DEFAULT_PERMISSION):
    """The choice made in the app, else the config file's."""
    try:
        return normalize_permission(open(PERMISSION_FILE).read().strip())
    except OSError:
        return normalize_permission(default)


def set_permission(mode):
    with open(PERMISSION_FILE, "w") as f:
        f.write(normalize_permission(mode))


def get_key(pid):
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN, "-a", pid, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def set_key(pid, key):
    """Goes in over stdin, so the key never shows up in a process list."""
    key = key.strip()
    if not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", key):  # printable, no quote or backslash
        raise ValueError("bad key")
    cmd = f'add-generic-password -U -s {KEYCHAIN} -a {pid} -w "{key}"\n'
    subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True, check=True)


def del_key(pid):
    subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN, "-a", pid], capture_output=True)


def env(pid, model=None):
    """What the CLI's environment needs for this provider; None values must be removed."""
    p = PROVIDERS[pid]
    out = {}
    if p["engine"] == "claude":  # a key left in the shell must not send this to the wrong service
        out = {"ANTHROPIC_API_KEY": None, "ANTHROPIC_AUTH_TOKEN": None, "ANTHROPIC_BASE_URL": None}
    key = "ollama" if p.get("local") else get_key(pid)   # Ollama takes any token
    if p.get("local"):
        # Claude Code asks for its own small and large models by name for some work; here they're all the one picked
        import model_choice
        model = model or model_choice.resolve(pid)[0]
        if model:
            out.update(ANTHROPIC_DEFAULT_HAIKU_MODEL=model, ANTHROPIC_DEFAULT_SONNET_MODEL=model,
                       ANTHROPIC_DEFAULT_OPUS_MODEL=model, CLAUDE_CODE_SUBAGENT_MODEL=model)
    if key:
        out[p["key_env"]] = key
        if pid == "chatgpt":
            out["OPENAI_API_KEY"] = key
    if p.get("base_url") or p.get("endpoints"):
        out["ANTHROPIC_BASE_URL"] = base_url(pid)
        out["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return out


CARNOT_HOME = os.path.expanduser(os.environ.get("CARNOT_HOME", "~/.carnot"))
ENDPOINTS_FILE = os.path.join(CARNOT_HOME, "endpoints.json")
GEMINI_CREDS = os.path.expanduser("~/.gemini/oauth_creds.json")
GEMINI_REFUSED = os.path.join(CARNOT_HOME, "gemini_refused")


def gemini_key_home():
    """Gemini CLI obeys the sign-in saved in ~/.gemini over any key, so a key runs from its own home."""
    home = os.path.join(CARNOT_HOME, "gemini")
    os.makedirs(os.path.join(home, ".gemini"), exist_ok=True)
    with open(os.path.join(home, ".gemini", "settings.json"), "w") as f:
        json.dump({"security": {"auth": {"selectedType": "gemini-api-key"}}}, f)
    skills = os.path.join(home, ".agents")
    if not os.path.lexists(skills) and os.path.isdir(os.path.expanduser("~/.agents")):
        os.symlink(os.path.expanduser("~/.agents"), skills)
    return home


def gemini_refused():
    """Google turned this sign-in away: the browser login succeeds, the CLI then can't use it."""
    with contextlib.suppress(OSError):
        with open(GEMINI_REFUSED, "w") as f:
            f.write(str(os.path.getmtime(GEMINI_CREDS)))


def _gemini_signed_in():
    if not os.path.exists(GEMINI_CREDS):
        return False
    with contextlib.suppress(OSError):
        with open(GEMINI_REFUSED) as f:
            return f.read() != str(os.path.getmtime(GEMINI_CREDS))  # a new sign-in gets a new try
    return True


def apply_env(pid, model=None):
    e = dict(os.environ)
    for k, v in env(pid, model).items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    return e


def login_command(pid):
    """Argv of a command that opens the browser login and waits, or None if there isn't one."""
    return {"claude": ["claude", "auth", "login"], "chatgpt": ["codex", "login"]}.get(pid)


def open_terminal(command):
    """For a CLI whose sign-in only works in its own interactive screen (Antigravity, for Gemini)."""
    if command == "agy":
        forget_agy_sign_in()       # look again once they're back
    fd, path = tempfile.mkstemp(suffix=".command", prefix="carnot-")
    with os.fdopen(fd, "w") as f:
        f.write(f"#!/bin/zsh -l\n{command}\n")
    os.chmod(path, 0o700)
    subprocess.run(["open", path])


def logged_in(pid):
    if pid == "claude" and shutil.which("claude"):
        r = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True)
        try:
            return bool(json.loads(r.stdout).get("loggedIn"))
        except ValueError:
            return False
    if pid == "chatgpt" and shutil.which("codex"):
        return subprocess.run(["codex", "login", "status"], capture_output=True).returncode == 0
    if pid == "gemini" and shutil.which("agy"):
        return agy_signed_in()
    return False


AGY_SIGNED_IN = os.path.join(CARNOT_HOME, "agy_signed_in")
AGY_CHECK_SECONDS = 600


def agy_signed_in(fresh=False):
    """agy keeps its sign-in to itself; listing the models works only when signed in. That takes
    a few seconds, so the answer is kept a while; signing in or out clears it."""
    if not fresh:
        with contextlib.suppress(OSError, ValueError):
            if time.time() - os.path.getmtime(AGY_SIGNED_IN) < AGY_CHECK_SECONDS:
                return open(AGY_SIGNED_IN).read().strip() == "yes"
    try:
        r = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        yes = r.returncode == 0 and "sign in" not in (r.stdout + r.stderr).lower()
    except (OSError, subprocess.TimeoutExpired):
        return False
    with contextlib.suppress(OSError):
        with open(AGY_SIGNED_IN, "w") as f:
            f.write("yes" if yes else "no")
    return yes


def forget_agy_sign_in():
    with contextlib.suppress(OSError):
        os.remove(AGY_SIGNED_IN)


def sign_out(pid):
    if pid == "claude":
        subprocess.run(["claude", "auth", "logout"], capture_output=True)
    elif pid == "chatgpt":
        subprocess.run(["codex", "logout"], capture_output=True)
    elif pid == "gemini":
        if shutil.which("agy"):
            subprocess.run(["agy", "logout"], capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        forget_agy_sign_in()


def statuses():
    items = []
    for pid, p in PROVIDERS.items():
        installed = bool(shutil.which(p["cli"]))
        local = None
        if p.get("local"):
            found = local_models(pid)
            local = {"running": found is not None, "models": len(found or [])}
        has_key = bool(get_key(pid)) if not local else False
        signed_in = installed and p["login"] and logged_in(pid)
        items.append({"id": pid, "name": p["name"], "installed": installed, "login": p["login"], "local": local,
                      "signed_in": signed_in, "has_key": has_key,
                      "ready": installed and (has_key or signed_in or bool(local and local["models"])),
                      "key_url": (os.path.exists(MIRROR_FILE) and p.get("key_url_china")) or p["key_url"],
                      "endpoint": endpoint_label(pid), "package": p.get("package", ""),
                      "needs": "Claude Code" if p["cli"] == "claude" else p["cli"].capitalize()})
    return {"current": current(), "items": items}
