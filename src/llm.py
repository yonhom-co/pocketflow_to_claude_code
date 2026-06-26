"""LLM 客户端封装。

阶段一：走火山方舟（Volcengine Ark）的 OpenAI 兼容接口，模型 glm-5.2。
后续阶段切换到 Anthropic 原生 tool use 时，这里会成为唯一的替换点。
"""
import os

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

client = OpenAI(
    api_key=os.getenv("ARK_API_KEY"),
    base_url=os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3"),
)

MODEL = os.getenv("ARK_MODEL", "glm-5.2")
# glm-5.2 会先输出 thinking（reasoning_content），需要足够 max_tokens 才能拿到正文
MAX_TOKENS = int(os.getenv("ARK_MAX_TOKENS", "2048"))


def call_llm(messages):
    """以 OpenAI 兼容协议调用 Ark 编程套餐端点。

    Args:
        messages: OpenAI 风格的 messages 列表。

    Returns:
        模型的文本回复（thinking 部分不返回给调用方）。
    """
    resp = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        max_tokens=MAX_TOKENS,
    )
    return resp.choices[0].message.content
