package com.xiaoxiao.app

import java.security.MessageDigest

/**
 * 推送配置摘要算法版本：必须与 Dart 侧 `push_digest.dart` 的 `pushConfigDigestVersion` 逐字一致。
 */
const val PUSH_CONFIG_DIGEST_VERSION = "xiaoxiao.push.config.sha256.v1"

/**
 * 统一的空白字符集合：Unicode `White_Space` 属性（PropList.txt）的全部码点。
 *
 * 不使用 Kotlin 的 `trim()`：它基于 `Char.isWhitespace()`，与 Dart `trim()`（还会删
 * U+FEFF BOM）对部分 Unicode 字符判断不一致。这里显式列出同一组字符，与 Dart 侧
 * `pushConfigWhitespaceCodePoints` 逐字一致。
 */
private val PUSH_CONFIG_WHITESPACE: Set<Int> = setOf(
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
)

fun isPushConfigWhitespace(ch: Char): Boolean = PUSH_CONFIG_WHITESPACE.contains(ch.code)

/** 按 [PUSH_CONFIG_WHITESPACE] 去掉首尾空白（不删除中间与其它字符）。 */
fun trimPushConfigWhitespace(raw: String): String {
    var start = 0
    var end = raw.length
    while (start < end && isPushConfigWhitespace(raw[start])) start++
    while (end > start && isPushConfigWhitespace(raw[end - 1])) end--
    return raw.substring(start, end)
}

/** URL 规范化：按统一空白规则去首尾空白，再去掉结尾所有 `/`。 */
fun normalizePushDigestUrl(raw: String): String {
    var url = trimPushConfigWhitespace(raw)
    while (url.endsWith("/")) {
        url = url.substring(0, url.length - 1)
    }
    return url
}

/** Token 规范化：按统一空白规则去首尾空白。 */
fun normalizePushDigestToken(raw: String): String = trimPushConfigWhitespace(raw)

/**
 * 推送配置摘要：SHA-256 → 64 位小写十六进制（与 Dart 侧 `pushConfigDigest()` 逐字一致）。
 *
 * 输入编码规则（无歧义）：
 *   `<version>\n<urlLen>:<url><tokenLen>:<token>`
 * - `url`：先按统一空白规则 trim 再去掉结尾所有 `/`；
 * - `token`：先按统一空白规则 trim；
 * - 长度为 UTF-16 码元数（Kotlin `String.length` 与 Dart `String.length` 同义），
 *   长度前缀让字段边界不依赖分隔符，字段内出现 `:`、换行、NUL 也不会歧义；
 * - 整体按 UTF-8 编码后做 SHA-256，输出小写十六进制（64 字符）。
 *
 * 为什么不用 32 位 `String.hashCode()`：太容易碰撞（"Aa" 与 "BB" 同为 2112），
 * 不同 Token 会被误判成「配置没变」而不重建推送服务。
 *
 * 本文件刻意不依赖任何 Android API：除了 Android 构建，也能被
 * `scripts/verify_push_digest.sh` 单独编译，与 Dart 侧做跨语言一致性校验。
 */
fun pushConfigDigest(baseUrl: String, token: String): String {
    val url = normalizePushDigestUrl(baseUrl)
    val trimmedToken = normalizePushDigestToken(token)
    val payload = "$PUSH_CONFIG_DIGEST_VERSION\n" +
        "${url.length}:$url${trimmedToken.length}:$trimmedToken"
    val digest = MessageDigest.getInstance("SHA-256")
        .digest(payload.toByteArray(Charsets.UTF_8))
    return digest.joinToString("") { "%02x".format(it) }
}
