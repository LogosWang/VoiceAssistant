"""Making room on the GPU for a local model.

macOS lets the GPU keep (wire) only about three quarters of memory. Ollama won't load a model that needs
more, even when the Mac has it to spare: "model requires 17.9 GiB but only 17.3 GiB are available".
The limit (sysctl iogpu.wired_limit_mb) is a ceiling, not a reservation: memory is only taken while a
model is loaded, and Ollama unloads it after five idle minutes. Raising it needs an administrator, so
macOS asks the user in its own dialog; it lasts until the Mac restarts, so that's at most once a boot."""
import json
import math
import re
import subprocess
import time

TOO_BIG = re.compile(r"requires ([\d.]+) GiB but only ([\d.]+) GiB are available(?: \(after ([\d.]+) MiB overhead\))?")
KEEP_FOR_SYSTEM_MB = 3072    # never hand the GPU so much that macOS itself is starved
MARGIN_MB = 1024             # for the context's working memory, which grows past what loading needs
ASK_SECONDS = 120


def _sysctl(name):
    r = subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True)
    return int(r.stdout.strip() or 0)


def preload(base_url, model):
    """Loads the model, as Claude Code would on its first request: None if it fits, else Ollama's words."""
    body = json.dumps({"model": model, "prompt": "", "keep_alive": "5m"})
    try:
        r = subprocess.run(["/usr/bin/curl", "-sS", "--max-time", "600", "-H", "content-type: application/json",
                            "--data-binary", "@-", base_url + "/api/generate"],
                           input=body, capture_output=True, text=True, timeout=620)
        err = json.loads(r.stdout or "{}").get("error")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None   # the turn itself will say what's wrong
    return err


def restart_ollama(base_url):
    """Ollama reads how much the GPU may hold once, when it starts. Only the Ollama app is restarted;
    a server someone started by hand is theirs to restart."""
    app = subprocess.run(["/usr/bin/pgrep", "-f", "Ollama.app/Contents/MacOS/Ollama"], capture_output=True, text=True).stdout.split()
    if not app:
        return False
    subprocess.run(["/bin/kill", "-TERM", *app])
    for _ in range(40):
        if subprocess.run(["/usr/bin/pgrep", "-f", "Ollama.app/Contents"], capture_output=True).returncode:
            break
        time.sleep(0.5)
    subprocess.run(["/usr/bin/open", "-g", "-a", "Ollama"])
    for _ in range(60):
        if subprocess.run(["/usr/bin/curl", "-s", "-m", "1", base_url + "/api/version"], capture_output=True).returncode == 0:
            return True
        time.sleep(0.5)
    return False


def make_room(base_url, model, log=print):
    """(ok, message). Loads the model; if the GPU limit is too low, asks to raise it and loads again."""
    err = preload(base_url, model)
    m = TOO_BIG.search(err or "")
    if not m:
        return True, ""
    need_mb = math.ceil(float(m.group(1)) * 1024 + float(m.group(3) or 512)) + MARGIN_MB
    total_mb = _sysctl("hw.memsize") // (1024 * 1024)
    ceiling = total_mb - KEEP_FOR_SYSTEM_MB
    if need_mb > ceiling:
        return False, (f"模型 {model} 需要大约 {need_mb / 1024:.1f} GB 显存，这台 Mac 共 {total_mb / 1024:.0f} GB 内存，"
                       f"给系统留够之后最多只能给 GPU {ceiling / 1024:.1f} GB，跑不了。请换一个小一点的模型。")
    current = _sysctl("iogpu.wired_limit_mb")
    if current >= need_mb:   # raised already, but Ollama started before that
        if restart_ollama(base_url) and not TOO_BIG.search(preload(base_url, model) or ""):
            return True, "已重启 Ollama，用上调高后的 GPU 内存上限"
    target = max(need_mb, current)
    prompt = (f"Carnot 要运行本地模型 {model}，它需要约 {need_mb / 1024:.1f} GB 显存，超过了 macOS 默认给 GPU 的上限。"
              f"将把上限调到 {target / 1024:.1f} GB。只在模型运行时占用内存，重启电脑后恢复默认。")
    script = (f'do shell script "/usr/sbin/sysctl iogpu.wired_limit_mb={int(target)}" '
              f'with administrator privileges with prompt {json.dumps(prompt, ensure_ascii=False)}')
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=ASK_SECONDS)
    except subprocess.TimeoutExpired:
        return False, f"运行 {model} 需要调高 GPU 内存上限，弹出的授权框 {ASK_SECONDS // 60} 分钟没有人确认。请在 Mac 上确认后再试。"
    if r.returncode != 0:
        return False, f"没有调高 GPU 内存上限（授权被取消），{model} 装不进显存。请换小一点的模型，或再试一次并在弹窗里确认。"
    log(f"[ollama] GPU wired limit raised to {int(target)} MB for {model}")
    if not restart_ollama(base_url):
        return False, "已调高 GPU 内存上限，但 Ollama 要重启才会用上。请退出并重新打开 Ollama 后再试。"
    err = preload(base_url, model)
    if TOO_BIG.search(err or ""):
        return False, f"调高上限后 {model} 还是装不下：{err}"
    return True, f"已把 GPU 内存上限调到 {target / 1024:.1f} GB（重启后恢复）"
