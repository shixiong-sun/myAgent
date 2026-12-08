/// 入口与外壳：启动进控制台（任务/审批/设备一览），对话与其余页面从导航进入。
///
/// 为什么首页是控制台而不是聊天：这是个人 Agent 控制中心，用户打开 App
/// 最想知道的是「有没有事卡住、要不要我批」，而不是接着上次聊天。
library;

import 'package:material_ui/material_ui.dart';

import 'app/theme.dart';
import 'core/api.dart';
import 'core/config.dart';
import 'core/push.dart';
import 'features/console_page.dart';
import 'features/settings_page.dart';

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
      // 深浅两套主题都给，themeMode 跟随系统；Tone 的 getter 也会同步换色。
      theme: buildTheme(Brightness.light),
      darkTheme: buildTheme(Brightness.dark),
      themeMode: ThemeMode.system,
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
  /// 没配置地址时直接把设置页顶上来：一个连不上服务器的 App 没别的可做。
  bool _needsSetup = false;

  @override
  void initState() {
    super.initState();
    _needsSetup = !AppSettings.instance.configured;
  }

  @override
  Widget build(BuildContext context) {
    if (_needsSetup) {
      return Scaffold(
        appBar: AppBar(title: const Text('连上你的小小')),
        body: SettingsPage(onboarding: true, onDone: () => setState(() => _needsSetup = false)),
      );
    }
    return const ConsolePage();
  }
}
