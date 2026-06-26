"""阶段一最小骨架：读输入 → LLM 回答 → 打印。

运行：uv run python src/main.py
"""
from pocketflow import Flow, Node

from llm import call_llm


class Prepare(Node):
    """把用户输入装进 shared，作为会话的初始 message。"""

    def prep(self, shared):
        return shared["user_input"]

    def post(self, shared, prep_res, exec_res):
        shared["messages"] = [{"role": "user", "content": prep_res}]
        return "default"


class AskLLM(Node):
    """调 LLM，打印回复并写入 shared。"""

    def prep(self, shared):
        return shared["messages"]

    def exec(self, messages):
        return call_llm(messages)

    def post(self, shared, prep_res, exec_res):
        print(exec_res)
        shared["answer"] = exec_res
        return "done"


def build_flow():
    prepare, ask = Prepare(), AskLLM()
    prepare >> ask
    return Flow(start=prepare)


if __name__ == "__main__":
    flow = build_flow()
    shared = {"user_input": "你好，请用一句话介绍你自己。"}
    flow.run(shared)
