"""pfcc 命令入口：把 src/ 加入 sys.path，再调用 src/main.py 的 main()。

这样 src 内部仍可用裸 import（from flow import ...），
而 pip 安装后 `pfcc` 命令可直接运行。
"""
import os
import sys

_SYS = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(_SYS, "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)


def main():
    from main import main as _main
    _main()


if __name__ == "__main__":
    main()
