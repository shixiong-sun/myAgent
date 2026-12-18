package com.xiaoxiao.app

import java.security.MessageDigest

/**
 * 推送配置摘要算法版本：必须与 Dart 侧 `push.dart` 的 `pushConfigDigestVersion` 逐字一致。
 */
const val PUSH_CONFIG_DIGEST_VERSION = "xiaoxiao.push.config.sha256.v1"

/**
 * 推送配置摘要：SHA-256 → 64 位小写十六进制（与 Dart 侧 `pushConfigDigest()` 逐字一致）。
 *
 * 输入编码规则（无歧义）：
 *   `<version>\n<urlLen>:<url><tokenLen>:<token>`
 * - `url`：baseUrl 先 trim 再去掉结尾所有 `/`；
 * - `token`：先 trim；
 * - 长度为 UTF-16 码元数（Kotlin `String.length` 与 Dart `String.length` 同义），
 *   长度前缀让字段边界不依赖分隔符，字段内出现 `:`、换行、NUL 也不会歧义；
 * - 整体按 UTF-8 编码后做 SHA-256，输出小写十六进制（64 字符）。
 *
 * 为什么不用 32 位 `String.hashCode()`：太容易碰撞（"Aa" 与 "BB" 同为 2112），
 * 不同 Token 会被误判成「配置没变」而不重建推送服务。
 *
 * 本文件刻意不依赖任何 Android API：除了 Android 构建，也能用 kotlinc 单独编译，
 * 与 Dart 侧做同输入—同输出的跨语言一致性验证。
 */
fun pushConfigDigest(baseUrl: String, token: String): String {
    val url = normalizePushDigestUrl(baseUrl)
    val trimmedToken = token.trim()
    val payload = "$PUSH_CONFIG_DIGEST_VERSION\n" +
        "${url.length}:$url${trimmedToken.length}:$trimmedToken"
    val digest = MessageDigest.getInstance("SHA-256")
        .digest(payload.toByteArray(Charsets.UTF_8))
    return digest.joinToString("") { "%02x".format(it) }
}

internal fun normalizePushDigestUrl(raw: String): String {
    var url = raw.trim()
    while (url.endsWith("/")) {
        url = url.substring(0, url.length - 1)
    }
    return url
}
