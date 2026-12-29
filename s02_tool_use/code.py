#!/usr/bin/env python3
"""
s02_tool_use.py —— 工具调用（Tool Use）

s01 的 agent 循环一个字不改。这一课只在它外面加了两样东西：
四支新工具 + 一张"分发表"（dispatch map）。

    +----------+      +-------+      +--------------------------+
    |   用户    | ---> |  LLM  | ---> | 工具分发（Dispatch）      |
    |  提示词   |      |       |      | bash       -> run_bash   |
    +----------+      +---+---+      | read_file  -> run_read   |
                          ^          | write_file -> run_write  |
                          |          | edit_file  -> run_edit   |
                          +----------+ glob       -> run_glob   |
                        tool_result  +--------------------------+
用法：
    pip install anthropic python-dotenv
    ANTHROPIC_API_KEY=... python s02_tool_use/code.py

"""

import os
import subprocess
from pathlib import Path

#   注：readline 是"锦上添花"的库：让命令行输入支持退格、方向键、行编辑。
#   与 Agent 逻辑无关，纯属交互体验；下面几行是 macOS libedit 下的 UTF-8 退格 bug 修复，可略读。
try:
    import readline
    readline.parse_and_bind('set bind-tty-special-chars off')
    readline.parse_and_bind('set input-meta on')
    readline.parse_and_bind('set output-meta on')
    readline.parse_and_bind('set convert-meta off')
except ImportError:
    pass


from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(override=True)

if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

#WORKDIR = 进程"当前工作目录"，它是本课 safe_path 的锚点
#所有"路径是否越界"的判断都相对于它。注意 s01 用的是 os.getcwd()，s02 收成了 WORKDIR，语义不变。
#需要注意的是python里面的常量不是真的改不了，而是一个君子协定
WORKDIR = Path.cwd()

#Anthropic不是一个函数，是一个类（class）。Anthropic(...) 是调用它的构造函数，造出一个对象——client
#有了这个后面我们才能写请求体
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

#环境提示差分化
ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)

#从 s01 的 "Use bash to solve tasks"变成 "Use tools to solve tasks"，并加了 "prefer dedicated file tools for file operations"。
#Agent的世界从"只有 shell "变成"有一系列的专用工具"。
SYSTEM = (
    f"You are a coding agent working at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use tools to solve tasks. Act, don't explain."
)


def run_bash(command: str) -> str:
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, errors="replace",
                           timeout=120)
        out = (r.stdout + r.stderr).strip()
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
    except (FileNotFoundError, OSError) as e:
        return f"Error: {e}"


#s02 新增：四个文件/查找工具
#本课出现的第一个"能力约束"safe_path
#作用是把"文件类工具"的操作范围钉死在工作区内。机制两步：
#     ① (WORKDIR / p).resolve() 把路径规范化（解开 .. 和符号链接，得到真实绝对路径）；
#     ② is_relative_to(WORKDIR) 判断它是否仍在工作区内，越界就抛错。
def safe_path(p: str) -> Path:
    path = (WORKDIR / p).resolve()                    #path为绝对路径
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path


def run_read(path: str, limit: int | None = None) -> str:
    try:
        lines = safe_path(path).read_text(encoding="utf-8").splitlines()
        #注：limit 给模型一个"只读前 N 行"的能力——节省上下文的手段
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more lines)"]
        return "\n".join(lines)
    except Exception as e:
        #   注：所有文件工具都把异常转成字符串返回，而不是抛出——
        #   因为返回值最终要作为 tool_result 回灌给模型；抛异常会直接崩掉整个 agent_loop。
        #   需要的是一种"把错误也变成对话内容"的设计，模型因此能看到失败并自己调整。
        return f"Error: {e}"


def run_write(path: str, content: str) -> str:
    try:
        file_path = safe_path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        file_path = safe_path(path)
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


#s02新增：工具定义
TOOLS = [
    {"name": "bash", "description": "Run a shell command.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read file contents.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to a file.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exact text in a file once.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
    {"name": "glob", "description": "Find files matching a glob pattern; ** matches recursively.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}},
]

#s02 新增：分发表
TOOL_HANDLERS = {
    "bash": run_bash, 
    "read_file": run_read, 
    "write_file": run_write,
    "edit_file": run_edit, 
    "glob": run_glob,
}


# ── Agent 循环：形状与 s01 完全相同，只有"执行"那一处改了 ─────────────
# s01: output = run_bash(block.input["command"])        # 写死一个工具
# s02: output = TOOL_HANDLERS[block.name](**block.input) # 查表分发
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

        results = []
   
        for block in tool_calls:
            
            print(f"\033[33m> {block.name}\033[0m")
            handler = TOOL_HANDLERS.get(block.name)
            output = handler(**block.input) if handler else f"Unknown: {block.name}"
            print(str(output)[:200])
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})

        messages.append({"role": "user", "content": results})


#入口
if __name__ == "__main__":
    print("s02: Tool Use - four tools added to s01")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    history = []
    while True:
        try:
            query = input("\001\033[36m\002s02 >> \001\033[0m\002")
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
