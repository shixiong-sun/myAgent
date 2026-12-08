#!/usr/bin/env bash
# 构建小小手机端 APK。
#
# 做三件事（都是这台机器上踩过的坑）：
#   1. 国内镜像：pub / flutter storage 走 flutter-io.cn，Gradle 依赖走阿里云；
#   2. 固定 Android SDK 路径（本机 SDK 装在 ~/dev-tools/android-sdk，不在默认位置）；
#   3. 没有 keystore 时用 debug 签名 —— 能装能升级，发布前换成自己的 keystore。
set -euo pipefail

cd "$(dirname "$0")"

export PUB_HOSTED_URL="${PUB_HOSTED_URL:-https://pub.flutter-io.cn}"
export FLUTTER_STORAGE_BASE_URL="${FLUTTER_STORAGE_BASE_URL:-https://storage.flutter-io.cn}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/dev-tools/android-sdk}"
export ANDROID_SDK_ROOT="$ANDROID_HOME"

FLUTTER_BIN="${FLUTTER_BIN:-$HOME/dev-tools/flutter/bin}"
if [ ! -x "$FLUTTER_BIN/flutter" ]; then
  echo "找不到 flutter：$FLUTTER_BIN/flutter（用 FLUTTER_BIN=... 指定 SDK 的 bin 目录）" >&2
  exit 1
fi
export PATH="$FLUTTER_BIN:$PATH"

echo "==> flutter pub get"
flutter pub get

echo "==> flutter analyze"
# 只有 error / warning 拦构建；info（const 提示、命名风格）不该让 APK 构建失败。
# 之前这里是无参数 analyze，一条 info 就让 set -e 把整个构建掐掉 —— 明明代码能编译。
flutter analyze --no-fatal-infos

echo "==> flutter test"
flutter test

echo "==> flutter build apk --release"
flutter build apk --release

APK="build/app/outputs/flutter-apk/app-release.apk"
if [ -f "$APK" ]; then
  echo "==> 产物：$(pwd)/$APK"
  ls -lh "$APK"
fi
