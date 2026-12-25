"""MCP server (stdio) with the tools for a project on a remote machine. Each call goes to the VS Code
extension that started the turn, over its socket; see remote.py and vscode/remote.js.
Arguments: the socket, then the project folder on the remote machine."""
import json
import socket
import sys

SOCK, ROOT = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
S, I, B = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}


def tool(name, desc, props, required=()):
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": list(required)}}


TOOLS = [
    tool("remote_run", "在远程主机上执行一条 shell 命令，在 VS Code 已经连好的远程终端里运行，用户看得到。"
         "等命令结束后返回输出和退出码。cwd 可选，默认是终端当前所在的文件夹（一开始是项目文件夹）。"
         "timeout 是秒数，默认 120，最多 1800；超时会按 Ctrl-C。不要跑需要交互或不会结束的命令。",
         {"command": S, "cwd": S, "timeout": I}, ["command"]),
    tool("remote_read", "读远程主机上的文本文件，每行带行号。offset 从第几行开始（从 1 算），limit 读多少行，默认 2000。",
         {"file_path": S, "offset": I, "limit": I}, ["file_path"]),
    tool("remote_list", "列出远程主机上一个文件夹里的东西，文件夹名后面带 /。", {"path": S}),
    tool("remote_edit", "改远程主机上的文件：把 old_string 换成 new_string。old_string 必须和原文一字不差（包括缩进），"
         "而且在文件里只出现一次，除非 replace_all 为 true。先用 remote_read 看原文。",
         {"file_path": S, "old_string": S, "new_string": S, "replace_all": B}, ["file_path", "old_string", "new_string"]),
    tool("remote_write", "在远程主机上新建文件或整个重写文件，缺的文件夹会自动建。改已有文件的一部分用 remote_edit。",
         {"file_path": S, "content": S}, ["file_path", "content"]),
]
OPS = {"remote_run": "run", "remote_read": "read", "remote_list": "list", "remote_edit": "edit", "remote_write": "write"}


# names the AI may reach for out of habit, as the extension knows them
ALIASES = {"file_path": "path", "filepath": "path", "file": "path", "dir": "path", "directory": "path",
           "old_string": "old_text", "old_str": "old_text", "new_string": "new_text", "new_str": "new_text", "cmd": "command"}


def call(name, args):
    if name not in OPS:
        return {"ok": False, "error": f"没有工具 {name}"}
    args = {ALIASES.get(k, k): v for k, v in args.items()}
    wait = min(max(int(args.get("timeout") or 120), 1), 1800) + 60 if name == "remote_run" else 120
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(wait)
    try:
        s.connect(SOCK)
    except OSError:
        return {"ok": False, "error": "连不上 VS Code 窗口：它可能关了或断开了远程连接。请用户在连着远程主机的 VS Code 窗口里重新发消息"}
    buf = b""
    try:
        with s:
            s.sendall(json.dumps({**args, "op": OPS[name], "root": ROOT}, ensure_ascii=False).encode() + b"\n")
            while not buf.endswith(b"\n"):
                chunk = s.recv(1 << 20)
                if not chunk:
                    break
                buf += chunk
    except OSError:
        return {"ok": False, "error": "VS Code 窗口没有及时回应"}
    try:
        return json.loads(buf)
    except ValueError:
        return {"ok": False, "error": "VS Code 窗口没有回应"}


def answer(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    msg.update({"error": error} if error else {"result": result})
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        rid, method = m.get("id"), m.get("method")
        if rid is None:
            continue
        if method == "initialize":
            answer(rid, {"protocolVersion": (m.get("params") or {}).get("protocolVersion", "2025-06-18"),
                         "capabilities": {"tools": {}}, "serverInfo": {"name": "carnot-remote", "version": "1"}})
        elif method == "tools/list":
            answer(rid, {"tools": TOOLS})
        elif method == "tools/call":
            p = m.get("params") or {}
            r = call(p.get("name"), p.get("arguments") or {})
            answer(rid, {"content": [{"type": "text", "text": r.get("text") or r.get("error") or ""}], "isError": not r.get("ok")})
        elif method == "ping":
            answer(rid, {})
        else:
            answer(rid, error={"code": -32601, "message": f"unknown method {method}"})


if __name__ == "__main__":
    main()
