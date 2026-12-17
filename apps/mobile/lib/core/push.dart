/// 后台推送的桥：Dart 只负责开关，真正挂着事件流的是 Android 前台服务。
///
/// 为什么推送放在原生侧：
///   华为 Push Kit 要开发者账号、应用签名与 AGC 绑定，FCM 在国内又收不到。
///   所以走「App 自己的前台服务挂一条 SSE + 本地通知」这条路：
///   不依赖任何厂商通道，只要 App 活着、能连上服务端，通知就到。
///   代价是需要一条常驻通知（Android 对前台服务的硬要求），电池优化也得放行。
///
/// 所有方法都吞掉平台异常：在桌面/测试环境里没有这个 Channel，
/// 推送不可用不该让界面崩掉（设置页会显示「后台服务未运行」）。
library;

import 'package:flutter/services.dart';

class PushBridge {
  static const _channel = MethodChannel('xiaoxiao/push');

  /// 申请通知权限（Android 13+ 需要运行时授权）。返回是否已授权。
  static Future<bool> ensurePermissions() async {
    try {
      final granted = await _channel.invokeMethod<bool>('ensurePermissions');
      return granted ?? false;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  /// 起后台服务：带上服务端地址与令牌（服务自己连 `/api/events`）。
  static Future<bool> start({
    required String baseUrl,
    required String token,
  }) async {
    try {
      final started = await _channel.invokeMethod<bool>('start', {
        'baseUrl': baseUrl,
        'token': token,
      });
      return started ?? false;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  /// 停后台服务（关推送 / 改地址时先停再起）。
  static Future<void> stop() async {
    try {
      await _channel.invokeMethod('stop');
    } on PlatformException {
      // 忽略：本来就没跑
    } on MissingPluginException {
      // 忽略：非 Android 平台
    }
  }

  /// 后台服务当前是否在跑（设置页用来显示真实状态）。
  static Future<bool> isRunning() async {
    try {
      final running = await _channel.invokeMethod<bool>('isRunning');
      return running ?? false;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  /// 按当前配置同步后台服务状态。
  static Future<void> sync({
    required bool enabled,
    required String baseUrl,
    required String token,
  }) async {
    if (!enabled) {
      await stop();
      return;
    }
    if (baseUrl.isEmpty) return;
    final granted = await ensurePermissions();
    if (!granted) return;
    await start(baseUrl: baseUrl, token: token);
  }
}
