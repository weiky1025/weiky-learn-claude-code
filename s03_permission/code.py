"""
s03_permission.py —— 权限系统（Permission）

在工具执行之前，插入三道闸门：

    闸门 1：硬拒绝名单（rm -rf /、sudo、…）
    闸门 2：规则匹配（要往工作区外写？要跑破坏性命令？）
    闸门 3：用户审批（暂停，等你确认）

    +----------+      +-------+      +--------------+      +---------------+
    |   用户    | ---> |  LLM  | ---> |  权限管线     | --->|  工具分发      |
    |  提示词   |      |       |      | 1. 拒绝名单   |     |  执行          |
    +----------+      +---+---+      | 2. 规则       |      +-------+-------+
                          ^          | 3. 审批       |              |
                          |          +------+-------+              |
                          |                 | 拒绝                  |
                          |                 v                      v
                          |          +-------------------------------+
                          +----------+ tool_result：被拒 或 输出      |
                                     +-------------------------------+

往 agent 循环里只加了一行：

    if not check_permission(block):
        continue

建立在 s02（多工具）之上。用法：

    python s03_permission/code.py
    依赖：pip install anthropic python-dotenv + .env 里的 ANTHROPIC_API_KEY
"""

import os
import re
import subprocess
from pathlib import Path

# 注：readline 让命令行输入支持退格、方向键（交互体验，与 Agent 逻辑无关，可略读）。
try:
    import readline
    readline.parse_and_bind('set bind-tty-special-chars off')
    readline.parse_and_bind('set input-meta on')
    readline.parse_and_bind('set output-meta on')
    readline.parse_and_bind('set convert-meta off')
except ImportError:
    pass

from anthropic import Anthropic
#「加载环境变量」的库
from dotenv import load_dotenv

load_dotenv(override=True)
# 注：走自定义网关时清掉可能冲突的 AUTH_TOKEN（与 s02 同）。
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)


WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)

#system prompt 多了一句 "All destructive operations require user approval."
SYSTEM = (
    f"You are a coding agent at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "All destructive operations require user approval."
)


#继承 s02：工具实现
def run_bash(command: str) -> str:
    try:
        #  返回一个 subprocess.CompletedProcess 对象
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, errors="replace", timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"


#  int | None 是联合类型（union），表示这个参数要么是整数，要么是 None，两者都合法。
def run_read(path: str, limit: int | None = None) -> str:
    try:
        lines = (WORKDIR / path).resolve().read_text(encoding="utf-8").splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def run_write(path: str, content: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        file_path = (WORKDIR / path).resolve()
        text = file_path.read_text(encoding="utf-8")
        if old_text not in text:
            return f"Error: text not found in {path}"
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


def run_glob(pattern: str) -> str:
    import glob as g
    try:
        matches = sorted({
            match for match in g.glob(
                pattern, root_dir=WORKDIR, recursive=True)
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)
        })
        shown = matches[:200]
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as e:
        return f"Error: {e}"


#工具定义与分发表
TOOLS = [
    #  input_schema 是一个标准的 JSON Schema 对象，它会约束模型怎么填参数。
    #  其中 type: object 表示参数整体是一个对象；properties定义有哪些字段以及各自类型——这里只有command，类型是string；
    #  required: ["command"] 表示这个字段必填，模型不能漏。
    #  这三样合起来告诉模型：调用时给我一个 {"command": "..."}，字符串，不能空。
    {"name": "bash",
     "description": "Run a shell command.",
     "input_schema": {"type": "object",
                      "properties": {"command": {"type": "string"}}, 
                       "required": ["command"]
                       }
    },


    {
        "name": "read_file", 
        "description": "Read file contents.",
        "input_schema": {
            "type": "object", 
            "properties": {
                "path": {"type": "string"}, 
                "limit": {"type": "integer"}
                }, 
            "required": ["path"]
            }
    },
    
    
    {
        "name": "write_file",
        "description": "Write content to a file.",
        "input_schema": {
            "type": "object", 
            "properties": {
                "path": {"type": "string"}, 
                "content": {"type": "string"}
                },
             "required": ["path", "content"]
             }
    },

    {"name": "edit_file", "description": "Replace exact text in a file once.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files matching a glob pattern; ** matches recursively.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}},
]

TOOL_HANDLERS = {
    "bash": run_bash, "read_file": run_read, "write_file": run_write,
    "edit_file": run_edit, "glob": run_glob,
}


# ── s03 新增：三道闸门权限
#闸门 1：硬拒绝名单 —— 永远禁止
#这是"拒绝"这一侧的最简形态：一张写死的字符串表
DENY_LIST = ["rm -rf /", "sudo", "shutdown", "reboot", "mkfs", "dd if=", "> /dev/sda"]

def check_deny_list(command: str) -> str | None:
    for pattern in DENY_LIST:
        if pattern in command:
            return f"Blocked: '{pattern}' is on the deny list"
    return None


# 闸门 2：规则匹配 —— 取决于上下文的检查
# 注：用一个正则去识别"破坏性命令词"（rm / del），前后要求是命令边界。
# 这是"启发式"——它想判断的是语义，这是不会进行任何的操作，而是把操作的权力留给用户
DESTRUCTIVE_COMMAND_WORD = re.compile(
    r"(?i)(?:^|[;&|()\n])\s*(?:rm|del)(?=\s|$|[;&|()])"
)


def contains_destructive_command(command: str) -> bool:
    return bool(DESTRUCTIVE_COMMAND_WORD.search(command))


#规则表 = "什么时候该问用户"的声明
#第 1 条：路径操作类工具，若目标解析后**跑出工作区** → 触发询问
#第 2 条：bash 命令疑似破坏性 → 触发询问
PERMISSION_RULES = [
    {"tools": ["read_file", "write_file", "edit_file"],
     "check": lambda args: not (WORKDIR / args.get("path", "")).resolve().is_relative_to(WORKDIR),
     "message": "Writing outside workspace"},
    {"tools": ["bash"],
     "check": lambda args: contains_destructive_command(args.get("command", "")) or
     any(kw in args.get("command", "") for kw in ["rm ", "> /etc/", "chmod 777"]),
     "message": "Potentially destructive command"},
]

def check_rules(tool_name: str, args: dict) -> str | None:
    for rule in PERMISSION_RULES:
        if tool_name in rule["tools"] and rule["check"](args):
            return rule["message"]
    return None


# 闸门 3：用户审批 —— 规则命中后，等用户确认
def ask_user(tool_name: str, args: dict, reason: str) -> str:
    print(f"\n\033[33m[permission] {reason}\033[0m")
    print(f"   Tool: {tool_name}({args})")
    choice = input("   Allow? [y/N] ").strip().lower()
    return "allow" if choice in ("y", "yes") else "deny"


# 管线：三道闸门加一起
def check_permission(block) -> bool:
    if block.name == "bash":
        reason = check_deny_list(block.input.get("command", ""))
        if reason:
            print(f"\n\033[31m[blocked] {reason}\033[0m")
            return False
    reason = check_rules(block.name, block.input)
    if reason:
        decision = ask_user(block.name, block.input, reason)
        if decision == "deny":
            return False
    return True


# ── Agent 循环：多插入了 check_permission() ───────────────

def agent_loop(messages: list):
    while True:
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        messages.append({"role": "assistant", "content": response.content})

        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            return

        #  result是工具调用的result
        results = []
        for block in tool_calls:
            print(f"\033[36m> {block.name}\033[0m")

            #   注：新增插进循环的一行。位置极其关键：
            #   它在 handler(**block.input) 之前——即"不可信参数进执行层"之前，之前说了handler是工具调用的内侧
            if not check_permission(block):
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": "Permission denied."})
                continue

            #  根据block.name拿出函数名
            #  注意注意：handler是一个函数！是一个函数对象
            handler = TOOL_HANDLERS.get(block.name)
            #  在Python里函数本身就是普通对象，可以像整数、字符串一样被存进变量、放进字典、传给别人。
            #  **是字典展开，把input依次放进去
            output = handler(**block.input) if handler else f"Unknown: {block.name}"
            print(str(output)[:200]+"...")
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})

        messages.append({"role": "user", "content": results})


if __name__ == "__main__":
    print("s03: Permission")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []
    while True:
        try:
            query = input("\001\033[36m\002s03 >> \001\033[0m\002")
        except (EOFError, KeyboardInterrupt):
            break
        if query.strip().lower() in ("q", "exit", ""):
            break
        history.append({"role": "user", "content": query})
        agent_loop(history)
        for block in history[-1]["content"]:
            if getattr(block, "type", None) == "text":
                print(block.text)
        print()


