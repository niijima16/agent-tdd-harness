#!/usr/bin/env bash
# 既存プロジェクトにハーネスを入れる。
#   使い方: ./install.sh /path/to/your-project
# 既存ファイルは上書きしない。衝突したものは *.harness として横に置き、手で統合してもらう。
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DST="${1:?使い方: ./install.sh <プロジェクトのパス>}"
DST="$(cd "$DST" && pwd)"

if [ "$SRC" = "$DST" ]; then
  echo "インストール先がハーネス自身です。別のプロジェクトを指定してください" >&2
  exit 1
fi

copy() {  # copy <元の相対パス> [<配置先の相対パス>]
  local rel="$1" dst="${2:-$1}"
  mkdir -p "$(dirname "$DST/$dst")"
  if [ -e "$DST/$dst" ]; then
    cp "$SRC/$rel" "$DST/$dst.harness"
    echo "  既存あり → $dst.harness として配置（手で統合してください）"
  else
    cp "$SRC/$rel" "$DST/$dst"
    echo "  追加: $dst"
  fi
}

echo "ハーネスを $DST に入れます"
for f in $(cd "$SRC" && find harness -type f ! -name '*.pyc' ! -path '*/__pycache__/*' | sort); do
  copy "$f"
done
# claude-config/ は導入先では .claude/ になる
for f in $(cd "$SRC/claude-config" && find . -type f | sed 's|^\./||' | sort); do
  copy "claude-config/$f" ".claude/$f"
done
copy CLAUDE.md
mkdir -p "$DST/notes" "$DST/requirements"
[ -e "$DST/requirements/example.md" ] || cp "$SRC/requirements/example.md" "$DST/requirements/example.md"

touch "$DST/.gitignore"
grep -qxF ".harness/" "$DST/.gitignore" || echo ".harness/" >> "$DST/.gitignore"

cat <<'EOF'

完了しました。次にやること:
  1. harness/config.json の paths（src / tests）と checks（テスト・型・lint・ビルド等のコマンド）をプロジェクトに合わせる
  2. *.harness ができた場合は、既存ファイルと手で統合する（特に .claude/settings.json のフック）
  3. python3 harness/checks.py all で機械チェックが動くことを確認する
EOF
