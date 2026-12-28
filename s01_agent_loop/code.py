#!/usr/bin/env python3
"""
s01_agent_loop.py —— Agent 循环

一个 AI 编程智能体的全部秘密可以浓缩成这一种模式：

    while True:
        response = LLM(messages, tools)      # 把消息发出去，拿回模型的回复
        if response 里没有 tool_use:          # 模型没想调工具
            break                            # 结束
        执行工具                              # 有工具调用就执行
        把结果追加回 messages                 # 结果回灌，再循环

    +----------+      +-------+      +---------+
    |   用户    | ---> |  LLM  | --->|  工具    |
    |  提示词   |      |       |     |  执行    |
    +----------+      +---+---+      +----+----+
                          ^               |
                          |  tool_result  |
                          +---------------+
                          （循环继续）

这就是核心循环：把工具结果反复喂回给模型，
直到模型自己决定停下来。后面的章节都在这个循环的外面加策略、加钩子、加生命周期控制。

用法：
    pip install anthropic python-dotenv
    ANTHROPIC_API_KEY=... python s01_agent_loop/code.py

注：这是整个教程的"地基课"——17课全部围绕同一颗循环，
   每一课只在它外面加一样东西（权限/钩子/子智能体/上下文压缩/…），
   循环本身从头到尾不变。读懂这 30 行，后面全部是加料。
"""

import os
import subprocess

# ★注：readline 是个"锦上添花"的库：让命令行输入支持退格、方向键、行编辑。
#   它和 Agent 逻辑毫无关系，纯属交互体验；导入失败就静默跳过。
#   下面几行是 macOS libedit 下的 UTF-8 退格 bug 修复（见官方 issue #143），可略读。
try:
    import readline
    # #143 UTF-8 退格修复（针对 macOS libedit）
    readline.parse_and_bind('set bind-tty-special-chars off')
    readline.parse_and_bind('set input-meta on')
    readline.parse_and_bind('set output-meta on')
    readline.parse_and_bind('set convert-meta off')
except ImportError:
    pass

# ★注：Anthropic 官方的 SDK（"那根电话线"）。
#   注意与之前的代码对比： openai 库 + DeepSeek；
#   这边用的是 anthropic 库 + Claude/etc。两家是"同一个理念、两套协议形状"：
#     · OpenAI/DeepSeek：system 放进 messages[0]；工具调用叫 tool_calls，参数是 JSON 字符串
#     · Anthropic：      system 是顶层单独参数；工具调用叫 tool_use，参数已是 dict
#   读的时候时刻对照，别有"哪个才对"的执念——它们是同一件事的两种写法。
from anthropic import Anthropic
from dotenv import load_dotenv

# ★注：从 .env 文件读取 ANTHROPIC_API_KEY / MODEL_ID，避免把密钥写在代码里，这不安全。
#   override=True.env 文件里的值,强行覆盖已经存在的环境变量
load_dotenv(override=True)

# ★注：如果配置了自定义网关地址（ANTHROPIC_BASE_URL，用于走中转/代理），
#   就清掉可能与它冲突的 AUTH_TOKEN。这是"换供应商/走中转"的兼容写法——
#   和你在 main.py 里换 base_url 调 DeepSeek 是同一个思路的另一种体现。
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

# ★注：环境提示差分化——同一份代码在 Windows 和类 Unix 上给出不同提示。
#   Windows 下 bash 工具其实走 cmd.exe，所以要提醒模型用 cmd 语法。
ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)
# ★注：system prompt 告诉模型"你是谁、在哪、该用什么"。注意它拼进了 os.getcwd()
#   ——即"当前工作目录"成了模型认知的一部分，这也是后面权限控制（s03）要管的范围。
#   适当的作外部化，有利于迭代、维护
SYSTEM = (
    f"You are a coding agent at {os.getcwd()}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use bash to solve tasks. Act, don't explain."
)

# ── 工具定义：s01 只给一个工具 —— bash ────────────────────────────────
# ★注：★这里是"工具投毒"要盯的靶心★。
#   模型对"这是个什么工具"的全部认知都来自下面这段 description。
#   谁改了这段文字，谁就改写了模型对这个工具的认知。
#   注意 Anthropic 这边的字段名与 OpenAI 不同：
#     · OpenAI：  {"type":"function","function":{"name","description","parameters"}}
#     · Anthropic：{"name","description","input_schema"}
#   形状不同，但"description 是给模型看的说明书"这件事完全相同。
#   MCP 挂钩的第一个代码环节是:"工具清单是怎么产生的"。第二个环节是工具"执行"端(工具怎么真的跑起来)。
TOOLS = [{
    "name": "bash",
    "description": "Run a shell command.",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}]


# ── 工具执行 ─────────────────────────────────────────────────────────
# ★注：★这是"不可信参数进入执行层"的最短路径★，也是防御该加闸门的地方。
#   上游：模型生成的 input["command"] —— 完全不可信。
#   下游：subprocess.run(..., shell=True) —— 直接在系统 shell 里执行。
#   dangerous 那行是一层"黑名单"，但它极其简陋（字符串包含匹配），
#   s03 会正经讨论为什么这类黑名单"不是安全边界"。
def run_bash(command: str) -> str:
    # ★注：黑名单式拦截。"任何危险串出现在命令里就拒绝"——
    #   问题是：能绕过的方式太多（大小写、变量拼接、编码、路径变形……）。
    #   它挡住的是"手滑"，不是"攻击"。这正好是 s03 的引子。
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        #只有下面一行是核心操作：把模型给的那个字符串交给系统 shell 去执行,再把输出收回来
        # ★注：shell=True —— 命令交给系统 shell 解释执行。
        #   这是"便利与风险"的经典权衡：模型能做的事很多，但攻击面也全开。
        #   timeout=120 是唯一一道硬约束（防止挂死），不是安全约束。
        r = subprocess.run(command, shell=True, cwd=os.getcwd(),
                           capture_output=True, text=True, errors="replace", timeout=120)
        out = (r.stdout + r.stderr).strip()
        # ★注：输出截断到 5 万字符 —— 这是"上下文管理"的雏形（s08 会系统讲）。
        #   工具输出会拼回 messages，太长会撑爆上下文。
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
    except (FileNotFoundError, OSError) as e:
        return f"Error: {e}"


# ── 核心模式：一个 while 循环，反复调用工具，直到模型停手 ──────────────
# ★注：★这就是整课的"心脏"，写法也许各有差异，但是agent很难绕开这个loop★。
def agent_loop(messages: list):
    while True:
        # ★注：★"把整个 messages 发出去"的那个动作★。
        #   模型无状态：它不记得上一轮，是"你每次重发完整 messages"在替它记忆。
        #   这一行也是信任边界的物理位置：右值是你可控的 list，左值是网络的不可信返回值。
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )

        # 追加 assistant 轮次
        # ★注：把模型这一轮的输出，贴上 "assistant" 标签、追加回 messages。
        #   下一步会整份重发，所以模型"读到自己刚说的话"——靠的是这段被回放的历史。
        messages.append({"role": "assistant", "content": response.content})

        # 如果模型没有调用工具，就结束
        # ★注：★给模型输出"分类"★：从 response.content 的一串"块"里，
        #   只挑出 type == "tool_use" 的那些（= 想动手的块）。
        #   没挑出东西（纯文字回复）→ 循环结束；挑出东西了 → 去执行。
        #   这一步在无条件相信"块自己报告的 type 是真的"——分类错了，后面全错。
        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            return

        # 执行每一个工具调用，收集结果
        # ★注：block 是"一次工具调用请求"，记录三样：
        #     name（调谁）、input（参数，模型生成的、不可信）、id（回执编号）。
        results = []
        for block in tool_calls:
            # ★注：把命令打出来给你看（黄色）。这是"可观测"的最小形态——
            #   你至少能看到模型要执行什么。生产系统里这对应日志/trace。
            print(f"\033[33m$ {block.input['command']}\033[0m")
            # ★注：★不可信参数直接进执行层★。block.input 是模型生成的，
            #   这里没有任何校验就交给 run_bash —— 攻防接缝就在这一行。
            output = run_bash(block.input["command"])
            print(output[:200])
            # ★注：把结果包成 tool_result。注意 tool_use_id = block.id ——
            #   用同一个 id 把"结果"和"当初的请求"对上号（回执编号配对）。
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })

        # 把工具结果回灌，循环继续
        # ★注：★注意：工具结果是以 role="user" 的身份追加的★。
        #   在 Anthropic 这套里，"工具返回"和"用户说的话"共用同一个 role。
        #   这不是笔误，是设计——它恰好说明：role 只是标签，不是隔离机制。
        #   模型分不清"这句是人说的、还是工具吐的"——间接注入的物理入口就在这。
        messages.append({"role": "user", "content": results})


# ── 入口 ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("s01: Agent Loop")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    # ★注：history 是整个会话的历史（messages 的那个 list），跨多轮用户提问累积。
    #   注意它和 agent_loop 内部的 messages 是同一个对象——所以对话有"记忆"。
    history = []
    while True:
        try:
            # \001/\002 告诉 Readline：这些 ANSI 转义符显示宽度为零。
            query = input("\001\033[36m\002s01 >> \001\033[0m\002")
        except (EOFError, KeyboardInterrupt):
            break
        if query.strip().lower() in ("q", "exit", ""):
            break
        # ★注：★"把用户的一句话，变成模型的世界"的那一行★。
        #   {"role":"user","content":query} —— 一个 dict，两个 key，
        #   而 role 只是个字符串标签：没有机制强制模型"必须把它当数据而非指令"。
        #   这就是注入的根源：数据与指令，挤在同一个 list 里，物理上无差别。
        history.append({"role": "user", "content": query})
        agent_loop(history)
        # 打印模型最后的文字回复
        # ★注：从最后一条 assistant 消息里，找 type=="text" 的块，打印出来。
        #   注意 history[-1] 是 agent_loop 最后追加的那条（可能是 assistant 回复）。
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if getattr(block, "type", None) == "text":
                    print(block.text)
        print()

