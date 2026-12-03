#!/usr/bin/env bash
# 发布手机端安装包：把构建产物复制成 data/releases/xiaoxiao-<versionCode>.apk
#
# 用法：scripts/publish_apk.sh ["这一版改了什么"]
# 版本号取自 apps/mobile/pubspec.yaml 的 `version: x.y.z+N` 里的 N，
# 手机端「更多 → 检查更新」按这个号比大小。
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
pubspec="$repo_root/apps/mobile/pubspec.yaml"
apk_src="$repo_root/apps/mobile/build/app/outputs/flutter-apk/app-arm64-v8a-release.apk"
release_dir="$repo_root/data/releases"

version_line="$(grep -m1 '^version:' "$pubspec")"
version_full="${version_line#version: }"
version_name="${version_full%%+*}"
version_code="${version_full##*+}"

if [[ ! -f "$apk_src" ]]; then
  echo "找不到构建产物：$apk_src" >&2
  echo "先跑：cd apps/mobile && flutter build apk --release --split-per-abi" >&2
  exit 1
fi

mkdir -p "$release_dir"
cp "$apk_src" "$release_dir/xiaoxiao-$version_code.apk"

notes="${1:-}"
python3 - "$release_dir/xiaoxiao-$version_code.json" "$version_name" "$notes" <<'PY'
import json, sys
path, version_name, notes = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "w", encoding="utf-8") as handle:
    json.dump({"version_name": version_name, "notes": notes}, handle, ensure_ascii=False, indent=2)
PY

echo "已发布：$release_dir/xiaoxiao-$version_code.apk（${version_name}，$(du -h "$release_dir/xiaoxiao-$version_code.apk" | cut -f1)）"
echo "手机端：更多 → 检查更新"
