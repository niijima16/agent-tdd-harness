#!/usr/bin/env bash
# claude-config/ を .claude/ に配置する（このフォルダで直接開発する場合に 1 回だけ実行）。
# 既存の .claude/ 内のファイルは上書きしない。
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p .claude
for f in $(cd claude-config && find . -type f | sed 's|^\./||' | sort); do
  mkdir -p ".claude/$(dirname "$f")"
  if [ -e ".claude/$f" ]; then
    echo "  既存あり（そのまま）: .claude/$f"
  else
    cp "claude-config/$f" ".claude/$f"
    echo "  配置: .claude/$f"
  fi
done
echo "完了しました。claude-config/ を変更したら、もう一度実行するか .claude/ に手で反映してください。"
