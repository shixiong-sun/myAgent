/// 推送配置摘要（纯 Dart，不依赖 Flutter，可被 `dart run` 独立执行做跨语言校验）。
///
/// 算法与 Kotlin 侧 `android/.../PushDigest.kt` 必须逐字一致；任何一侧修改编码规则、
/// 版本号或空白字符集合，都必须同步更新另一侧，否则 `scripts/verify_push_digest.sh`
/// 与 CI 的跨语言校验会失败。
library;

import 'dart:convert' show utf8;

import 'package:crypto/crypto.dart' show sha256;

/// 配置摘要算法版本：与 Kotlin 侧 `PUSH_CONFIG_DIGEST_VERSION` 逐字一致。
const pushConfigDigestVersion = 'xiaoxiao.push.config.sha256.v1';

/// 统一的空白字符集合：Unicode `White_Space` 属性（PropList.txt）的全部码点。
///
/// 不使用语言自带的 `trim()`：Dart 的 `trim()` 还会删 U+FEFF（BOM），Kotlin 的
/// `trim()` 基于 `Char.isWhitespace()`，两者对部分 Unicode 字符判断并不相同。
/// 这里显式列出同一组字符，Dart 与 Kotlin 逐字一致，避免摘要因两侧规则差异而不一致。
const Set<int> pushConfigWhitespaceCodePoints = <int>{
  0x0009, // CHARACTER TABULATION
  0x000A, // LINE FEED
  0x000B, // LINE TABULATION
  0x000C, // FORM FEED
  0x000D, // CARRIAGE RETURN
  0x0020, // SPACE
  0x0085, // NEXT LINE (NEL)
  0x00A0, // NO-BREAK SPACE
  0x1680, // OGHAM SPACE MARK
  0x2000, // EN QUAD
  0x2001, // EM QUAD
  0x2002, // EN SPACE
  0x2003, // EM SPACE
  0x2004, // THREE-PER-EM SPACE
  0x2005, // FOUR-PER-EM SPACE
  0x2006, // SIX-PER-EM SPACE
  0x2007, // FIGURE SPACE
  0x2008, // PUNCTUATION SPACE
  0x2009, // THIN SPACE
  0x200A, // HAIR SPACE
  0x2028, // LINE SEPARATOR
  0x2029, // PARAGRAPH SEPARATOR
  0x202F, // NARROW NO-BREAK SPACE
  0x205F, // MEDIUM MATHEMATICAL SPACE
  0x3000, // IDEOGRAPHIC SPACE
};

bool isPushConfigWhitespaceCodeUnit(int codeUnit) =>
    pushConfigWhitespaceCodePoints.contains(codeUnit);

/// 按 [pushConfigWhitespaceCodePoints] 去掉首尾空白（不删除中间与其它字符）。
String trimPushConfigWhitespace(String raw) {
  var start = 0;
  var end = raw.length;
  while (start < end && isPushConfigWhitespaceCodeUnit(raw.codeUnitAt(start))) {
    start++;
  }
  while (end > start && isPushConfigWhitespaceCodeUnit(raw.codeUnitAt(end - 1))) {
    end--;
  }
  return raw.substring(start, end);
}

/// URL 规范化：按统一空白规则去首尾空白，再去掉结尾所有 `/`。
String normalizePushConfigUrl(String raw) {
  var url = trimPushConfigWhitespace(raw);
  while (url.endsWith('/')) {
    url = url.substring(0, url.length - 1);
  }
  return url;
}

/// 推送配置摘要：SHA-256 → 64 位小写十六进制。
///
/// 输入编码规则（无歧义，与 Kotlin 侧 `pushConfigDigest()` 逐字一致）：
///   `<version>\n<urlLen>:<url><tokenLen>:<token>`
/// - `url`：先 trim 并去掉结尾所有 `/`；
/// - `token`：先 trim；
/// - 长度为 UTF-16 码元数（Dart `String.length` 与 Kotlin `String.length` 同义），
///   长度前缀让字段边界不依赖分隔符，字段内出现 `:`、换行、NUL 也不会歧义；
/// - 整体按 UTF-8 编码后做 SHA-256，输出小写十六进制（64 字符）。
/// 摘要不可逆；本函数不会记录、打印 Token 原文。
String pushConfigDigest(String baseUrl, String token) {
  final url = normalizePushConfigUrl(baseUrl);
  final trimmedToken = trimPushConfigWhitespace(token);
  final payload = '$pushConfigDigestVersion\n'
      '${url.length}:$url'
      '${trimmedToken.length}:$trimmedToken';
  return sha256.convert(utf8.encode(payload)).toString();
}
