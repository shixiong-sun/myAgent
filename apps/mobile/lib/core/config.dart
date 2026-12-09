/// 本地配置：服务端地址 + 令牌 + 推送开关。
///
/// 为什么不做「自动发现」：手机和 Mac 在同一 Wi-Fi 时，最省事的方案是
/// 启动服务时打印局域网地址（`xiaoxiao serve --lan`），人肉贴进 App 一次。
/// 自动发现要 mDNS/广播，路由器一开 AP 隔离就废，投入产出比不划算。
///
/// 令牌为什么单独存：SharedPreferences 在 Android 上是明文 XML，
/// 拿到设备（或 root / 备份导出）就能直接读到 X-API-Token。
/// 而令牌能指挥整台 Mac，不能明文躺着。
library;

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// App 自身版本：必须和 pubspec.yaml 的 `version: x.y.z+N` 手动对齐。
/// 之所以不引 package_info_plus：这里只需要比大小，多一个依赖不划算。
/// 忘了对齐会怎样：`app_latest` 的版本比较失效，更新提示不再出现。
/// 现在由 `test/version_sync_test.dart` 锁住一致性，改漏了测试会红。
const appVersionName = '1.0.0';
const appVersionCode = 3;

class AppSettings {
  AppSettings._();

  /// 全局单例：页面里直接 `settings.baseUrl`，不用层层传。
  static final AppSettings instance = AppSettings._();

  static const _keyBase = 'server_base_url';
  static const _keyPush = 'push_enabled';

  /// 旧版明文令牌的 key。只作为「迁移来源」存在，读到就抹掉。
  static const _keyTokenLegacy = 'api_token';

  /// 加密存储里的 key。
  static const _keyTokenVault = 'api_token_vault';

  // 11.x 起 Android 默认就走系统级加密存储，不再需要
  // `AndroidOptions(encryptedSharedPreferences: true)` 这个开关（那个参数已移除）。
  static const _vault = FlutterSecureStorage();

  /// 服务端地址，例如 `http://192.168.1.8:8765`（不带结尾斜杠）。
  String baseUrl = '';

  /// API 令牌，放在 `X-API-Token` 头里。
  String token = '';

  /// 是否让后台服务挂着事件流收推送（关掉就不起前台服务）。
  bool pushEnabled = true;

  bool get configured => baseUrl.trim().isNotEmpty;

  Future<void> load() async {
    final prefs = await SharedPreferences.getInstance();
    baseUrl = prefs.getString(_keyBase) ?? '';
    pushEnabled = prefs.getBool(_keyPush) ?? true;

    // 令牌优先从加密存储读；读不到再回落到旧版明文位置并当场迁移。
    final vaulted = await _readTokenVault();
    if (vaulted != null && vaulted.isNotEmpty) {
      token = vaulted;
    } else {
      final legacy = prefs.getString(_keyTokenLegacy) ?? '';
      token = legacy;
      if (legacy.isNotEmpty) await _writeToken(legacy);
    }
  }

  Future<void> save({
    String? baseUrl,
    String? token,
    bool? pushEnabled,
  }) async {
    if (baseUrl != null) this.baseUrl = normalizeBaseUrl(baseUrl);
    if (token != null) {
      this.token = token.trim();
      await _writeToken(this.token);
    }
    if (pushEnabled != null) this.pushEnabled = pushEnabled;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyBase, this.baseUrl);
    await prefs.setBool(_keyPush, this.pushEnabled);
  }

  /// 读加密存储。平台通道不可用时（单元测试、极老系统）返回 null，
  /// 由调用方回落到明文路径 —— 加密不可得时功能优先，不能因此崩掉。
  static Future<String?> _readTokenVault() async {
    try {
      return await _vault.read(key: _keyTokenVault);
    } catch (_) {
      return null;
    }
  }

  /// 写令牌：先加密存储，成功后立刻清掉明文副本。
  /// 加密存储不可用时退回 SharedPreferences（接受这个降级，保证「能存住」）。
  static Future<void> _writeToken(String value) async {
    final prefs = await SharedPreferences.getInstance();
    try {
      await _vault.write(key: _keyTokenVault, value: value);
      await prefs.remove(_keyTokenLegacy);
    } catch (_) {
      await prefs.setString(_keyTokenLegacy, value);
    }
  }

  /// 清空令牌（设置页用）。
  Future<void> clearToken() async {
    token = '';
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove(_keyTokenLegacy);
    try {
      await _vault.delete(key: _keyTokenVault);
    } catch (_) {
      // 本来就没有，忽略
    }
  }

  /// 去掉结尾斜杠并补协议：用户常直接粘 `192.168.1.8:8765`。
  static String normalizeBaseUrl(String raw) {
    var value = raw.trim();
    if (value.isEmpty) return '';
    if (!value.startsWith('http://') && !value.startsWith('https://')) {
      value = 'http://$value';
    }
    while (value.endsWith('/')) {
      value = value.substring(0, value.length - 1);
    }
    return value;
  }
}

/// 内网 / 回环地址：这些地址上的明文 HTTP 是产品设计允许的（同一 Wi-Fi 直连自己的 Mac）。
///
/// 只认字面量，不做 DNS 解析 —— 判错方向必须是「当成公网并提示」，
/// 宁可多提示一句，也不能把一个公网地址放过去。
bool isPrivateHost(String host) {
  final value = host.toLowerCase();
  if (value == 'localhost' || value == '::1' || value == '[::1]') return true;
  if (value.endsWith('.local')) return true; // mDNS
  final parts = value.split('.');
  if (parts.length != 4) return false;
  final octets = parts.map(int.tryParse).toList();
  if (octets.any((item) => item == null || item < 0 || item > 255)) return false;
  final a = octets[0]!;
  final b = octets[1]!;
  if (a == 127) return true; // 回环 127/8
  if (a == 10) return true; // 10/8
  if (a == 192 && b == 168) return true; // 192.168/16
  if (a == 172 && b >= 16 && b <= 31) return true; // 172.16/12
  if (a == 169 && b == 254) return true; // 链路本地
  return false;
}

/// 明文 HTTP + 非内网地址 → 返回要显示给用户的中文风险提示；安全则返回 null。
///
/// 为什么要在 App 里判：AndroidManifest 的 `usesCleartextTraffic="true"` 是局域网
/// 直连（http://192.168.x.x:8765）必须开的能力，关不掉。但同一份配置也允许用户
/// 填一个公网 http 地址 —— 那时 `X-API-Token` 会在不可信网络里明文传输。
/// 所以分两档：
///   - 内网 / 回环：允许，不提示（这是正常用法）；
///   - 公网明文：提示改 HTTPS 或先连 VPN（令牌能指挥整台 Mac，不能裸奔）。
String? cleartextWarning(String baseUrl) {
  final value = AppSettings.normalizeBaseUrl(baseUrl);
  if (value.isEmpty) return null;
  final uri = Uri.tryParse(value);
  if (uri == null || uri.scheme != 'http' || uri.host.isEmpty) return null;
  if (isPrivateHost(uri.host)) return null;
  return '这是公网地址（${uri.host}）的明文 HTTP：令牌会以明文在网络上传输。'
      '请改用 HTTPS 地址，或先连 VPN 再访问。';
}
