/// 后台推送的桥：Dart 只负责开关，真正挂着事件流的是 Android 前台服务。
///
/// 为什么推送放在原生侧：
///   华为 Push Kit 要开发者账号、应用签名与 AGC 绑定，FCM 在国内又收不到。
///   所以走「App 自己的前台服务挂一条 SSE + 本地通知」这条路：
///   不依赖任何厂商通道，只要 App 活着、能连上服务端，通知就到。
///   代价是需要一条常驻通知（Android 对前台服务的硬要求），电池优化也得放行。
///
/// 生命周期怎么管（2026-12 修「温热启动后推送不恢复」）：
///   推送服务可能被系统在后台停掉（Android 15 的 dataSync 时限），而 Flutter 侧
///   温热恢复时不会重跑 `main()`。所以同步入口是「冷启动首帧 + App 每次回到前台」，
///   统一走 [PushCoordinator.reconcile]：先查原生真实状态，服务在跑且配置一致就不重复
///   启动；已经停了才在合法时机（App 在前台）重新拉起；用户关了推送或没配地址就不动。
///
/// 所有方法都吞掉平台异常：在桌面/测试环境里没有这个 Channel，
/// 推送不可用不该让界面崩掉（设置页会显示「后台服务未运行」）。
library;

import 'dart:async';
import 'dart:convert' show utf8;

import 'package:crypto/crypto.dart' show sha256;
import 'package:flutter/foundation.dart' show ValueNotifier;
import 'package:flutter/services.dart';

/// 原生推送服务的真实状态。STARTING / CONNECTED / RECONNECTING 都表示服务活着，
/// 只有 CONNECTED 才代表 SSE 真的连上了（不能拿「启动成功」代替「连接成功」）。
enum PushState { stopped, starting, connected, reconnecting, error }

class PushStatus {
  const PushStatus({
    required this.state,
    this.baseUrl = '',
    this.configDigest = '',
    this.lastError,
  });

  final PushState state;
  final String baseUrl;

  /// 配置摘要：64 位小写十六进制 SHA-256（见 [pushConfigDigest]）。
  final String configDigest;
  final String? lastError;

  /// 服务进程本身还活着（正在连接 / 已连上 / 重连中）。
  bool get serviceRunning =>
      state == PushState.starting ||
      state == PushState.connected ||
      state == PushState.reconnecting;

  /// SSE 是否真的连上了。
  bool get connected => state == PushState.connected;

  static PushStatus parse(Object? raw) {
    if (raw is Map) {
      final stateName = (raw['state'] as String?)?.toLowerCase();
      final state = PushState.values.firstWhere(
        (item) => item.name == stateName,
        orElse: () => PushState.stopped,
      );
      return PushStatus(
        state: state,
        baseUrl: (raw['baseUrl'] as String?) ?? '',
        configDigest: raw['configDigest']?.toString() ?? '',
        lastError: raw['lastError'] as String?,
      );
    }
    // 旧桥只回一个布尔（它原本代表 SSE 已连上）
    return raw == true
        ? const PushStatus(state: PushState.connected)
        : const PushStatus(state: PushState.stopped);
  }
}

/// 配置摘要算法版本（与 Kotlin 侧 `PushDigest.kt` 必须逐字一致）。
const pushConfigDigestVersion = 'xiaoxiao.push.config.sha256.v1';

/// 推送配置摘要：SHA-256 → 64 位小写十六进制。
///
/// 为什么不用 32 位字符串哈希：`String.hashCode()` 太容易碰撞（例如 "Aa" 与 "BB"
/// 同为 2112），不同 Token 可能被误判成「配置没变」而不重启推送服务。
///
/// 输入编码规则（无歧义，与 Kotlin 侧 `pushConfigDigest()` 逐字一致）：
///   `<version>\n<urlLen>:<url><tokenLen>:<token>`
/// - `url`：baseUrl 先 trim 再去掉结尾所有 `/`；
/// - `token`：先 trim；
/// - 长度为 UTF-16 码元数（Dart `String.length` 与 Kotlin `String.length` 同义），
///   长度前缀让字段边界不依赖分隔符，字段内出现 `:`、换行、NUL 也不会歧义；
/// - 整体按 UTF-8 编码后做 SHA-256，输出小写十六进制（64 字符）。
/// 摘要不可逆且本函数不会记录、打印 Token 原文。
String pushConfigDigest(String baseUrl, String token) {
  final url = _normalizeDigestUrl(baseUrl);
  final trimmedToken = token.trim();
  final payload = '$pushConfigDigestVersion\n'
      '${url.length}:$url'
      '${trimmedToken.length}:$trimmedToken';
  return sha256.convert(utf8.encode(payload)).toString();
}

String _normalizeDigestUrl(String raw) {
  var url = raw.trim();
  while (url.endsWith('/')) {
    url = url.substring(0, url.length - 1);
  }
  return url;
}

/// 推送平台能力抽象（真机走 [PushBridgeTransport]，测试注入假实现）。
abstract class PushTransport {
  Future<bool> ensurePermissions();
  Future<bool> start({required String baseUrl, required String token});
  Future<void> stop();
  Future<PushStatus> status();
}

class PushBridgeTransport implements PushTransport {
  const PushBridgeTransport();

  @override
  Future<bool> ensurePermissions() => PushBridge.ensurePermissions();

  @override
  Future<bool> start({required String baseUrl, required String token}) =>
      PushBridge.start(baseUrl: baseUrl, token: token);

  @override
  Future<void> stop() => PushBridge.stop();

  @override
  Future<PushStatus> status() => PushBridge.status();
}

enum PushAction {
  /// 用户关了推送，且服务本来就没跑（或刚被停掉）。
  skippedDisabled,
  /// 没有配置服务端地址。
  skippedUnconfigured,
  /// 服务在跑且配置一致：没有重复启动。
  alreadyRunning,
  /// 没有通知权限：等用户授权后再同步。
  permissionDenied,
  /// 已向系统请求启动（原生会自己进入 STARTING）。
  started,
  /// 请求启动失败（例如系统限制后台启动前台服务）。
  failed,
}

class PushSyncResult {
  const PushSyncResult({required this.action, required this.status, this.error});

  final PushAction action;
  final PushStatus status;
  final String? error;
}

/// 原生推送状态的全局镜像：协调器每次对账后更新，设置页据此实时刷新文案。
final ValueNotifier<PushStatus> pushStatusNotifier =
    ValueNotifier(const PushStatus(state: PushState.stopped));

/// 全局唯一的推送同步协调器：冷启动、回到前台、设置页保存共用同一条队列，
/// 避免两处并发 start 抢出重复 Worker。
final PushCoordinator appPushCoordinator = PushCoordinator(
  onStatus: (status) => pushStatusNotifier.value = status,
);

void _ignorePushStatus(PushStatus _) {}

/// 串行化所有推送同步请求：冷启动、每次回到前台、设置页保存都会走这里。
///
/// 为什么需要排队：连续切前后台可能叠出多次 reconcile，并发时两次都会读到
/// 「服务没跑」然后各 start 一次 → 重复 Worker、重复 SSE。这里保证同一时刻只有
/// 一个同步在跑，后面的排队拿到最新状态后自然变成 alreadyRunning。
class PushCoordinator {
  PushCoordinator({
    PushTransport? transport,
    void Function(String message)? log,
    void Function(PushStatus status)? onStatus,
  })  : _transport = transport ?? const PushBridgeTransport(),
        _log = log ?? ((_) {}),
        _onStatus = onStatus ?? _ignorePushStatus;

  final PushTransport _transport;
  final void Function(String message) _log;
  final void Function(PushStatus status) _onStatus;
  Future<void> _tail = Future<void>.value();

  Future<PushSyncResult> reconcile({
    required bool enabled,
    required String baseUrl,
    required String token,
  }) {
    final completer = Completer<PushSyncResult>();
    _tail = _tail.then((_) async {
      try {
        final result = await _reconcile(
          enabled: enabled,
          baseUrl: baseUrl,
          token: token,
        );
        _onStatus(result.status);
        _log('push sync: ${result.action.name}${result.error == null ? '' : ' (${result.error})'}');
        completer.complete(result);
      } catch (error) {
        _log('push sync threw: $error');
        const stopped = PushStatus(state: PushState.stopped);
        _onStatus(stopped);
        completer.complete(PushSyncResult(
          action: PushAction.failed,
          status: stopped,
          error: '$error',
        ));
      }
    });
    return completer.future;
  }

  Future<PushSyncResult> _reconcile({
    required bool enabled,
    required String baseUrl,
    required String token,
  }) async {
    final normalized = baseUrl.trim();
    final trimmedToken = token.trim();
    if (!enabled) {
      // 用户主动关闭推送：不得自动重新打开；若服务还在跑就顺手停掉，保持开关语义一致。
      final current = await _transport.status();
      if (current.serviceRunning) {
        await _transport.stop();
        return const PushSyncResult(
          action: PushAction.skippedDisabled,
          status: PushStatus(state: PushState.stopped),
        );
      }
      return PushSyncResult(action: PushAction.skippedDisabled, status: current);
    }
    if (normalized.isEmpty || trimmedToken.isEmpty) {
      // 地址或令牌不完整不得启动；但旧服务可能还在按上一份配置跑，必须停掉，
      // 不能因为配置被清空就留着一个连旧服务器/旧令牌的后台连接。
      final current = await _transport.status();
      if (current.serviceRunning) {
        await _transport.stop();
        return const PushSyncResult(
          action: PushAction.skippedUnconfigured,
          status: PushStatus(state: PushState.stopped),
        );
      }
      return PushSyncResult(
        action: PushAction.skippedUnconfigured,
        status: current,
      );
    }

    final current = await _transport.status();
    if (current.serviceRunning &&
        current.baseUrl == normalized &&
        current.configDigest == pushConfigDigest(normalized, trimmedToken)) {
      // 服务仍在运行且配置没变：不重复启动（restart 会断开现有 SSE、多起 Worker）
      return PushSyncResult(action: PushAction.alreadyRunning, status: current);
    }

    final granted = await _transport.ensurePermissions();
    if (!granted) {
      return PushSyncResult(
        action: PushAction.permissionDenied,
        status: await _transport.status(),
      );
    }

    final started = await _transport.start(
      baseUrl: normalized,
      token: trimmedToken,
    );
    final after = await _transport.status();
    if (!started) {
      return PushSyncResult(
        action: PushAction.failed,
        status: after,
        error: after.lastError ?? '推送服务启动失败',
      );
    }
    return PushSyncResult(action: PushAction.started, status: after);
  }
}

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

  /// 服务真实状态（原生侧状态机；旧版原生没有 `status` 时回落到 `isRunning`）。
  static Future<PushStatus> status() async {
    try {
      final raw = await _channel.invokeMethod<Object?>('status');
      return PushStatus.parse(raw);
    } on MissingPluginException {
      return const PushStatus(state: PushState.stopped);
    } on PlatformException {
      return const PushStatus(state: PushState.stopped);
    }
  }

  /// 后台服务当前是否在跑（服务进程活着，不代表 SSE 已经连上）。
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

  /// 按当前配置同步后台服务状态（旧入口：保留给设置页之外的老调用方）。
  static Future<void> sync({
    required bool enabled,
    required String baseUrl,
    required String token,
  }) async {
    if (!enabled) {
      await stop();
      return;
    }
    if (baseUrl.trim().isEmpty) return;
    final granted = await ensurePermissions();
    if (!granted) return;
    await start(baseUrl: baseUrl, token: token);
  }
}
