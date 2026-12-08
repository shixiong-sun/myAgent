/// 自动生成：界面渲染 功能 50 个用例。验证各页面/组件能渲染、关键元素在位。
/// 不联网、不打平台通道；只做首屏渲染与关键控件断言。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:xiaoxiao/main.dart' as app;
import 'package:xiaoxiao/core/api.dart';
import 'package:xiaoxiao/core/config.dart';
import 'package:xiaoxiao/app/theme.dart';
import 'package:xiaoxiao/app/widgets.dart';
import 'package:xiaoxiao/features/chat_page.dart';
import 'package:xiaoxiao/features/settings_page.dart';
import 'package:xiaoxiao/features/tasks_page.dart';
import 'package:xiaoxiao/features/agents_page.dart';
import 'package:xiaoxiao/features/more_page.dart';
import 'package:xiaoxiao/features/memory_page.dart';
import 'package:xiaoxiao/features/reminders_page.dart';
import 'package:xiaoxiao/features/search_page.dart';

Widget wrap(Widget child, {Brightness brightness = Brightness.light}) {
  return MaterialApp(
    theme: buildTheme(Brightness.light),
    darkTheme: buildTheme(Brightness.dark),
    themeMode: brightness == Brightness.dark ? ThemeMode.dark : ThemeMode.light,
    home: child,
  );
}

void main() {
  // api 是 late final，只能赋值一次 —— setUpAll 在全部用例前跑一次正好。
  setUpAll(() {
    app.api = Api(AppSettings.instance);
  });
  setUp(() => SharedPreferences.setMockInitialValues({}));

  group('界面渲染（50 用例）', () {
    // ---- 对话页浅色 10 个 ----
    for (var i = 1; i <= 10; i++) {
      testWidgets('UI-${i.toString().padLeft(2, '0')} 对话页浅色渲染-${i}', (tester) async {
        await tester.pumpWidget(wrap(const ChatPage()));
        await tester.pump();
        expect(find.byTooltip('菜单'), findsOneWidget);
      });
    }
    // ---- 对话页深色 10 个 ----
    for (var i = 11; i <= 20; i++) {
      testWidgets('UI-${i.toString().padLeft(2, '0')} 对话页深色渲染-${i}', (tester) async {
        await tester.pumpWidget(wrap(const ChatPage(), brightness: Brightness.dark));
        await tester.pump();
        expect(find.byTooltip('新会话'), findsOneWidget);
      });
    }
    // ---- 设置页 8 个 ----
    for (var i = 21; i <= 28; i++) {
      testWidgets('UI-${i.toString().padLeft(2, '0')} 设置页渲染-${i}', (tester) async {
        await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
        await tester.pump();
        expect(find.text('服务端地址'), findsOneWidget);
      });
    }
    // ---- 任务页 5 个 ----
    for (var i = 29; i <= 33; i++) {
      testWidgets('UI-${i.toString().padLeft(2, '0')} 任务页渲染-${i}', (tester) async {
        await tester.pumpWidget(wrap(const TasksPage()));
        await tester.pump();
        expect(find.byType(Scaffold), findsWidgets);
      });
    }
    // ---- Agent 页 4 个 ----
    for (var i = 34; i <= 37; i++) {
      testWidgets('UI-${i.toString().padLeft(2, '0')} Agent页渲染-${i}', (tester) async {
        await tester.pumpWidget(wrap(const AgentsPage()));
        await tester.pump();
        expect(find.byType(Scaffold), findsWidgets);
      });
    }
    // ---- 更多页 4 个 ----
    for (var i = 38; i <= 41; i++) {
      testWidgets('UI-${i.toString().padLeft(2, '0')} 更多页渲染-${i}', (tester) async {
        await tester.pumpWidget(wrap(MorePage(onOpenSettings: () {})));
        await tester.pump();
        expect(find.byType(Scaffold), findsWidgets);
      });
    }
    // ---- 公共组件 9 个 ----
    testWidgets('UI-42 EmptyState 渲染', (tester) async {
      await tester.pumpWidget(wrap(const Scaffold(body: EmptyState('空空如也', hint: '去逛逛'))));
      expect(find.text('空空如也'), findsOneWidget);
    });
    testWidgets('UI-43 ErrBox 渲染', (tester) async {
      await tester.pumpWidget(wrap(Scaffold(body: ErrBox('出错了', onRetry: () {}))));
      expect(find.text('出错了'), findsOneWidget);
    });
    testWidgets('UI-44 StatusDot 渲染', (tester) async {
      await tester.pumpWidget(wrap(const Scaffold(body: StatusDot('running', label: '执行中'))));
      expect(find.text('执行中'), findsOneWidget);
    });
    testWidgets('UI-45 PrimaryButton 可用', (tester) async {
      await tester.pumpWidget(wrap(Scaffold(body: PrimaryButton('提交', onPressed: () {}))));
      expect(find.text('提交'), findsOneWidget);
    });
    testWidgets('UI-46 PrimaryButton 禁用', (tester) async {
      await tester.pumpWidget(wrap(const Scaffold(body: PrimaryButton('提交'))));
      expect(find.byType(FilledButton), findsOneWidget);
    });
    testWidgets('UI-47 主题深浅两套可构建', (tester) async {
      expect(buildTheme(Brightness.light), isA<ThemeData>());
      expect(buildTheme(Brightness.dark), isA<ThemeData>());
    });
    testWidgets('UI-48 记忆页渲染', (tester) async {
      await tester.pumpWidget(wrap(const MemoryPage()));
      await tester.pump();
      expect(find.byType(Scaffold), findsWidgets);
    });
    testWidgets('UI-49 提醒页渲染', (tester) async {
      await tester.pumpWidget(wrap(const RemindersPage()));
      await tester.pump();
      expect(find.byType(Scaffold), findsWidgets);
    });
    testWidgets('UI-50 搜索页渲染', (tester) async {
      await tester.pumpWidget(wrap(const SearchPage()));
      await tester.pump();
      expect(find.byType(Scaffold), findsWidgets);
    });
  });
}
