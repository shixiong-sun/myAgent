/// 页面与组件渲染。
///
/// 这个文件以前叫「界面渲染（50 用例）」：用 6 个 for 循环把同一条断言复制 10 遍
/// 换编号，16 条断言撑出 50 个用例 —— 跑出来的数字比真正验到的东西多三倍，
/// 一次 UI 改版就可能 10 个用例一起红、其实只坏了一处。
/// 现在每个用例验一件不同的事：数量下来了，覆盖反而更实。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:xiaoxiao/app/theme.dart';
import 'package:xiaoxiao/app/widgets.dart';
import 'package:xiaoxiao/core/api.dart';
import 'package:xiaoxiao/core/config.dart';
import 'package:xiaoxiao/features/agents_page.dart';
import 'package:xiaoxiao/features/chat_page.dart';
import 'package:xiaoxiao/features/memory_page.dart';
import 'package:xiaoxiao/features/more_page.dart';
import 'package:xiaoxiao/features/reminders_page.dart';
import 'package:xiaoxiao/features/search_page.dart';
import 'package:xiaoxiao/features/settings_page.dart';
import 'package:xiaoxiao/features/tasks_page.dart';
import 'package:xiaoxiao/main.dart' as app;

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

  group('对话页', () {
    testWidgets('导航栏三件套在位', (tester) async {
      await tester.pumpWidget(wrap(const ChatPage()));
      await tester.pump();
      expect(find.byTooltip('菜单'), findsOneWidget);
      expect(find.byTooltip('新会话'), findsOneWidget);
      expect(find.text('新对话'), findsOneWidget);
    });

    testWidgets('空态给问候，不是白屏', (tester) async {
      await tester.pumpWidget(wrap(const ChatPage()));
      await tester.pump();
      expect(find.textContaining('关键操作等你批准'), findsOneWidget);
    });

    testWidgets('空输入时只露附件和语音，没有发送键', (tester) async {
      await tester.pumpWidget(wrap(const ChatPage()));
      await tester.pump();
      expect(find.byIcon(Icons.arrow_upward), findsNothing);
      expect(find.byTooltip('语音'), findsOneWidget);
      expect(find.byTooltip('附件'), findsOneWidget);
    });

    testWidgets('输入文字后发送键出现、语音让位', (tester) async {
      await tester.pumpWidget(wrap(const ChatPage()));
      await tester.pump();
      await tester.enterText(find.byType(TextField), '你好');
      await tester.pump();
      expect(find.byIcon(Icons.arrow_upward), findsOneWidget);
      expect(find.byTooltip('语音'), findsNothing);
    });

    testWidgets('深色主题下同样能构建', (tester) async {
      await tester.pumpWidget(
          wrap(const ChatPage(), brightness: Brightness.dark));
      await tester.pump();
      expect(find.byTooltip('菜单'), findsOneWidget);
    });
  });

  group('设置页', () {
    testWidgets('引导模式标题是「连上你的小小」', (tester) async {
      await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
      await tester.pump();
      expect(find.text('连上你的小小'), findsOneWidget);
    });

    testWidgets('地址与令牌两个输入框', (tester) async {
      await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
      await tester.pump();
      expect(find.byType(TextField), findsNWidgets(2));
    });

    testWidgets('主按钮与「只保存」都在', (tester) async {
      await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
      await tester.pump();
      expect(find.text('保存并测试连接'), findsOneWidget);
      expect(find.text('只保存'), findsOneWidget);
    });

    testWidgets('推送开关分组在位', (tester) async {
      await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
      await tester.pump();
      expect(find.text('后台推送'), findsOneWidget);
      expect(find.byType(Switch), findsOneWidget);
    });

    testWidgets('说明区讲清局域网与公网两种用法', (tester) async {
      await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
      await tester.pump();
      expect(find.textContaining('局域网'), findsOneWidget);
      expect(find.textContaining('公网'), findsOneWidget);
    });
  });

  group('任务页', () {
    testWidgets('标题与刷新入口在位', (tester) async {
      await tester.pumpWidget(wrap(const TasksPage()));
      await tester.pump();
      expect(find.text('任务'), findsOneWidget);
      expect(find.byIcon(Icons.search), findsOneWidget);
    });
  });

  group('Agent 页', () {
    testWidgets('标题在位', (tester) async {
      await tester.pumpWidget(wrap(const AgentsPage()));
      await tester.pump();
      expect(find.text('Agent'), findsOneWidget);
    });
  });

  group('更多页', () {
    testWidgets('标题与连接状态分组在位', (tester) async {
      await tester.pumpWidget(wrap(MorePage(onOpenSettings: () {})));
      await tester.pump();
      expect(find.text('更多'), findsOneWidget);
      expect(find.textContaining('系统与工具'), findsOneWidget);
    });
  });

  group('记忆页', () {
    testWidgets('标题在位', (tester) async {
      await tester.pumpWidget(wrap(const MemoryPage()));
      await tester.pump();
      expect(find.text('长期记忆'), findsOneWidget);
    });
  });

  group('提醒页', () {
    testWidgets('标题与新建按钮在位', (tester) async {
      await tester.pumpWidget(wrap(const RemindersPage()));
      await tester.pump();
      expect(find.text('提醒'), findsOneWidget);
      expect(find.byIcon(Icons.add), findsOneWidget);
    });
  });

  group('搜索页', () {
    testWidgets('标题在位且带输入框', (tester) async {
      await tester.pumpWidget(wrap(const SearchPage()));
      await tester.pump();
      // 「搜索」既是 AppBar 标题又是按钮文案，所以要限定在 AppBar 里找
      expect(
        find.descendant(of: find.byType(AppBar), matching: find.text('搜索')),
        findsOneWidget,
      );
      expect(find.byType(TextField), findsOneWidget);
    });
  });

  group('公共组件', () {
    testWidgets('EmptyState 显示标题与提示', (tester) async {
      await tester.pumpWidget(wrap(
        const Scaffold(body: EmptyState('还没有任务', hint: '去对话里说一句')),
      ));
      await tester.pump();
      expect(find.text('还没有任务'), findsOneWidget);
      expect(find.text('去对话里说一句'), findsOneWidget);
    });

    testWidgets('ErrBox 显示错误并提供重试', (tester) async {
      var retried = 0;
      await tester.pumpWidget(wrap(
        Scaffold(body: ErrBox('令牌不对', onRetry: () => retried++)),
      ));
      await tester.pump();
      expect(find.text('令牌不对'), findsOneWidget);
      await tester.tap(find.text('重试'));
      expect(retried, 1);
    });

    testWidgets('StatusDot 渲染状态文字', (tester) async {
      await tester.pumpWidget(wrap(
        const Scaffold(body: StatusDot('awaiting_approval', label: '等审批')),
      ));
      await tester.pump();
      expect(find.text('等审批'), findsOneWidget);
    });

    testWidgets('PrimaryButton 可点时会回调', (tester) async {
      var taps = 0;
      await tester.pumpWidget(wrap(
        Scaffold(body: PrimaryButton('保存', onPressed: () => taps++)),
      ));
      await tester.pump();
      await tester.tap(find.text('保存'));
      expect(taps, 1);
    });

    testWidgets('PrimaryButton 禁用时点不动', (tester) async {
      await tester.pumpWidget(wrap(
        const Scaffold(body: PrimaryButton('保存', onPressed: null)),
      ));
      await tester.pump();
      await tester.tap(find.text('保存'), warnIfMissed: false);
      expect(find.text('保存'), findsOneWidget);
    });

    testWidgets('深色主题下能构建', (tester) async {
      await tester.pumpWidget(wrap(
        const Scaffold(body: Text('主题')),
        brightness: Brightness.dark,
      ));
      await tester.pump();
      expect(find.text('主题'), findsOneWidget);
    });
  });
}
