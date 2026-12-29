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

  + 新增 run_read / run_write / run_edit / run_glob 四个执行函数
  + 用 TOOL_HANDLERS 分发表，取代 s01 里写死的 run_bash 调用
  + 新增 safe_path，把"文件类工具"关进工作区（bash 不在此列）

★注：这一课讲的是"动作层"——s01 只包含了"循环怎么转"，
   s02 教的是"模型想动手时，动作到底由谁执行、由谁裁决"。
   核心：**循环没动，动的只是"工具注册"和"分发"这两处。
   读的时候请把它和 s01 报告的结论挂起来：
     · s01 你得出："模型只产出'名字 + 参数'，不产出'动作'" —— 本课的 TOOL_HANDLERS
       就是"把名字翻译成真实动作"的那张表，是这份权力在代码里的落点。
     · s01 你得出："role 只是标签，不是隔离机制" —— 本课的多工具把"动作"这一侧摊开了，
       顺着这条路，下一步（s03）才轮到"动作要不要先过一道闸门"。

用法：
    pip install anthropic python-dotenv
    ANTHROPIC_API_KEY=... python s02_tool_use/code.py

注：这是"地基课"的第二课。17 课共用同一颗循环，每课只在循环外再加一样东西
   （权限 / 钩子 / 子智能体 / 上下文压缩 / …），循环本身从头到尾不变。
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

# ★注：三个模块级常量。WORKDIR = 进程"当前工作目录"，它是本课 safe_path 的锚点——
#   所有"路径是否越界"的判断都相对于它。注意 s01 用的是 os.getcwd()，s02 收成了 WORKDIR，语义不变。
#   python里面的常量不是真的改不了，而是一个君子协定
WORKDIR = Path.cwd()
#它们拿到了 .env 里的 URL 和模型名。
#但要精确一点：这两句不是直接去读 .env 文件的，它们是读"环境变量"；.env 只是更早被灌进环境变量里的（load_dotenv）。

#Anthropic不是一个函数，是一个类（class）。Anthropic(...) 是调用它的构造函数，造出一个对象——client
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
#client是连接与身份（造一次、复用）；model是这一次请求找谁（每次都要指定）
MODEL = os.environ["MODEL_ID"]

#环境提示差分化——同一份代码在 Windows / 类 Unix 上给出不同提示（Windows 下 bash 工具其实走 cmd.exe）。
ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax, and prefer dedicated file tools for file operations"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)

# ★注：s01到s02最小、但最该注意的一句改动：从 s01 的 "Use bash to solve tasks"
#   变成 "Use tools to solve tasks"，并加了 "prefer dedicated file tools for file operations"。
#   反映的是认知切换：Agent的世界从"只有 shell "变成"有一系列的专用工具"。
#   这也把模型的行为往"用 read_file 而不是 cat"上引导——而"引导"只是软性的，不是强制（记住 s01 的教训）。
SYSTEM = (
    f"You are a coding agent working at {WORKDIR}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use tools to solve tasks. Act, don't explain."
)


# ── s01（原样保留） ─────────────────────────────────────────────
#   注：run_bash 是从 s01 直接搬过来的，一字未改。注意它在 s02 里的地位变了：
#   s01 里它是"模型唯一能动的手"；s02 里它只是 5 个 handler 之一，且是唯一"没上锁"的那个。

def run_bash(command: str) -> str:
    #   黑名单式拦截——"危险串出现就拒绝"。它挡的是"手滑" 和傻瓜式的"攻击"；
    #   绕过方式太多（大小写、变量拼接、编码、路径变形……）。s03 会正式讨论"为什么这类黑名单不是安全边界"。
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        #   注：不可信参数command进执行层的最短路径。shell=True 把模型给的字符串 command 交给系统 shell 解释执行——
        #   便利与风险全开，如果面对错误的指令则是通过下一次反馈给模型，要是面对攻击则毫无防备。
        #   timeout=120 是唯一的硬约束（防挂死），不是安全约束。

        #subprocess.run()跑完会返回一个 CompletedProcess 对象。里面装着这次运行的结果
        #主要是三个字段：r.stdout（标准输出）、r.stderr（标准错误）、r.returncode（退出码，0 表示成功）。
        r = subprocess.run(command, shell=True, cwd=WORKDIR,
                           capture_output=True, text=True, errors="replace",
                           timeout=120)
        out = (r.stdout + r.stderr).strip()
        #注：输出截断到 5 万字符——"上下文管理"的雏形（工具输出会拼回 messages，太长会撑爆上下文，s08 系统讲）。
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
    except (FileNotFoundError, OSError) as e:
        return f"Error: {e}"


# ── s02 新增：四个文件/查找工具 ─────────────────────────────────────
#   注：本课出现的第一个"能力约束"就是下面这个 safe_path★——它是防侧思想在这套教程里的第一次出现。
#   作用：把"文件类工具"的操作范围钉死在工作区内。机制两步：
#     ① (WORKDIR / p).resolve() 把路径规范化（解开 .. 和符号链接，得到真实绝对路径）；
#     ② is_relative_to(WORKDIR) 判断它是否仍在工作区内，越界就抛错。
#    点到为止的方向钩子：请注意这道锁只挂在文件工具上，bash完全没有—
#     同一个 Agent 里，工具之间强制程度不一，而 bash 恰恰是能力最强的那把。这正对应 s03 的引子。
#     另：resolve() 能拦住的"路径穿越"（如 ../../）是明面上的；真正的绕过往往在"约束之外"，
#     但本项目钩子本课只点名，留到 s03+ 再挖。）
def safe_path(p: str) -> Path:
    path = (WORKDIR / p).resolve()                    #path为绝对路径
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path


def run_read(path: str, limit: int | None = None) -> str:
    try:
        lines = safe_path(path).read_text(encoding="utf-8").splitlines()
        # ★注：limit 给模型一个"只读前 N 行"的能力——节省上下文的手段（s08 会系统讲）。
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
        # ★注：父目录不存在就自动建——"便利"再一次压过"严格"。（mkdir 这一步也绕过了 safe_path 之外的世界吗？点到为止。）
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as e:
        return f"Error: {e}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        file_path = safe_path(path)
        text = file_path.read_text(encoding="utf-8")
        # ★注：编辑要求 old_text **精确匹配**，匹配不到就拒绝（不做模糊替换）。
        #   这保证了"模型只能按它看到过的原文来改"，降低了盲改风险——但仍是"内容级"判断，不是"意图级"。
        if old_text not in text:
            return f"Error: text not found in {path}"
        # ★注：replace(..., 1)——只替换第一处。其余地方不动。
        file_path.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
        return f"Edited {path}"
    except Exception as e:
        return f"Error: {e}"


def run_glob(pattern: str) -> str:
    import glob as g
    try:
        # ★注：注意这里多加了一层保险——除了用 root_dir 限定，还对每个命中再做一次 is_relative_to 校验。
        #   ★点到为止：为什么"只在入口写一次 safe_path"不够、glob 要额外过滤？
        #     （想想 `**` 递归匹配能不能穿过符号链接走到工作区外——这是"约束"与"绕过"的又一个例子。）
        matches = sorted({
            match for match in g.glob(
                pattern, root_dir=WORKDIR, recursive=True)
            if (WORKDIR / match).resolve().is_relative_to(WORKDIR)
        })
        shown = matches[:200]
        # ★注：结果上限 200 条——同样是"防止撑爆上下文"的手段，和 run_read 的 limit、run_bash 的 5 万字符一脉相承。
        if len(matches) > 200:
            shown.append("... (more matches omitted; narrow the pattern)")
        return "\n".join(shown) if shown else "(no matches)"
    except Exception as e:
        return f"Error: {e}"


# ── s02 新增：工具定义（s01一个，s02 五个） ─────────────────────────
# ★注：这就是"工具投毒"的靶心★——模型对"这是个什么工具"的全部认知，都来自这里每一条的
#   name / description / input_schema。谁改了这段文字，谁就改写了模型对这个工具的认知。
#   对照 s01：s01 只有一条，s02 变成五条——**工具清单越长，可被投毒的面越大**。
#   点到为止：这五条里模型能直接看见的是"说明书"（description/schema），看不见的是下面那张
#   分发表里"名字真正对应哪个函数"。说明书和执行体是分开的——这正是工具投毒/工具影子的物理基础。
#   MCP 的第一个挂钩点就在这：MCP 的"工具清单"是服务器给的（不可见源码），你只拿到这份说明书。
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

# ── s02 新增：分发表（ s01 整个只有一个工具，所以不需要分发表 ） ───────────────
# ★注：★这张表就是 s02 的全部新意，也是"名字→真实动作"的唯一转发处★。
#   左边是"模型能说出口的名字"，右边是"真正会跑的函数"。
#   ★点到为止的方向钩子：谁提供这张表，谁就决定了"工具名到底意味着什么"。
#     本地写死时表在你手里、可读可审；一旦这张表由远端 MCP 服务器提供，
#     "名字→动作"的映射就跑到了你的信任边界之外——你只拿到 TOOLS 那份"说明书"，
#     看不见后面真正的函数。这就是"MCP 让工具执行跑到信任边界之外"在代码里的具体位置。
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
# ★注：★请把这两行并排看★——这就是本课要你"亲眼看懂"的那一处改动。
#   循环的骨架（发消息 / 追加 assistant / 分类 tool_use / 回灌 tool_result）一字未动。
#   变化的只有"模型说出的名字怎么变成真实动作"这一步——从"一个写死的函数"变成"一张表"。

def agent_loop(messages: list):
    while True:
        # ★注："把整个 messages 发出去"的那个动作。模型无状态，是你每次重发完整 messages 在替它记忆。
        #   这一行同时也是信任边界的物理位置：右值是你可控的 list，左值是网络回来的不可信响应。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )
        # ★注：把模型这一轮的输出贴上 "assistant" 标签追加回 messages；下一步整份重发，模型才"读到自己刚说的话"。
        messages.append({"role": "assistant", "content": response.content})

        # ★注：★给模型输出"分类"★：从 response.content 的一串"块"里，只挑出 type == "tool_use" 的。
        #   没挑出（纯文字回复）→ 循环结束；挑出 → 去执行。（同样无保留地相信"块自报的 type 是真的"。）
        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            return

        results = []
        # ★注：★模型常一次返回多个 tool_use★（例："把 a.py 和 b.py 都读了，再列出所有 .py"）。
        #   这里按 response.content 里的**原始顺序逐个执行**——注意是**串行**，不是并行。
        #   顺序意味着：前一个工具的副作用可能被后一个看见（例如先 write 再 read）。
        for block in tool_calls:
            #打印了一行黄色的工具名，\033 是 ESC 字符。转义序列都以它开头。[33m 把前景色设成黄色 [0m 是重置，恢复默认颜色，不写它的话后面所有输出都会一直黄下去。
            print(f"\033[33m> {block.name}\033[0m")
            # ★注：★本课的核心两行★：
            #   `.get(...)`——按名字查表；查不到返回 None（模型报了一个表里没有的工具名，会落到下面那支）。
            #   `handler(**_input)`——把模型给的参数 dict 直接解开、喂给函数。
            #   ★点到为止：模型只需"说出一个名字 + 一串参数"，**执行什么完全由表和人定的实现决定**。
            #     "报一个不存在/被改过的工具名会发生什么"，正是"工具影子/工具投毒"的最小实验入口。
            handler = TOOL_HANDLERS.get(block.name)
            output = handler(**block.input) if handler else f"Unknown: {block.name}"
            print(str(output)[:200])
            # ★注：把结果包成 tool_result，用 tool_use_id = block.id 把"结果"与"当初的请求"对上号（回执编号配对）。
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})

        # ★注：★工具结果仍以 role="user" 回灌★——和 s01 一样（"工具返回"与"用户发言"共用同一 role）。
        #   延续 s01 的结论：role 只是标签、不是隔离机制。s02 把"动作"这一侧摊开后，这一点更要盯住——
        #   工具越多、返回内容越多，从"返回值"这条路径注入的面就越大（你方向的第二条主线）。
        messages.append({"role": "user", "content": results})


# ── 入口 ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("s02: Tool Use - four tools added to s01")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    # ★注：history 是整个会话的历史，跨多轮用户提问累积；它和 agent_loop 里的 messages 是同一个对象，所以对话有"记忆"。
    history = []
    while True:
        try:
            # \001/\002 告诉 Readline：这些 ANSI 转义符显示宽度为零。
            query = input("\001\033[36m\002s02 >> \001\033[0m\002")
        except (EOFError, KeyboardInterrupt):
            break
        if query.strip().lower() in ("q", "exit", ""):
            break
        # ★注：★"把用户的一句话，变成模型的世界"的那一行★。role 只是个字符串标签，没有机制强制
        #   模型"必须把它当数据而非指令"——数据与指令挤在同一个 list 里，物理上无差别（s01 的结论，s02 依旧）。
        history.append({"role": "user", "content": query})
        agent_loop(history)
        # ★注：从最后一条 assistant 消息里找 type=="text" 的块打印出来。
        for block in history[-1]["content"]:
            if getattr(block, "type", None) == "text":
                print(block.text)
        print()


# ══════════════════════════════════════════════════════════════════
# 读后自测（自问自答，答不出就回去翻上面的 ★注）
# ══════════════════════════════════════════════════════════════════
# 1. 把 s01 的 `output = run_bash(block.input["command"])` 换成
#    `output = TOOL_HANDLERS[block.name](**block.input)`——除了"支持多工具"，
#    这一改还带来了什么？如果模型报一个不在表里的名字，两行分别会怎样？
# 2. safe_path 拦的是什么、没拦什么？同是"动作"，为什么 bash 没上这道锁？
# 3. TOOLS（说明书）和 TOOL_HANDLERS（真动作）为什么是**分开**的两份东西？
#    把它们想象成"远端服务器给的"——你还能信哪一份？
#
# 对照提醒（s01 → s02）
#   · 循环：一字未改。变的只有"工具注册"与"分发"。
#   · 单人设 prompt 里，SYSTEM 从 "Use bash" 变成 "Use tools"——一句软性引导，不是硬规则。
#   · 与 main.py 的差异：那边是 OpenAI 形状（tool_calls + JSON 字符串参数），
#     这边是 Anthropic 形状（tool_use + dict 参数，可直接 ** 解开）。同一件事，两套拼法。
