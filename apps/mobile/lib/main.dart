/// 入口与外壳：四个标签（控制台 / 对话 / 任务 / 更多）+ 悬浮玻璃底栏。
///
/// 为什么首页是控制台：这是个人 Agent 控制中心，打开 App 最想知道的是
/// 「有没有事卡住、要不要我批」，而不是接着上次聊天。
///
/// 底栏是浮起来的玻璃条（不是贴底），所以 Scaffold 开了 extendBody，
/// 页面底部统一留 120 的安全距离。
library;

import 'dart:async';

import 'package:material_ui/material_ui.dart';

import 'app/tab_bar.dart';
import 'app/theme.dart';
import 'app/widgets.dart';
import 'core/api.dart';
import 'core/config.dart';
import 'core/push.dart';
import 'features/chat_page.dart';
import 'features/console_page.dart';
import 'features/more_page.dart';
import 'features/settings_page.dart';
import 'features/tasks_page.dart';

late final Api api;

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await AppSettings.instance.load();

  // 单例注入：页面都从这里拿，避免各自 new 一个 http.Client
  api = Api(AppSettings.instance);

  // 启动即同步后台推送：配置齐全 + 开关打开时才起前台服务
  final settings = AppSettings.instance;
  if (settings.configured && settings.pushEnabled) {
    await PushBridge.sync(
      enabled: true,
      baseUrl: settings.baseUrl,
      token: settings.token,
    );
  }

  runApp(const XiaoxiaoApp());
}

class XiaoxiaoApp extends StatelessWidget {
  const XiaoxiaoApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: '小小',
      debugShowCheckedModeBanner: false,
      theme: buildTheme(),
      home: const Shell(),
    );
  }
}

class Shell extends StatefulWidget {
  const Shell({super.key});

  @override
  State<Shell> createState() => _ShellState();
}

class _ShellState extends State<Shell> {
  /// 没配置地址时直接把设置页顶上来。
  bool _needsSetup = false;

  /// 当前标签：0 控制台 / 1 对话 / 2 任务 / 3 更多。
  int _index = 0;

  /// 待审批数量：底栏「任务」上的红点。
  int _pending = 0;
  Timer? _badgeTimer;

  late final List<Widget> _pages = [
    ConsolePage(onOpenChat: () => _select(1)),
    const ChatPage(),
    const TasksPage(),
    MorePage(
      onOpenSettings: () => Navigator.of(context).push(
        MaterialPageRoute<void>(builder: (_) => const SettingsPage()),
      ),
    ),
  ];

  @override
  void initState() {
    super.initState();
    _needsSetup = !AppSettings.instance.configured;
    if (!_needsSetup) {
      _refreshBadge();
      _badgeTimer = Timer.periodic(
        const Duration(seconds: 30),
        (_) => _refreshBadge(),
      );
    }
  }

  @override
  void dispose() {
    _badgeTimer?.cancel();
    super.dispose();
  }

  /// 只为了底栏那个数字，失败就保持原样。
  Future<void> _refreshBadge() async {
    try {
      final data = await api.overview();
      final pending = (data['approvals'] as List? ?? const []).length;
      if (mounted) setState(() => _pending = pending);
    } catch (_) {
      // 断网时不要动徽章
    }
  }

  void _select(int index) {
    if (index == _index) return;
    setState(() => _index = index);
    _refreshBadge();
  }

  @override
  Widget build(BuildContext context) {
    if (_needsSetup) {
      return Scaffold(
        body: SettingsPage(
          onboarding: true,
          onDone: () => setState(() {
            _needsSetup = false;
            _refreshBadge();
          }),
        ),
      );
    }
    return Scaffold(
      extendBody: true,
      body: GlowBackground(
        child: IndexedStack(index: _index, children: _pages),
      ),
      bottomNavigationBar: IosTabBar(
        index: _index,
        onChanged: _select,
        badge: _pending,
        badgeIndex: 2,
        tabs: const [
          IosTab(Icons.grid_view_outlined, Icons.grid_view_rounded, '控制台'),
          IosTab(Icons.chat_bubble_outline, Icons.chat_bubble, '对话'),
          IosTab(Icons.checklist_outlined, Icons.checklist_rtl, '任务'),
          IosTab(Icons.more_horiz, Icons.more_horiz, '更多'),
        ],
      ),
    );
  }
}
