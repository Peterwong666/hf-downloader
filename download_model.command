#!/bin/zsh
# macOS Finder 双击启动脚本。

cd -- "$(dirname -- "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 Python 3。请先安装 Python 3.11 或更高版本：https://www.python.org/downloads/"
  echo "安装后重新双击本文件。"
  read -r _
  exit 1
fi

python3 download_model.py "$@"
exit_code=$?

echo ""
echo "程序已结束。可向上滚动查看结果；按回车关闭此窗口。"
read -r _
exit "$exit_code"
