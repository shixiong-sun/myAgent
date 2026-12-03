/// 本地配置：服务端地址 + 令牌 + 推送开关。
///
/// 为什么不做「自动发现」：手机和 Mac 在同一 Wi-Fi 时，最省事的方案是
/// 启动服务时打印局域网地址（`xiaoxiao serve --lan`），人肉贴进 App 一次。
/// 自动发现要 mDNS/广播，路由器一开 AP 隔离就废，投入产出比不划算。
library;

import 'package:shared_preferences/shared_preferences.dart';

/// App 自身版本：必须和 pubspec.yaml 的 `version: x.y.z+N` 手动对齐。
/// 之所以不引 package_info_plus：这里只需要比大小，多一个依赖不划算。
const appVersionName = '1.0.0';
const appVersionCode = 2;

class AppSettings {
  AppSettings._();

  /// 全局单例：页面里直接 `settings.baseUrl`，不用层层传。
  static final AppSettings instance = AppSettings._();

  static const _keyBase = 'server_base_url';
  static const _keyToken = 'api_token';
  static const _keyPush = 'push_enabled';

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
    token = prefs.getString(_keyToken) ?? '';
    pushEnabled = prefs.getBool(_keyPush) ?? true;
  }

  Future<void> save({
    String? baseUrl,
    String? token,
    bool? pushEnabled,
  }) async {
    if (baseUrl != null) this.baseUrl = normalizeBaseUrl(baseUrl);
    if (token != null) this.token = token.trim();
    if (pushEnabled != null) this.pushEnabled = pushEnabled;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyBase, this.baseUrl);
    await prefs.setString(_keyToken, this.token);
    await prefs.setBool(_keyPush, this.pushEnabled);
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
