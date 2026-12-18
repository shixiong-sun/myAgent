/// 推送生命周期单测：温热恢复、不重复启动、尊重开关与配置。
///
/// 这组用例钉的是 2026-12 的真实现场：Android 15 在后台超时停掉前台服务后，
/// 用户温热打开 App 推送没有恢复（Flutter 只在冷启动跑过一次 sync）。
library;

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:xiaoxiao/app/theme.dart';
import 'package:xiaoxiao/core/api.dart';
import 'package:xiaoxiao/core/config.dart';
import 'package:xiaoxiao/core/push.dart';
import 'package:xiaoxiao/features/settings_page.dart';
import 'package:xiaoxiao/main.dart';

class FakePushTransport implements PushTransport {
  PushState state = PushState.stopped;
  String baseUrl = '';
  String configDigest = '';
  String? lastError;
  bool permissionGranted = true;
  bool failStart = false;
  Duration startDelay = Duration.zero;

  int ensureCalls = 0;
  int startCalls = 0;
  int stopCalls = 0;
  int statusCalls = 0;

  bool get _live =>
      state == PushState.starting ||
      state == PushState.connected ||
      state == PushState.reconnecting;

  @override
  Future<bool> ensurePermissions() async {
    ensureCalls++;
    return permissionGranted;
  }

  @override
  Future<bool> start({required String baseUrl, required String token}) async {
    startCalls++;
    if (startDelay != Duration.zero) {
      await Future<void>.delayed(startDelay);
    }
    if (failStart) {
      state = PushState.error;
      lastError = '系统不允许启动后台服务：ForegroundServiceStartNotAllowedException';
      return false;
    }
    // 模拟原生：同一配置已在跑就不重建 Worker
    final digest = pushConfigDigest(baseUrl, token);
    if (_live && this.baseUrl == baseUrl && configDigest == digest) {
      return true;
    }
    this.baseUrl = baseUrl;
    configDigest = digest;
    state = PushState.starting;
    lastError = null;
    return true;
  }

  @override
  Future<void> stop() async {
    stopCalls++;
    state = PushState.stopped;
    lastError = null;
  }

  @override
  Future<PushStatus> status() async {
    statusCalls++;
    return PushStatus(
      state: state,
      baseUrl: baseUrl,
      configDigest: configDigest,
      lastError: lastError,
    );
  }

  /// 模拟 Android 15 超时：服务被系统停掉、Worker 释放。
  void simulateTimeout() {
    state = PushState.stopped;
    lastError = '系统超时停止（前台服务时限）';
  }

  /// 模拟 SSE 已连上。
  void simulateConnected() {
    state = PushState.connected;
    lastError = null;
  }
}

void main() {
  const base = 'http://192.168.1.8:8765';
  const token = 'secret-token';

  // 旧实现用的 32 位 Java/Dart String.hashCode()：演示碰撞
  int legacyJavaHash(String value) {
    var hash = 0;
    for (final unit in value.codeUnits) {
      hash = (hash * 31 + unit) & 0xFFFFFFFF;
    }
    if (hash >= 0x80000000) hash -= 0x100000000;
    return hash;
  }

  group('配置摘要（SHA-256）', () {
    test('输出格式为 64 位小写十六进制', () {
      final digest = pushConfigDigest(base, token);
      expect(RegExp(r'^[0-9a-f]{64}$').hasMatch(digest), isTrue, reason: digest);
    });

    test('相同地址、相同 Token：摘要相同（含已知跨语言向量）', () {
      expect(pushConfigDigest(base, token),
          pushConfigDigest(base, token));
      // 该向量已由 Kotlin 侧 PushDigest.kt 实际编译运行得到同样结果
      expect(pushConfigDigest(base, token),
          'a8f65b732ca41953c3edd9b24a52543dc7a243d54b97f64e2ddeadb376ec628b');
    });

    test('相同地址、不同 Token：摘要不同', () {
      expect(pushConfigDigest(base, token),
          isNot(pushConfigDigest(base, 'other-token')));
    });

    test('不同地址、相同 Token：摘要不同', () {
      expect(pushConfigDigest(base, token),
          isNot(pushConfigDigest('http://192.168.1.8:8766', token)));
      expect(pushConfigDigest('http://192.168.1.8:8766', token),
          '146ffe69610e7c261dbcce6eab4e3520cfe46844f173b4a78a65cee6e97642b9');
    });

    test('Token/地址前后空白与地址结尾斜杠：规范化后摘要一致', () {
      expect(pushConfigDigest('  $base/  ', '  $token  '),
          pushConfigDigest(base, token));
    });

    test('32 位哈希碰撞输入 Aa / BB：旧哈希相同，新 SHA-256 摘要不同', () {
      // 旧实现：'Aa' 与 'BB' 的 32 位 hashCode 都是 2112（碰撞）
      expect(legacyJavaHash('Aa'), 2112);
      expect(legacyJavaHash('BB'), 2112);
      final digestAa = pushConfigDigest(base, 'Aa');
      final digestBB = pushConfigDigest(base, 'BB');
      expect(digestAa, isNot(digestBB));
      // 与 Kotlin 侧实际输出一致
      expect(digestAa, '5398c259e11e499ae2298453e9466322c4c73b4e99a2f6fa6c1109c5d7cbec12');
      expect(digestBB, '158acc4f40462165d4da7e4ae69075418bdead87e0bfbbf290722a8bb45a4fa4');
    });

    test('Dart 与 Kotlin 对相同输入得到相同 SHA-256 结果', () {
      // 这些常量来自用 kotlinc 单独编译并运行 PushDigest.kt（真实 Kotlin 源码）的输出，
      // 日志见 ~/.hermes/cache/scratch/pr4/kotlin_verify/result.log
      expect(pushConfigDigest('http://192.168.1.8:8765', 'secret-token'),
          'a8f65b732ca41953c3edd9b24a52543dc7a243d54b97f64e2ddeadb376ec628b');
      expect(pushConfigDigest('http://192.168.1.8:8765', 'Aa'),
          '5398c259e11e499ae2298453e9466322c4c73b4e99a2f6fa6c1109c5d7cbec12');
      expect(pushConfigDigest('http://192.168.1.8:8765', 'BB'),
          '158acc4f40462165d4da7e4ae69075418bdead87e0bfbbf290722a8bb45a4fa4');
      expect(pushConfigDigest('http://192.168.1.8:8766', 'secret-token'),
          '146ffe69610e7c261dbcce6eab4e3520cfe46844f173b4a78a65cee6e97642b9');
    });
  });

  group('配置摘要空白规范化（Unicode White_Space）', () {
    const whitespaceChars = <String>[
      ' ',
      '\t',
      '\n',
      '\r',
      '\u000B',
      '\u000C',
      '\u0085',
      '\u00A0',
      '\u1680',
      '\u2000',
      '\u2001',
      '\u2002',
      '\u2003',
      '\u2004',
      '\u2005',
      '\u2006',
      '\u2007',
      '\u2008',
      '\u2009',
      '\u200A',
      '\u2028',
      '\u2029',
      '\u202F',
      '\u205F',
      '\u3000',
    ];

    test('空白集合与 Unicode White_Space 一致（25 个码点）', () {
      expect(pushConfigWhitespaceCodePoints.length, whitespaceChars.length);
      for (final ch in whitespaceChars) {
        final code = ch.codeUnitAt(0);
        expect(pushConfigWhitespaceCodePoints.contains(code), isTrue,
            reason: '缺少 U+${code.toRadixString(16)}');
        expect(isPushConfigWhitespaceCodeUnit(code), isTrue);
      }
    });

    test('各类空白位于 URL/Token 前后：规范化后摘要一致', () {
      final baseline = pushConfigDigest(base, token);
      for (final ws in whitespaceChars) {
        final label =
            'U+${ws.codeUnitAt(0).toRadixString(16).toUpperCase().padLeft(4, '0')}';
        expect(pushConfigDigest('$ws$base$ws', '$ws$token$ws'), baseline,
            reason: 'URL/Token 两侧 $label');
        expect(pushConfigDigest('$ws$base', '$ws$token'), baseline,
            reason: '前置 $label');
        expect(pushConfigDigest('$base$ws', '$token$ws'), baseline,
            reason: '后置 $label');
      }
    });

    test('关键空白逐个覆盖：空格 / Tab / 换行 / 回车 / NBSP / U+3000 / U+2003', () {
      final baseline = pushConfigDigest(base, token);
      for (final ws in [
        ' ',
        '\t',
        '\n',
        '\r',
        '\u00A0',
        '\u3000',
        '\u2003',
      ]) {
        expect(pushConfigDigest('$ws$base', token), baseline);
        expect(pushConfigDigest('$base$ws', token), baseline);
        expect(pushConfigDigest(base, '$ws$token'), baseline);
        expect(pushConfigDigest(base, '$token$ws'), baseline);
      }
    });

    test('非空白字符不会被误删（零宽空格 / BOM / 内部空格 / 非 ASCII）', () {
      expect(trimPushConfigWhitespace(' \u200Bsecret-token\u00A0'),
          '\u200Bsecret-token');
      expect(trimPushConfigWhitespace('\u3000a b\u2003'), 'a b');
      // U+FEFF BOM 不属于 White_Space：不能被 Dart 默认 trim() 的旧行为吃掉
      expect(trimPushConfigWhitespace('\uFEFF$token'), '\uFEFF$token');
      expect(isPushConfigWhitespaceCodeUnit(0xFEFF), isFalse);
      final baseline = pushConfigDigest(base, token);
      expect(pushConfigDigest(base, '\u200B$token'), isNot(baseline));
      expect(pushConfigDigest(base, '\uFEFF$token'), isNot(baseline));
      expect(pushConfigDigest(base, 'sec ret token'), isNot(baseline));
      expect(pushConfigDigest('https://例子.测试:8443', token), isNot(baseline));
    });

    test('URL 去空白后仍移除结尾所有斜杠', () {
      expect(normalizePushConfigUrl(' \u3000$base///\t\u00A0'), base);
      expect(pushConfigDigest(' $base// ', '  $token  '),
          pushConfigDigest(base, token));
    });

    test('包含冒号、换行、NUL 的输入不产生歧义且不被截断', () {
      final digest = pushConfigDigest('$base/a:b\nc\u0000d', 'to:ken\nline\u0000end');
      expect(digest,
          pushConfigDigest('$base/a:b\nc\u0000d', 'to:ken\nline\u0000end'));
      expect(digest,
          isNot(pushConfigDigest('$base/a:b\nc\u0000d', 'to:ken\nline\u0000enX')));
    });
  });

  group('PushCoordinator', () {
    test('冷启动：已配置且开启推送，服务未跑时启动一次', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      final result = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      );
      expect(result.action, PushAction.started);
      expect(fake.startCalls, 1);
      expect(fake.state, PushState.starting);
      expect(fake.baseUrl, base);
    });

    test('系统超时停掉服务后，回到前台重新同步会拉起服务', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);

      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();
      expect(fake.startCalls, 1);

      // Android 15 后台超时
      fake.simulateTimeout();
      expect((await fake.status()).serviceRunning, isFalse);

      // 温热打开 App：重新对账，服务被重新拉起
      final resumed = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      );
      expect(resumed.action, PushAction.started);
      expect(fake.startCalls, 2);
      expect(fake.state, isNot(PushState.stopped));
    });

    test('服务仍在运行且配置一致：不重复启动（不重复建 Worker）', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);

      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();

      for (var i = 0; i < 3; i++) {
        final again = await coordinator.reconcile(
          enabled: true,
          baseUrl: base,
          token: token,
        );
        expect(again.action, PushAction.alreadyRunning);
      }
      expect(fake.startCalls, 1);
      expect((await fake.status()).state, PushState.connected);
    });

    test('连续切前后台并发同步：只启动一次', () async {
      final fake = FakePushTransport()..startDelay = const Duration(milliseconds: 30);
      final coordinator = PushCoordinator(transport: fake);

      final results = await Future.wait([
        coordinator.reconcile(enabled: true, baseUrl: base, token: token),
        coordinator.reconcile(enabled: true, baseUrl: base, token: token),
        coordinator.reconcile(enabled: true, baseUrl: base, token: token),
      ]);

      expect(fake.startCalls, 1);
      expect(results.first.action, PushAction.started);
      expect(results.skip(1).map((r) => r.action), everyElement(PushAction.alreadyRunning));
    });

    test('用户关闭推送：不自动启动；残留服务会被停掉', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);

      final first = await coordinator.reconcile(
        enabled: false,
        baseUrl: base,
        token: token,
      );
      expect(first.action, PushAction.skippedDisabled);
      expect(fake.startCalls, 0);
      expect(fake.ensureCalls, 0);
      expect(fake.stopCalls, 0);

      // 假设服务还在跑（例如旧版本遗留），关开关后同步必须把它停掉
      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();
      final second = await coordinator.reconcile(
        enabled: false,
        baseUrl: base,
        token: token,
      );
      expect(second.action, PushAction.skippedDisabled);
      expect(fake.stopCalls, 1);
      expect(fake.state, PushState.stopped);

      // 之后回到前台也不会重新打开
      final third = await coordinator.reconcile(
        enabled: false,
        baseUrl: base,
        token: token,
      );
      expect(third.action, PushAction.skippedDisabled);
      expect(fake.startCalls, 1);
    });

    test('没有配置地址：不启动也不申请权限', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      final result = await coordinator.reconcile(
        enabled: true,
        baseUrl: '   ',
        token: token,
      );
      expect(result.action, PushAction.skippedUnconfigured);
      expect(fake.startCalls, 0);
      expect(fake.ensureCalls, 0);
      expect(fake.state, PushState.stopped);
    });

    test('空 Token：不启动服务，也不申请权限', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      final result = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: '   ',
      );
      expect(result.action, PushAction.skippedUnconfigured);
      expect(fake.startCalls, 0);
      expect(fake.ensureCalls, 0);
      expect(fake.state, PushState.stopped);
    });

    test('清空地址或 Token：正在运行的旧服务必须被停掉', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();

      final clearedUrl = await coordinator.reconcile(
        enabled: true,
        baseUrl: '   ',
        token: token,
      );
      expect(clearedUrl.action, PushAction.skippedUnconfigured);
      expect(fake.stopCalls, 1);
      expect(fake.state, PushState.stopped);
      expect(fake.startCalls, 1);

      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();
      final clearedToken = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: '',
      );
      expect(clearedToken.action, PushAction.skippedUnconfigured);
      expect(fake.stopCalls, 2);
      expect(fake.state, PushState.stopped);
      expect(fake.startCalls, 2);
    });

    test('温热恢复不绕过推送开关：开关关闭后服务被停也不重新启动', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();

      final disabled = await coordinator.reconcile(
        enabled: false,
        baseUrl: base,
        token: token,
      );
      expect(disabled.action, PushAction.skippedDisabled);
      expect(fake.stopCalls, 1);

      // 模拟后台超时停掉服务后温热恢复：开关仍关着，不得拉起
      fake.simulateTimeout();
      final resumed = await coordinator.reconcile(
        enabled: false,
        baseUrl: base,
        token: token,
      );
      expect(resumed.action, PushAction.skippedDisabled);
      expect(fake.startCalls, 1);
      expect(fake.state, PushState.stopped);
    });

    test('Token 前后空白会被忽略，不因空白触发重复启动', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();

      final same = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: ' $token ',
      );
      expect(same.action, PushAction.alreadyRunning);
      expect(fake.startCalls, 1);

      // Unicode 空白（NBSP / 全角空格）与 URL 尾斜杠同样不触发重启
      final unicode = await coordinator.reconcile(
        enabled: true,
        baseUrl: '\u3000$base/\u00A0',
        token: '\u2003$token\u3000',
      );
      expect(unicode.action, PushAction.alreadyRunning);
      expect(fake.startCalls, 1);
    });

    test('没有通知权限：不启动服务，等授权后再同步', () async {
      final fake = FakePushTransport()..permissionGranted = false;
      final coordinator = PushCoordinator(transport: fake);
      final denied = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      );
      expect(denied.action, PushAction.permissionDenied);
      expect(fake.startCalls, 0);

      fake.permissionGranted = true;
      final granted = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      );
      expect(granted.action, PushAction.started);
      expect(fake.startCalls, 1);
    });

    test('启动被系统拒绝：记录原因，下一次合法时机可重试', () async {
      final fake = FakePushTransport()..failStart = true;
      final coordinator = PushCoordinator(transport: fake);
      final failed = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      );
      expect(failed.action, PushAction.failed);
      expect(failed.error, contains('系统不允许启动后台服务'));
      expect(failed.status.state, PushState.error);

      fake.failStart = false;
      final retried = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      );
      expect(retried.action, PushAction.started);
      expect(fake.startCalls, 2);
    });

    test('配置变更（地址或令牌变了）：即使服务在跑也重建', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();

      final sameUrl = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: 'rotated-token',
      );
      expect(sameUrl.action, isNot(PushAction.alreadyRunning));
      expect(sameUrl.action, PushAction.started);
      expect(fake.startCalls, 2);

      final newUrl = await coordinator.reconcile(
        enabled: true,
        baseUrl: 'https://example.com',
        token: 'rotated-token',
      );
      expect(newUrl.action, isNot(PushAction.alreadyRunning));
      expect(newUrl.action, PushAction.started);
      expect(fake.startCalls, 3);
      expect(fake.baseUrl, 'https://example.com');
    });

    test('旧 Token 切换到新 Token：不得返回 alreadyRunning，触发配置更新', () async {
      final fake = FakePushTransport();
      final coordinator = PushCoordinator(transport: fake);
      await coordinator.reconcile(enabled: true, baseUrl: base, token: token);
      fake.simulateConnected();
      expect((await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: token,
      )).action, PushAction.alreadyRunning);

      final switched = await coordinator.reconcile(
        enabled: true,
        baseUrl: base,
        token: 'new-token-after-rotation',
      );
      expect(switched.action, isNot(PushAction.alreadyRunning));
      expect(switched.action, PushAction.started);
      expect(fake.startCalls, 2);
      expect(fake.configDigest,
          pushConfigDigest(base, 'new-token-after-rotation'));
    });
  });

  group('App 回到前台触发推送同步', () {
    const channel = MethodChannel('xiaoxiao/push');
    late List<String> calls;
    late bool serviceRunning;
    late int startCount;
    var apiInitialized = false;

    setUp(() {
      calls = <String>[];
      serviceRunning = false;
      startCount = 0;
      SharedPreferences.setMockInitialValues({});
      AppSettings.instance
        ..baseUrl = base
        ..token = token
        ..pushEnabled = true;
      if (!apiInitialized) {
        api = Api(AppSettings.instance);
        apiInitialized = true;
      }
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, (call) async {
        calls.add(call.method);
        switch (call.method) {
          case 'ensurePermissions':
            return true;
          case 'status':
            return {
              'state': serviceRunning ? 'CONNECTED' : 'STOPPED',
              'running': serviceRunning,
              'connected': serviceRunning,
              'baseUrl': serviceRunning ? base : '',
              'configDigest': serviceRunning ? pushConfigDigest(base, token) : '',
              'lastError': null,
            };
          case 'start':
            startCount++;
            serviceRunning = true;
            return true;
          case 'stop':
            serviceRunning = false;
            return true;
          case 'isRunning':
            return serviceRunning;
        }
        return null;
      });
    });

    tearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, null);
      pushStatusNotifier.value = const PushStatus(state: PushState.stopped);
    });

    testWidgets('设置页区分「服务在跑」与「SSE 已连上」，失败时显示原因', (tester) async {
      await tester.pumpWidget(MaterialApp(
        theme: buildTheme(),
        home: const SettingsPage(onboarding: true),
      ));
      await tester.pump();
      expect(find.textContaining('未运行'), findsOneWidget);

      pushStatusNotifier.value = const PushStatus(state: PushState.starting);
      await tester.pump();
      expect(find.text('正在连接事件流…'), findsOneWidget);

      pushStatusNotifier.value = const PushStatus(state: PushState.reconnecting);
      await tester.pump();
      expect(find.textContaining('重连中'), findsOneWidget);

      pushStatusNotifier.value = const PushStatus(state: PushState.connected);
      await tester.pump();
      expect(find.textContaining('已连上事件流'), findsOneWidget);

      pushStatusNotifier.value = const PushStatus(
        state: PushState.error,
        lastError: '令牌不对（HTTP 401）',
      );
      await tester.pump();
      expect(find.textContaining('令牌不对（HTTP 401）'), findsOneWidget);
    });

    // 生命周期必须按合法顺序迁移：resumed → inactive → hidden → paused，
    // 回来时 paused → hidden → inactive → resumed（框架里有断言）。
    Future<void> goBackground(WidgetTester tester) async {
      for (final state in const [
        AppLifecycleState.inactive,
        AppLifecycleState.hidden,
        AppLifecycleState.paused,
      ]) {
        tester.binding.handleAppLifecycleStateChanged(state);
      }
      await tester.pump(const Duration(milliseconds: 50));
    }

    Future<void> goForeground(WidgetTester tester) async {
      for (final state in const [
        AppLifecycleState.hidden,
        AppLifecycleState.inactive,
        AppLifecycleState.resumed,
      ]) {
        tester.binding.handleAppLifecycleStateChanged(state);
      }
      await tester.pump(const Duration(milliseconds: 100));
      await tester.pump(const Duration(milliseconds: 100));
    }

    testWidgets('冷启动后服务被系统停掉，温热恢复（resumed）会自动重新拉起', (tester) async {
      await tester.pumpWidget(const XiaoxiaoApp());
      await tester.pump(const Duration(milliseconds: 50));
      expect(startCount, 0, reason: '只 pump 界面时还没有触发首帧同步');

      // 第一次回到前台：服务没跑 → 启动
      await goForeground(tester);
      expect(startCount, 1);
      expect(calls, contains('status'));
      expect(calls, contains('start'));

      // 再切一次前后台：服务还在跑且配置一致 → 不重复 start
      await goBackground(tester);
      await goForeground(tester);
      expect(startCount, 1);

      // 模拟 Android 15 后台超时停掉服务，再温热回到前台 → 自动恢复
      serviceRunning = false;
      await goBackground(tester);
      await goForeground(tester);
      expect(startCount, 2);

      // 放后台（inactive/hidden/paused）不触发任何同步
      final before = calls.length;
      await goBackground(tester);
      expect(calls.length, before);
    });
  });

  group('PushBridge.sync 旧入口规范化', () {
    const channel = MethodChannel('xiaoxiao/push');
    late List<MethodCall> calls;

    setUp(() {
      calls = <MethodCall>[];
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, (call) async {
        calls.add(call);
        switch (call.method) {
          case 'ensurePermissions':
            return true;
          case 'start':
            return true;
          case 'stop':
            return true;
        }
        return null;
      });
    });

    tearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(channel, null);
    });

    test('地址为空（含 Unicode 空白）：不申请权限、不启动', () async {
      await PushBridge.sync(
        enabled: true,
        baseUrl: ' \u3000\u00A0\t ',
        token: token,
      );
      expect(calls, isEmpty);
    });

    test('Token 为空（含 Unicode 空白）：不申请权限、不启动', () async {
      await PushBridge.sync(
        enabled: true,
        baseUrl: base,
        token: '\u2003\t\u00A0 ',
      );
      expect(calls, isEmpty);
    });

    test('地址/Token 前后空白与尾斜杠：规范化后传给原生', () async {
      await PushBridge.sync(
        enabled: true,
        baseUrl: ' \u3000$base//\t\u00A0',
        token: '\u2003 $token \u2003',
      );
      expect(calls.map((c) => c.method).toList(),
          ['ensurePermissions', 'start']);
      final args = calls.last.arguments as Map<Object?, Object?>;
      expect(args['baseUrl'], base);
      expect(args['token'], token);
    });

    test('关闭推送：走 stop，不申请权限也不启动', () async {
      await PushBridge.sync(enabled: false, baseUrl: base, token: token);
      expect(calls.map((c) => c.method).toList(), ['stop']);
    });
  });
}
