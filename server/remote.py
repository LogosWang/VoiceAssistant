"""A project on another machine, open in a VS Code window connected over SSH (or WSL, a container…).

Carnot still runs on this Mac; the VS Code extension (vscode/remote.js) does the work over there through
the window's own connection: commands in a terminal VS Code opened on the remote machine, files through
its file system. remote_mcp.py hands the AI those tools. Everything about the connection comes in the
environment the extension sets for the turn; without it there's no remote project."""
import os
import sys

MCP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote_mcp.py")
SERVER = "carnot-remote"
READ_ONLY = ("remote_read", "remote_list")
EDITS = ("remote_write", "remote_edit")


def info():
    sock = os.environ.get("CARNOT_REMOTE_SOCK")
    if not sock:
        return None
    return {"sock": sock, "host": os.environ.get("CARNOT_REMOTE_HOST", ""), "kind": os.environ.get("CARNOT_REMOTE_KIND", "SSH"),
            "root": os.environ.get("CARNOT_REMOTE_ROOT", "")}


def server_spec(i=None):
    """Arguments, not environment: a CLI doesn't always pass its environment on to the servers it starts."""
    i = i or info()
    return {"command": sys.executable, "args": [MCP, i["sock"], i["root"]]}


def allowed(mode):
    """Reading never asks; editing doesn't where edits needn't be confirmed; commands are left to the mode."""
    names = list(READ_ONLY) + (list(EDITS) if mode in ("auto", "acceptEdits") else [])
    return [f"mcp__{SERVER}__{n}" for n in names]


def prompt(i=None):
    i = i or info()
    if not i:
        return ""
    return f"""# 项目在远程主机上
用户在 VS Code 里通过 {i['kind']} 连着远程主机 {i['host']}，这次的项目在那台机器的 {i['root']}。你自己，以及 Bash、Read、Edit、Write、Grep、Glob 这些内置工具，都运行在用户本地的 Mac 上，碰不到远程的文件。
- 项目里的文件和命令一律用 carnot-remote 工具：remote_run 在 VS Code 已经连好的远程终端里执行命令（用户能看到），remote_read、remote_list 读文件和文件夹，remote_edit 改文件，remote_write 新建或整个重写文件。相对路径从 {i['root']} 算起。
- 搜代码用 remote_run 跑 rg 或 grep -rn，找文件用 find 或 ls。
- 不要在本地 Bash 里 ssh 过去：VS Code 已经连好了，再 ssh 可能要密码或连不上。
- remote_run 会等命令跑完再返回，所以别跑要交互输入或不会自己结束的命令（vim、less、top、开发服务器、watch）。长时间运行的用 nohup … > 日志 2>&1 & 放到后台，再看日志。
- 本地工具只用在用户这台 Mac 上的东西，比如记忆文件夹。"""
