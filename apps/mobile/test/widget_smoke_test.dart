/// 界面冒烟测试：不联网、不打平台通道，只验证「装进手机不会一打开就白屏」。
library;

import 'package:material_ui/material_ui.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:xiaoxiao/app/theme.dart';
import 'package:xiaoxiao/app/widgets.dart';
import 'package:xiaoxiao/features/chat_page.dart';
import 'package:xiaoxiao/features/settings_page.dart';

Widget wrap(Widget child) => MaterialApp(theme: buildTheme(Brightness.light), home: child);

void main() {
  setUp(() {
    // 设置页会读本地配置；测试里给一份空的
    SharedPreferences.setMockInitialValues({});
  });

  testWidgets('对话页首屏有引导，不白屏', (tester) async {
    await tester.pumpWidget(wrap(const ChatPage()));
    await tester.pump();
    // iOS 导航栏：左边菜单、中间「小小」、右边新会话
    expect(find.text('新对话'), findsOneWidget);
    expect(find.byTooltip('菜单'), findsOneWidget);
    expect(find.byTooltip('新会话'), findsOneWidget);
    // 空态是「问候 + 建议行」（照 ChatGPT 首页），不再是一句提示语
    expect(find.textContaining('关键操作等你批准'), findsOneWidget);
    // 空输入时不显示发送键，只有 ＋ 和 语音
    expect(find.byIcon(Icons.arrow_upward), findsNothing);
    expect(find.byTooltip('语音'), findsOneWidget);
    // 有字才长出发送键
    await tester.enterText(find.byType(TextField), '你好');
    await tester.pump();
    expect(find.byIcon(Icons.arrow_upward), findsOneWidget);
    expect(find.byTooltip('语音'), findsNothing);
  });

  testWidgets('设置页渲染两个输入框与主按钮', (tester) async {
    await tester.pumpWidget(wrap(const SettingsPage(onboarding: true)));
    await tester.pump();
    expect(find.text('服务端'), findsOneWidget);
    expect(find.text('后台推送'), findsOneWidget);
    expect(find.text('保存并测试连接'), findsOneWidget);
  });

  testWidgets('公共件：空状态 / 错误块 / 状态点', (tester) async {
    await tester.pumpWidget(wrap(
      Scaffold(
        body: Column(
          children: [
            const EmptyState('还没有任务', hint: '去对话里说一句'),
            ErrBox('令牌不对', onRetry: () {}),
            const StatusDot('awaiting_approval', label: '等审批'),
          ],
        ),
      ),
    ));
    await tester.pump();
    expect(find.text('还没有任务'), findsOneWidget);
    expect(find.text('令牌不对'), findsOneWidget);
    expect(find.text('等审批'), findsOneWidget);
  });

  test('时间显示：今天给钟点、更早给日期', () {
    final now = DateTime.now();
    expect(shortTime(now), contains(':'));
    expect(shortTime(now.subtract(const Duration(days: 1))), '昨天');
    expect(shortTime(now.subtract(const Duration(days: 5))), contains('-'));
  });

  test('千分位', () {
    expect(thousands(1832058), '1,832,058');
    expect(thousands(999), '999');
  });
}
