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
"""

import os
import subprocess

#readline 是个"锦上添花"的库：让命令行输入支持退格、方向键、行编辑
#它和 Agent 逻辑毫无关系，纯属交互体验；导入失败就静默跳过
#下面几行是 macOS libedit 下的 UTF-8 退格 bug 修复（见官方 issue #143）
try:
    import readline
    # #143 UTF-8 退格修复（针对 macOS libedit）
    readline.parse_and_bind('set bind-tty-special-chars off')
    readline.parse_and_bind('set input-meta on')
    readline.parse_and_bind('set output-meta on')
    readline.parse_and_bind('set convert-meta off')
except ImportError:
    pass

# Anthropic 官方的 SDK
from anthropic import Anthropic
from dotenv import load_dotenv

#从 .env 文件读取 ANTHROPIC_API_KEY / MODEL_ID，避免把密钥写在代码里
#override=True.env 文件里的值,强行覆盖已经存在的环境变量
load_dotenv(override=True)

#如果配置了自定义网关地址（ANTHROPIC_BASE_URL），就清掉可能与它冲突的 AUTH_TOKEN
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

#强调系统环境，属于系统提示词的一部分
# 环境提示差分化——同一份代码在 Windows 和类 Unix 上给出不同提示
ENVIRONMENT_PROMPT = (
    "Windows: the bash tool runs through cmd.exe; use cmd.exe syntax, not Unix "
    "Bash or PowerShell syntax"
    if os.name == "nt"
    else "Unix-like: the bash tool runs the system shell"
)

#system prompt
SYSTEM = (
    f"You are a coding agent at {os.getcwd()}. Environment: {ENVIRONMENT_PROMPT}. "
    "Use bash to solve tasks. Act, don't explain."
)

#工具定义：s01只有一个工具`bash`
TOOLS = [{
    "name": "bash",
    "description": "Run a shell command.",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}]


# 工具执行
def run_bash(command: str) -> str:
    #黑名单式拦截
    #"任何危险串出现在命令里就拒绝",但是实在是有很多绕过的风险
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(d in command for d in dangerous):
        return "Error: Dangerous command blocked"
    try:
        #把模型给的那个字符串交给系统 shell 执行,再把输出收回来
        #shell=True —— 命令交给系统 shell 解释执行。
        r = subprocess.run(command, shell=True, cwd=os.getcwd(),
                           capture_output=True, text=True, errors="replace", timeout=120)
        out = (r.stdout + r.stderr).strip()
        #工具输出会拼回 messages，要防止内容过长
        return out[:50000] if out else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
    except (FileNotFoundError, OSError) as e:
        return f"Error: {e}"


#agent loop
def agent_loop(messages: list):
    while True:
        #请求体
        response = client.messages.create(
            model=MODEL, system=SYSTEM, messages=messages,
            tools=TOOLS, max_tokens=8000,
        )

        #写入历史消息
        messages.append({"role": "assistant", "content": response.content})

        #终止判断-是否有工具调用
        tool_calls = [
            block for block in response.content if block.type == "tool_use"
        ]
        if not tool_calls:
            return

        #调用工具
        results = []
        for block in tool_calls:
            print(f"\033[33m$ {block.input['command']}\033[0m")
            output = run_bash(block.input["command"])
            print(output[:200])
            results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": output,
            })

        #追加历史消息，注意role为user
        #在messages里只存在user和assistant两个role，这和openai sdk设计不同
        messages.append({"role": "user", "content": results})


#入口
if __name__ == "__main__":
    print("s01: Agent Loop")
    print("Enter a question, press Enter to send. Type q to quit.\n")

    #history和 agent_loop 没多大区别
    history = []
    while True:
        try:
            query = input("\001\033[36m\002s01 >> \001\033[0m\002")
        except (EOFError, KeyboardInterrupt):
            break
        if query.strip().lower() in ("q", "exit", ""):
            break
        history.append({"role": "user", "content": query})
        agent_loop(history)
        # 打印模型最后的文字回复
        # 从最后一条 assistant 消息里，找 type=="text" 的块，打印出来
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if getattr(block, "type", None) == "text":
                    print(block.text)
        print()

