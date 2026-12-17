/// 入口与外壳：四个一级页面（对话 / 任务 / Agent / 更多）。
library;

import 'dart:ui' show ImageFilter;

import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart' show HapticFeedback;

import 'app/theme.dart';
import 'core/api.dart';
import 'core/config.dart';
import 'core/push.dart';
import 'features/agents_page.dart';
import 'features/chat_page.dart';
import 'features/more_page.dart';
import 'features/settings_page.dart';
import 'features/tasks_page.dart';

late final Api api;

/// 按当前设置对账推送服务：冷启动首帧和每次 App 回到前台都走这里。
///
/// 只在 App 处于前台（合法的启动时机）调用；服务已被系统超时停掉时会被重新拉起，
/// 还在跑且配置一致时不会重复启动（见 [PushCoordinator]）。
Future<void> _syncPush() async {
  final settings = AppSettings.instance;
  try {
    final result = await appPushCoordinator.reconcile(
      enabled: settings.pushEnabled,
      baseUrl: settings.baseUrl,
      token: settings.token,
    );
    if (result.action == PushAction.failed) {
      debugPrint('[push] 同步失败：${result.error}');
    }
  } catch (error) {
    // 原生服务可能受系统后台启动限制；主界面必须保持可用。
    debugPrint('[push] 同步异常：$error');
  }
}

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await AppSettings.instance.load();

  // 单例注入：四个页面都从这里拿，避免每个页面各 new 一个 http.Client
  api = Api(AppSettings.instance);

  // 先显示界面，再初始化后台推送。原生服务启动失败不能阻断首屏。
  runApp(const XiaoxiaoApp());

  WidgetsBinding.instance.addPostFrameCallback((_) {
    _syncPush();
  });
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

class _ShellState extends State<Shell> with WidgetsBindingObserver {
  /// 只为设计核对：`--dart-define=START_TAB=1` 启动就直接落在第 2 个一级页面，
  /// 方便无真机时逐页截图。不开开关时是 0（对话）。
  static const _startTab = int.fromEnvironment('START_TAB');
  int _index = _startTab;

  /// 没配置地址时直接把设置页顶上来：一个连不上服务器的 App 没别的可做。
  bool _needsSetup = false;

  @override
  void initState() {
    super.initState();
    _needsSetup = !AppSettings.instance.configured;
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // App 从后台温热回到前台时 Flutter 不会重跑 main()：系统可能已经在后台因为
    // Android 15 的 dataSync 时限停掉了前台服务，只有回到这个合法时机重新对账。
    // 放后台时什么都不做（不在后台重启服务，也不跟系统时限对抗）。
    if (state == AppLifecycleState.resumed) {
      _syncPush();
    }
  }

  void _openSettings() {
    Navigator.of(context)
        .push(MaterialPageRoute(builder: (_) => const SettingsPage()))
        .then((_) => setState(() => _needsSetup = !AppSettings.instance.configured));
  }

  @override
  Widget build(BuildContext context) {
    if (_needsSetup) {
      return Scaffold(
        appBar: AppBar(title: const Text('连上你的小小')),
        body: SettingsPage(onboarding: true, onDone: () => setState(() => _needsSetup = false)),
      );
    }

    final pages = <Widget>[
      const ChatPage(),
      const TasksPage(),
      const AgentsPage(),
      MorePage(onOpenSettings: _openSettings),
    ];

    return Scaffold(
      // 内容延伸到导航栏下面：导航栏是半透明材质，列表从它后面滚过，
      // 而不是被一条不透明的横条切断（材质靠「透出下面」表达层级）。
      extendBody: true,
      body: SafeArea(
        bottom: false,
        child: IndexedStack(index: _index, children: pages),
      ),
      bottomNavigationBar: ClipRect(
        child: BackdropFilter(
          filter: ImageFilter.blur(sigmaX: 18, sigmaY: 18),
          child: Container(
            decoration: BoxDecoration(
              color: Tone.bg.withValues(alpha: 0.72),
              border: const Border(top: BorderSide(color: Tone.hairline)),
            ),
            child: BottomNavigationBar(
              currentIndex: _index,
              backgroundColor: Colors.transparent,
              elevation: 0,
              // 官方的底部导航只有图标、没有文字（APK 里 ShowTabBar 的目的地也是这样），
              // 文字标签会把它撑高一行、并让一屏出现两个文字层级。
              showSelectedLabels: false,
              showUnselectedLabels: false,
              type: BottomNavigationBarType.fixed,
              selectedItemColor: Tone.ink,
              unselectedItemColor: Tone.muted,
              onTap: (value) {
                if (value == _index) return;
                // 切一级页面是「位置变了」，给一次轻微的触觉确认
                HapticFeedback.selectionClick();
                setState(() => _index = value);
              },
              items: const [
            BottomNavigationBarItem(
              icon: Icon(Icons.chat_bubble_outline, size: 20),
              activeIcon: Icon(Icons.chat_bubble, size: 20),
              label: '对话',
            ),
            BottomNavigationBarItem(
              icon: Icon(Icons.checklist, size: 20),
              activeIcon: Icon(Icons.checklist_rtl, size: 20),
              label: '任务',
            ),
            BottomNavigationBarItem(
              icon: Icon(Icons.memory, size: 20),
              activeIcon: Icon(Icons.memory, size: 20),
              label: 'Agent',
            ),
            BottomNavigationBarItem(
              icon: Icon(Icons.more_horiz, size: 20),
              activeIcon: Icon(Icons.more_horiz, size: 20),
              label: '更多',
            ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
