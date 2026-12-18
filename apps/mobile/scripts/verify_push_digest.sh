#!/usr/bin/env bash
# Dart 与 Kotlin 推送配置摘要跨语言一致性校验。
#
# 做的事：
#   1. 用真实 Kotlin 编译器编译仓库里的 PushDigest.kt（不是复制一份算法）；
#   2. 用真实 Dart 实现（lib/core/push_digest.dart + tool/push_digest_dart_runner.dart）
#      计算同一批测试向量；
#   3. 逐向量比较 Dart / Kotlin 输出，并检查规范化不变量（空白/尾斜杠/碰撞/非空白保留）。
#   任一向量不一致或格式非法，返回非零退出码；全部一致输出 PASS。
#
# 用法（任意工作目录）：bash apps/mobile/scripts/verify_push_digest.sh
# 可用环境变量覆盖：DART_BIN、KOTLINC、JAVA_BIN。
# 不打印 Token 原文（向量以 base64 写在临时目录，stdout 只输出标签与摘要）。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOBILE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
KOTLIN_SRC="$MOBILE_DIR/android/app/src/main/kotlin/com/xiaoxiao/app/PushDigest.kt"
DART_RUNNER="tool/push_digest_dart_runner.dart"

if [[ ! -f "$KOTLIN_SRC" ]]; then
  echo "找不到 Kotlin 摘要源码：$KOTLIN_SRC" >&2
  exit 2
fi

# ---------------------------------------------------------------- Dart
find_dart() {
  if [[ -n "${DART_BIN:-}" ]]; then
    echo "$DART_BIN"
    return 0
  fi
  if command -v dart >/dev/null 2>&1; then
    command -v dart
    return 0
  fi
  local c
  for c in \
    "${FLUTTER_ROOT:-}/bin/dart" \
    "${FLUTTER_HOME:-}/bin/dart" \
    "$HOME/dev-tools/flutter/bin/dart" \
    "/opt/flutter/bin/dart" \
    "/opt/hostedtoolcache/flutter"/*/x64/bin/dart; do
    if [[ -n "$c" && -x "$c" ]]; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

DART="$(find_dart)" || {
  echo "找不到 dart（设置 DART_BIN 或把 Flutter SDK 的 bin 加入 PATH）" >&2
  exit 3
}

if [[ ! -f "$MOBILE_DIR/.dart_tool/package_config.json" ]]; then
  FLUTTER_BIN="$(dirname "$DART")/flutter"
  if [[ -x "$FLUTTER_BIN" ]]; then
    (cd "$MOBILE_DIR" && PUB_HOSTED_URL=https://pub.dev "$FLUTTER_BIN" pub get --offline >/dev/null)
  else
    echo "缺少 .dart_tool/package_config.json，请先在 apps/mobile 执行 flutter pub get" >&2
    exit 3
  fi
fi

# ---------------------------------------------------------------- Java / Kotlin
JAVA_BIN="${JAVA_BIN:-}"
if [[ -z "$JAVA_BIN" ]]; then
  if [[ -n "${JAVA_HOME:-}" && -x "$JAVA_HOME/bin/java" ]]; then
    JAVA_BIN="$JAVA_HOME/bin/java"
  else
    JAVA_BIN="$(command -v java || true)"
  fi
fi

KOTLINC_BIN="${KOTLINC:-}"
if [[ -z "$KOTLINC_BIN" ]] && command -v kotlinc >/dev/null 2>&1; then
  KOTLINC_BIN="$(command -v kotlinc)"
fi
if [[ -z "$KOTLINC_BIN" ]]; then
  for c in \
    /opt/kotlin/kotlinc/bin/kotlinc \
    "$HOME/.sdkman/candidates/kotlin/current/bin/kotlinc" \
    /usr/local/bin/kotlinc; do
    if [[ -x "$c" ]]; then
      KOTLINC_BIN="$c"
      break
    fi
  done
fi

GRADLE_MODULES="${GRADLE_USER_HOME:-$HOME/.gradle}/caches/modules-2/files-2.1"
EMBEDDABLE_CP=""
STDLIB_JAR=""

# Gradle 缓存里的 kotlin-compiler-embeddable 兜底（开发机通常已有 Gradle 构建缓存）
find_gradle_kotlin() {
  [[ -d "$GRADLE_MODULES" ]] || return 1
  local kc stdlib kver a j cp
  kc="$(find "$GRADLE_MODULES/org.jetbrains.kotlin/kotlin-compiler-embeddable" \
    -name 'kotlin-compiler-embeddable-*.jar' ! -name '*-sources.jar' 2>/dev/null | sort -V | tail -1)"
  stdlib="$(find "$GRADLE_MODULES/org.jetbrains.kotlin/kotlin-stdlib" \
    -name 'kotlin-stdlib-*.jar' ! -name '*-sources.jar' 2>/dev/null | sort -V | tail -1)"
  [[ -n "$kc" && -n "$stdlib" ]] || return 1
  kver="$(basename "$kc" | sed -E 's/^kotlin-compiler-embeddable-([0-9.]+)\.jar$/\1/')"
  cp="$kc:$stdlib"
  for a in \
    "org.jetbrains.kotlin/kotlin-reflect/kotlin-reflect-$kver.jar" \
    "org.jetbrains.kotlin/kotlin-script-runtime/kotlin-script-runtime-$kver.jar" \
    "org.jetbrains.kotlinx/kotlinx-coroutines-core-jvm/kotlinx-coroutines-core-jvm-1.9.0.jar" \
    "org.jetbrains/annotations/annotations-13.0.jar" \
    "org.jetbrains.intellij.deps/trove4j/trove4j-1.0.20200330.jar"; do
    j="$(find "$GRADLE_MODULES/$(dirname "$a")" -name "$(basename "$a")" 2>/dev/null | head -1)"
    if [[ -z "$j" ]]; then
      j="$(find "$GRADLE_MODULES/$(dirname "$a")" -name "*.jar" ! -name '*-sources.jar' 2>/dev/null | sort -V | tail -1)"
    fi
    [[ -n "$j" ]] && cp="$cp:$j"
  done
  EMBEDDABLE_CP="$cp"
  STDLIB_JAR="$stdlib"
  return 0
}

if [[ -n "$KOTLINC_BIN" ]]; then
  echo "[verify] Kotlin compiler: $KOTLINC_BIN (kotlinc CLI)" >&2
elif find_gradle_kotlin; then
  echo "[verify] Kotlin compiler: kotlin-compiler-embeddable (Gradle cache)" >&2
else
  echo "找不到 Kotlin 编译器：安装 kotlinc，或先执行一次 Gradle/Flutter 构建生成缓存" >&2
  exit 4
fi
if [[ -z "$JAVA_BIN" || ! -x "$JAVA_BIN" ]]; then
  echo "找不到 java，可设置 JAVA_BIN 或 JAVA_HOME" >&2
  exit 4
fi

# ---------------------------------------------------------------- 测试向量
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
chmod 700 "$TMP_DIR"
VECTORS="$TMP_DIR/vectors.tsv"

python3 - "$VECTORS" <<'PY'
import base64
import sys

out_path = sys.argv[1]
URL = "http://192.168.1.8:8765"
TOKEN = "secret-token"


def b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


vectors = [
    ("plain", URL, TOKEN),
    ("other_url", "http://192.168.1.8:8766", TOKEN),
    ("other_token", URL, "other-token"),
    ("collision_Aa", URL, "Aa"),
    ("collision_BB", URL, "BB"),
    ("trailing_slash", URL + "/", TOKEN),
    ("trailing_slashes", URL + "///", TOKEN),
    ("ascii_space", "  " + URL + "  ", "  " + TOKEN + "  "),
    ("tab_pad", "\t" + URL + "\t", "\t" + TOKEN + "\t"),
    ("newline_pad", "\n" + URL + "\n", "\n" + TOKEN + "\n"),
    ("cr_pad", "\r" + URL + "\r", "\r" + TOKEN + "\r"),
    ("nbsp_pad", "\u00a0" + URL + "\u00a0", "\u00a0" + TOKEN + "\u00a0"),
    ("ideographic_space", "\u3000" + URL + "\u3000", "\u3000" + TOKEN + "\u3000"),
    ("em_space", "\u2003" + URL + "\u2003", "\u2003" + TOKEN + "\u2003"),
    (
        "mixed_whitespace",
        " \t\r\n\u00a0\u2003\u3000" + URL + "\u3000\u2003\u00a0\n\r\t ",
        " \t\r\n\u00a0\u2003\u3000" + TOKEN + "\u3000\u2003\u00a0\n\r\t ",
    ),
    ("nul_colon_newline", URL + "/a:b\nc\x00d", "to:ken\nline\x00end"),
    ("non_ascii", "https://例子.测试:8443", "令牌-密码-😀"),
    ("zero_width_token", URL, "\u200b" + TOKEN),
    ("zero_width_url", URL + "\u200b", TOKEN),
    ("bom_token", URL, "\ufeff" + TOKEN),
    ("inner_space_token", URL, "sec ret token"),
]

# 全部 25 个 Unicode White_Space 码点：每个分别测 URL 前置/后置、Token 前置/后置
WHITESPACE_CODEPOINTS = [
    0x0009, 0x000A, 0x000B, 0x000C, 0x000D,
    0x0020, 0x0085, 0x00A0, 0x1680,
    0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A,
    0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
]
assert len(WHITESPACE_CODEPOINTS) == 25
for cp in WHITESPACE_CODEPOINTS:
    ws = chr(cp)
    tag = f"U+{cp:04X}"
    vectors.extend([
        (f"ws_{tag}_url_before", ws + URL, TOKEN),
        (f"ws_{tag}_url_after", URL + ws, TOKEN),
        (f"ws_{tag}_token_before", URL, ws + TOKEN),
        (f"ws_{tag}_token_after", URL, TOKEN + ws),
    ])

with open(out_path, "w", encoding="utf-8") as handle:
    for label, url, token in vectors:
        handle.write(f"{label}\t{b64(url)}\t{b64(token)}\n")
PY

cat > "$TMP_DIR/DigestRunner.kt" <<'KOTLIN'
import com.xiaoxiao.app.pushConfigDigest
import java.io.File
import java.util.Base64

fun main(args: Array<String>) {
    val lines = File(args[0]).readLines()
    for (raw in lines) {
        if (raw.isBlank()) continue
        val parts = raw.split("\t")
        if (parts.size != 3) {
            System.err.println("bad vector line")
            kotlin.system.exitProcess(65)
        }
        val url = String(Base64.getDecoder().decode(parts[1]), Charsets.UTF_8)
        val token = String(Base64.getDecoder().decode(parts[2]), Charsets.UTF_8)
        println(parts[0] + "\t" + pushConfigDigest(url, token))
    }
}
KOTLIN

# ---------------------------------------------------------------- 编译并运行 Kotlin
if [[ -n "$KOTLINC_BIN" ]]; then
  if ! "$KOTLINC_BIN" "$KOTLIN_SRC" "$TMP_DIR/DigestRunner.kt" \
      -include-runtime -d "$TMP_DIR/digest.jar" >"$TMP_DIR/kotlinc.log" 2>&1; then
    echo "Kotlin 编译失败：" >&2
    cat "$TMP_DIR/kotlinc.log" >&2
    exit 5
  fi
  "$JAVA_BIN" -jar "$TMP_DIR/digest.jar" "$VECTORS" > "$TMP_DIR/kotlin.out"
else
  if ! "$JAVA_BIN" -cp "$EMBEDDABLE_CP" org.jetbrains.kotlin.cli.jvm.K2JVMCompiler \
      "$KOTLIN_SRC" "$TMP_DIR/DigestRunner.kt" \
      -no-stdlib -cp "$STDLIB_JAR" -d "$TMP_DIR/kotlin-out" >"$TMP_DIR/kotlinc.log" 2>&1; then
    echo "Kotlin 编译失败：" >&2
    cat "$TMP_DIR/kotlinc.log" >&2
    exit 5
  fi
  "$JAVA_BIN" -cp "$TMP_DIR/kotlin-out:$STDLIB_JAR" DigestRunnerKt "$VECTORS" \
    > "$TMP_DIR/kotlin.out"
fi

# ---------------------------------------------------------------- 运行 Dart
(cd "$MOBILE_DIR" && "$DART" run "$DART_RUNNER" "$VECTORS") > "$TMP_DIR/dart.out"

# ---------------------------------------------------------------- 比较
python3 - "$VECTORS" "$TMP_DIR/dart.out" "$TMP_DIR/kotlin.out" <<'PY'
import sys

vec_path, dart_path, kotlin_path = sys.argv[1:4]
labels = [line.split("\t")[0] for line in open(vec_path, encoding="utf-8") if line.strip()]


def load(path):
    result = {}
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        if not line:
            continue
        label, digest = line.split("\t")
        result[label] = digest
    return result


dart = load(dart_path)
kotlin = load(kotlin_path)
errors = []
if list(dart) != labels:
    errors.append("Dart 输出向量集合/顺序与输入不一致")
if list(kotlin) != labels:
    errors.append("Kotlin 输出向量集合/顺序与输入不一致")

hex_chars = set("0123456789abcdef")
for label in labels:
    d, k = dart.get(label), kotlin.get(label)
    if d is None or k is None:
        errors.append(f"{label}: 缺少一侧输出")
        continue
    if len(d) != 64 or any(ch not in hex_chars for ch in d):
        errors.append(f"{label}: Dart 摘要格式非法（应为 64 位小写十六进制）")
    if d != k:
        errors.append(f"{label}: Dart≠Kotlin（Dart={d} Kotlin={k}）")

same_as_plain = [
    "trailing_slash",
    "trailing_slashes",
    "ascii_space",
    "tab_pad",
    "newline_pad",
    "cr_pad",
    "nbsp_pad",
    "ideographic_space",
    "em_space",
    "mixed_whitespace",
]

# 25 个 White_Space 码点 × 4 个位置（URL 前/后、Token 前/后）必须全部存在，
# 且每个都真实跑过 Dart 与 Kotlin，并与基准摘要一致。
WHITESPACE_CODEPOINTS = [
    0x0009, 0x000A, 0x000B, 0x000C, 0x000D,
    0x0020, 0x0085, 0x00A0, 0x1680,
    0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200A,
    0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
]
if len(WHITESPACE_CODEPOINTS) != 25:
    errors.append("内部错误：White_Space 码点数量不是 25")
ws_labels = [
    f"ws_U+{cp:04X}_{pos}"
    for cp in WHITESPACE_CODEPOINTS
    for pos in ("url_before", "url_after", "token_before", "token_after")
]
missing_ws = [
    label for label in ws_labels
    if label not in dart or label not in kotlin
]
if missing_ws:
    errors.append(f"缺少空白向量输出：{missing_ws[:5]}（共 {len(missing_ws)} 个）")
same_as_plain.extend(ws_labels)

for label in same_as_plain:
    if dart.get(label) != dart.get("plain"):
        errors.append(f"{label}: 规范化后应等于 plain 摘要")

must_differ = [
    ("other_url", "plain"),
    ("other_token", "plain"),
    ("collision_Aa", "collision_BB"),
    ("collision_Aa", "plain"),
    ("nul_colon_newline", "plain"),
    ("non_ascii", "plain"),
    ("zero_width_token", "plain"),
    ("zero_width_url", "plain"),
    ("bom_token", "plain"),
    ("inner_space_token", "plain"),
]
for left, right in must_differ:
    if dart.get(left) == dart.get(right):
        errors.append(f"{left} 与 {right} 摘要不应相同（非空白字符不得被误删/碰撞）")

if errors:
    print("FAIL:")
    for item in errors:
        print(" -", item)
    sys.exit(1)

for label in labels:
    print(f"{label}\t{dart[label]}\tDART==KOTLIN")
print(
    f"PASS: {len(labels)} vectors Dart == Kotlin (SHA-256); "
    f"25 White_Space codepoints x 4 positions = {len(ws_labels)} whitespace vectors"
)
PY
