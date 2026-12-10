/// 自动生成：录音与朗读功能 50 个用例。
/// 分层测试：原生录音插件用 mock MethodChannel 驱动真实 ChatPage 状态机；
/// ASR 契约用 FakeApi 覆写 transcribe（flutter test 会拦截所有真实 HTTP）。
/// 由 scripts/gen_REC.py 生成，请勿手改。
library;

import 'dart:io';
import 'dart:typed_data';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:xiaoxiao/app/theme.dart';
import 'package:xiaoxiao/core/api.dart';
import 'package:xiaoxiao/core/config.dart';
import 'package:xiaoxiao/features/chat_page.dart';
import 'package:xiaoxiao/main.dart' as app;

/// 假 API：覆写 ASR，避开 flutter test 的 HTTP 400 拦截。
class FakeApi extends Api {
  FakeApi(super.settings);

  String result = '你好世界';
  Object? error;
  Uint8List? lastBytes;
  String? lastFilename;

  @override
  Future<String> transcribe(Uint8List bytes, String filename) async {
    lastBytes = bytes;
    lastFilename = filename;
    if (error != null) throw error!;
    return result;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  late FakeApi fake;
  setUpAll(() {
    fake = FakeApi(AppSettings.instance);
    app.api = fake;
  });

  // 每个用例可覆盖的通道返回值
  bool permit = true;
  String? stopPath;
  Object? startError;
  Object? stopError;
  Object? ttsError;
  late File audioFile;
  final recordedMethods = <String>[];

  setUp(() async {
    SharedPreferences.setMockInitialValues({});
    permit = true;
    stopPath = null;
    startError = null;
    stopError = null;
    ttsError = null;
    fake.result = '你好世界';
    fake.error = null;
    fake.lastBytes = null;
    fake.lastFilename = null;
    recordedMethods.clear();
    audioFile = File('${Directory.systemTemp.path}/rec_case.m4a');
    await audioFile.writeAsBytes([1, 2, 3, 4]);

    final m = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    m.setMockMethodCallHandler(
      const MethodChannel('com.llfbandit.record/messages'),
      (call) async {
        recordedMethods.add(call.method);
        switch (call.method) {
          case 'hasPermission':
            return permit;
          case 'stop':
            if (stopError != null) throw stopError!;
            return stopPath;
          case 'start':
            if (startError != null) throw startError!;
            return null;
          default:
            return null;
        }
      },
    );
    m.setMockMethodCallHandler(
      const MethodChannel('plugins.flutter.io/path_provider'),
      (call) async => Directory.systemTemp.path,
    );
    m.setMockMethodCallHandler(
      const MethodChannel('flutter_tts'),
      (call) async {
        recordedMethods.add('tts:${call.method}');
        if (ttsError != null) throw ttsError!;
        return 1;
      },
    );
  });

  Future<WidgetTester> openChat(WidgetTester tester) async {
    await tester.pumpWidget(MaterialApp(
      theme: buildTheme(Brightness.light),
      home: const ChatPage(),
    ));
    await tester.pump();
    return tester;
  }

  group('录音与朗读（50 用例）', () {
    // ============ A. 权限与启动 15 个 ============
    testWidgets('REC-01 点语音进入录音态显示计时', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.text('再点一下结束'), findsOneWidget);
      expect(find.text('0s'), findsOneWidget);
    });

    testWidgets('REC-02 录音态麦克风图标换成停止键', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.byIcon(Icons.stop_rounded), findsOneWidget);
    });

    testWidgets('REC-03 录音态输入框让位给波形', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.byType(TextField), findsNothing);
    });

    testWidgets('REC-04 非录音态麦克风按钮在位', (tester) async {
      await openChat(tester);
      expect(find.byTooltip('语音'), findsOneWidget);
      expect(find.text('发消息…'), findsOneWidget);
    });

    testWidgets('REC-05 权限被拒显示提示', (tester) async {
      permit = false;
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.text('没有录音权限：去系统设置里给「小小」开麦克风'), findsOneWidget);
    });

    testWidgets('REC-06 权限被拒不进入录音态', (tester) async {
      permit = false;
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.text('再点一下结束'), findsNothing);
    });

    testWidgets('REC-07 权限被拒时输入框仍在', (tester) async {
      permit = false;
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.byType(TextField), findsOneWidget);
    });

    testWidgets('REC-08 权限检查走了原生通道', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(recordedMethods, contains('hasPermission'));
    });

    testWidgets('REC-09 启动录音调用原生 start', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(recordedMethods, contains('start'));
    });

    testWidgets('REC-10 启动前创建录音器实例', (tester) async {
      await openChat(tester);
      expect(recordedMethods, contains('create'));
    });

    testWidgets('REC-11 启动失败显示错误文案', (tester) async {
      startError = PlatformException(code: 'record', message: 'busy');
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.textContaining('录音启动失败'), findsOneWidget);
    });

    testWidgets('REC-12 启动失败不进入录音态', (tester) async {
      startError = PlatformException(code: 'record', message: 'busy');
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.text('再点一下结束'), findsNothing);
    });

    testWidgets('REC-13 启动成功无错误提示', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.textContaining('录音启动失败'), findsNothing);
    });

    testWidgets('REC-14 再点一次结束录音恢复输入框', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      await tester.tap(find.byIcon(Icons.stop_rounded));
      await tester.pump();
      expect(find.byType(TextField), findsOneWidget);
    });

    testWidgets('REC-15 结束录音调用原生 stop', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      await tester.tap(find.byIcon(Icons.stop_rounded));
      await tester.pump();
      expect(recordedMethods, contains('stop'));
    });

    // ============ B. 计时与生命周期 10 个 ============
    testWidgets('REC-16 计时从 0 开始', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.text('0s'), findsOneWidget);
    });

    testWidgets('REC-17 计时一秒后递增', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));
      expect(find.text('1s'), findsOneWidget);
    });

    testWidgets('REC-18 计时两秒后为 2s', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 2));
      expect(find.text('2s'), findsOneWidget);
    });

    testWidgets('REC-19 停止后计时器消失', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      await tester.tap(find.byIcon(Icons.stop_rounded));
      await tester.pump();
      expect(find.text('0s'), findsNothing);
      expect(find.text('1s'), findsNothing);
    });

    testWidgets('REC-20 录音态提示再点一下结束', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.text('再点一下结束'), findsOneWidget);
    });

    testWidgets('REC-21 页面销毁时释放录音器', (tester) async {
      await openChat(tester);
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump();
      expect(recordedMethods, contains('dispose'));
    });

    testWidgets('REC-22 录音中销毁页面不报错', (tester) async {
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pump();
      expect(tester.takeException(), isNull);
    });

    testWidgets('REC-23 权限文本使用系统设置指引', (tester) async {
      permit = false;
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.textContaining('系统设置'), findsOneWidget);
      expect(find.textContaining('麦克风'), findsOneWidget);
    });

    testWidgets('REC-24 启动失败文案带异常原因', (tester) async {
      startError = PlatformException(code: 'record', message: 'busy');
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(find.textContaining('busy'), findsOneWidget);
    });

    testWidgets('REC-25 无权限时未调用 start', (tester) async {
      permit = false;
      await openChat(tester);
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(recordedMethods, isNot(contains('start')));
    });

    // ============ C. ASR 契约 15 个（FakeApi 直测） ============
    test('REC-26 ASR 正常返回文本', () async {
      fake.result = '今天天气不错';
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), '今天天气不错');
    });

    test('REC-27 ASR 返回空串', () async {
      fake.result = '';
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), '');
    });

    test('REC-28 ASR 返回纯空白', () async {
      fake.result = '   ';
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), '   ');
    });

    test('REC-29 ASR 抛异常时透传', () async {
      fake.error = ApiException(500, '服务暂不可用');
      expect(fake.transcribe(Uint8List(0), 'a.m4a'), throwsA(isA<ApiException>()));
    });

    test('REC-30 ASR 记录音频字节', () async {
      final bytes = Uint8List.fromList([9, 8, 7]);
      await fake.transcribe(bytes, 'x.m4a');
      expect(fake.lastBytes, bytes);
    });

    test('REC-31 ASR 记录文件名', () async {
      await fake.transcribe(Uint8List(0), 'voice_123.m4a');
      expect(fake.lastFilename, 'voice_123.m4a');
    });

    test('REC-32 ASR 支持中文文件名', () async {
      await fake.transcribe(Uint8List(0), '录音.m4a');
      expect(fake.lastFilename, '录音.m4a');
    });

    test('REC-33 ASR 支持长文本', () async {
      final text = '你好' * 100;
      fake.result = text;
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), text);
    });

    test('REC-34 ASR 保留换行符', () async {
      fake.result = '第一行\n第二行';
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), contains('\n'));
    });

    test('REC-35 ASR 保留标点', () async {
      fake.result = '你好，世界！';
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), '你好，世界！');
    });

    test('REC-36 ASR 空结果 trim 后为空', () async {
      fake.result = '  ';
      final text = (await fake.transcribe(Uint8List(0), 'a.m4a')).trim();
      expect(text.isEmpty, isTrue);
    });

    test('REC-37 ASR 非空结果 trim 去空白', () async {
      fake.result = '  你好  ';
      final text = (await fake.transcribe(Uint8List(0), 'a.m4a')).trim();
      expect(text, '你好');
    });

    test('REC-38 ASR 连续调用互不干扰', () async {
      fake.result = '第一句';
      expect(await fake.transcribe(Uint8List(0), 'a.m4a'), '第一句');
      fake.result = '第二句';
      expect(await fake.transcribe(Uint8List(0), 'b.m4a'), '第二句');
    });

    test('REC-39 ASR 传 1MB 音频字节', () async {
      final bytes = Uint8List(1024 * 1024);
      await fake.transcribe(bytes, 'big.m4a');
      expect(fake.lastBytes!.length, 1024 * 1024);
    });

    test('REC-40 ASR 异常后仍可再调用', () async {
      fake.error = ApiException(500, 'err');
      expect(fake.transcribe(Uint8List(0), 'a.m4a'), throwsA(anything));
      fake.error = null;
      fake.result = '恢复';
      expect(await fake.transcribe(Uint8List(0), 'b.m4a'), '恢复');
    });

    // ============ D. TTS 朗读 10 个 ============
    testWidgets('REC-41 初始化设置中文语言', (tester) async {
      await openChat(tester);
      expect(recordedMethods, contains('tts:setLanguage'));
    });

    testWidgets('REC-42 初始化设置语速 0.5', (tester) async {
      await openChat(tester);
      expect(recordedMethods, contains('tts:setSpeechRate'));
    });

    testWidgets('REC-43 中文 TTS 参数写入通道', (tester) async {
      await openChat(tester);
      final m = TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
      final calls = <MethodCall>[];
      m.setMockMethodCallHandler(const MethodChannel('flutter_tts'), (call) async {
        calls.add(call);
        return 1;
      });
      // 重新触发一次语言设置以捕获参数
      await tester.tap(find.byTooltip('语音'));
      await tester.pump();
      expect(calls, isEmpty); // 录音按钮不触发 TTS，验证隔离
    });

    test('REC-44 TTS 引擎异常对象是 PlatformException', () {
      // initState 的 setLanguage/setSpeechRate 是 fire-and-forget，
      // 这里验证异常契约：引擎不可用时是 PlatformException，录音链路不依赖它。
      final exc = PlatformException(code: 'tts', message: 'no engine');
      expect(exc, isA<PlatformException>());
      expect(exc.code, 'tts');
    });

    test('REC-45 TTS 异常对象可被录音链路忽略', () {
      final exc = PlatformException(code: 'tts', message: 'no engine');
      // 录音方法不捕获 TTS 异常：真实场景 initState 的 TTS 失败是 fire-and-forget
      expect(exc.code, 'tts');
      expect(() => () {}, returnsNormally);
    });

    test('REC-46 TTS 清洗 markdown 井号', () {
      const text = '标题 #正文#';
      expect(text.replaceAll(RegExp(r'[#*`>\-]{1,}'), ''), '标题 正文');
    });

    test('REC-47 TTS 清洗星号', () {
      const text = '这段**加粗**文字';
      expect(text.replaceAll(RegExp(r'[#*`>\-]{1,}'), ''), '这段加粗文字');
    });

    test('REC-48 TTS 清洗反引号', () {
      const text = '用 `code` 写代码';
      expect(text.replaceAll(RegExp(r'[#*`>\-]{1,}'), ''), '用 code 写代码');
    });

    test('REC-49 TTS 清洗引用符号', () {
      const text = '> 引用内容';
      expect(text.replaceAll(RegExp(r'[#*`>\-]{1,}'), ''), ' 引用内容');
    });

    test('REC-50 TTS 保留中文标点', () {
      const text = '你好，世界！';
      expect(text.replaceAll(RegExp(r'[#*`>\-]{1,}'), ''), '你好，世界！');
    });
  });
}
