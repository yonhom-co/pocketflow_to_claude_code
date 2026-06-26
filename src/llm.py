"""LLM 客户端封装。

阶段二起改走火山方舟编程套餐的 Anthropic 兼容端点，使用原生 tool use。
端点：base_url + /v1/messages
鉴权：Authorization: Bearer <key>（anthropic SDK 用 auth_token 即可）。
"""
import os

from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv()

client = Anthropic(
    base_url=os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/coding"),
    auth_token=os.getenv("ARK_API_KEY"),
)

MODEL = os.getenv("ARK_MODEL", "glm-5.2")
MAX_TOKENS = int(os.getenv("ARK_MAX_TOKENS", "8192"))
