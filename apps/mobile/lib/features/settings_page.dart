/// 设置：服务端地址、令牌、推送开关。
///
/// 也是首次启动的引导页（`onboarding: true`）——没地址的 App 什么都做不了，
/// 与其让它显示一堆报错，不如直接把表单推到眼前。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/config.dart';
import '../core/push.dart';
import '../main.dart';

class SettingsPage extends StatefulWidget {
  const SettingsPage({super.key, this.onboarding = false, this.onDone});

  final bool onboarding;
  final VoidCallback? onDone;

  @override
  State<SettingsPage> createState() => _SettingsPageState();
}

class _SettingsPageState extends State<SettingsPage> with WidgetsBindingObserver {
  late final TextEditingController _base;
  late final TextEditingController _token;
  bool _push = AppSettings.instance.pushEnabled;
  bool _busy = false;
  String? _message;
  bool _messageOk = true;
  PushStatus _pushStatus = const PushStatus(state: PushState.stopped);

  @override
  void initState() {
    super.initState();
    _base = TextEditingController(text: AppSettings.instance.baseUrl);
    _token = TextEditingController(text: AppSettings.instance.token);
    WidgetsBinding.instance.addObserver(this);
    pushStatusNotifier.addListener(_onPushStatusChanged);
    _refreshStatus();
  }

  void _onPushStatusChanged() {
    if (mounted) setState(() => _pushStatus = pushStatusNotifier.value);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // 回到前台时主外壳会重新对账推送服务；等这次对账完成后再刷新真实状态，
    // 否则会和同步抢时序，把「正在重启」误显示成「未运行」。
    if (state == AppLifecycleState.resumed) _scheduleStatusRefresh();
  }

  /// 一次性的状态回读（不是重启服务的重试循环）：start 是异步的，
  /// 稍等 Worker 连上后再读一次，文案才会从「正在连接」变成「已连上」。
  void _scheduleStatusRefresh() {
    Future<void>.delayed(const Duration(milliseconds: 1000), () {
      if (mounted) _refreshStatus();
    });
  }

  Future<void> _refreshStatus() async {
    final status = await PushBridge.status();
    if (!mounted) return;
    setState(() => _pushStatus = status);
    // 启动中 / 重连中：等一会儿再回读一次（只在设置页可见时，页面销毁即停）
    if (status.state == PushState.starting ||
        status.state == PushState.reconnecting) {
      _scheduleStatusRefresh();
    }
  }

  /// 服务状态文案：区分「服务活着但没连上」与「SSE 已连接」，失败时带上原因。
  String _pushStatusText() {
    switch (_pushStatus.state) {
      case PushState.connected:
        return '服务运行中：已连上事件流，任务完成 / 提醒会弹通知';
      case PushState.starting:
        return '正在连接事件流…';
      case PushState.reconnecting:
        return '服务已启动，事件流重连中…';
      case PushState.error:
        return '未运行：${_pushStatus.lastError ?? '启动失败'}';
      case PushState.stopped:
        return '未运行：打开后 App 在后台也能收到通知';
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    pushStatusNotifier.removeListener(_onPushStatusChanged);
    _base.dispose();
    _token.dispose();
    super.dispose();
  }

  /// 先存再测：测的是「用户刚输入的地址」，不是库里那份旧配置。
  Future<void> _save({bool test = false}) async {
    setState(() {
      _busy = true;
      _message = null;
    });
    try {
      await AppSettings.instance.save(
        baseUrl: _base.text,
        token: _token.text,
        pushEnabled: _push,
      );
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _busy = false;
        _message = '$exc';
        _messageOk = false;
      });
      return;
    }

    var ok = true;
    String message = '已保存';
    if (test) {
      try {
        final health = await api.health();
        message = health.ok
            ? '连上了：${health.model}，执行器 ${health.devicesOnline} 台在线'
            : '服务返回异常';
      } catch (exc) {
        ok = false;
        message = '$exc';
      }
    } else if (AppSettings.instance.baseUrl.isEmpty) {
      ok = false;
      message = '地址不能为空';
    }

    final settings = AppSettings.instance;
    final missingConfig = trimPushConfigWhitespace(settings.baseUrl).isEmpty ||
        trimPushConfigWhitespace(settings.token).isEmpty;
    // 地址/令牌被清空时必须走一次对账：即使连接测试没做或失败，也要把旧服务停掉；
    // 关掉推送开关同样要停服务。配置完整且测试通过才启动。
    if (ok || !_push || missingConfig) {
      await appPushCoordinator.reconcile(
        enabled: _push,
        baseUrl: settings.baseUrl,
        token: settings.token,
      );
    }

    await _refreshStatus();
    if (!mounted) return;
    setState(() {
      _busy = false;
      _message = message;
      _messageOk = ok;
    });
    if (ok && test) widget.onDone?.call();
  }

  @override
  Widget build(BuildContext context) {
    final body = ListView(
      padding: const EdgeInsets.fromLTRB(s16, s8, s16, s32),
      children: [
        Text('服务端地址', style: tMeta()),
        const SizedBox(height: s8),
        TextField(
          controller: _base,
          keyboardType: TextInputType.url,
          autocorrect: false,
          decoration: const InputDecoration(
            hintText: 'http://192.168.1.8:8765',
          ),
          style: tBody(),
        ),
        const SizedBox(height: s4),
        Text(
          '在 Mac 上跑 `xiaoxiao serve --lan`，终端会打印这个地址；'
          '要出门用就填云服务器地址。',
          style: tMeta(),
        ),
        const SizedBox(height: s20),
        Text('令牌（X-API-Token）', style: tMeta()),
        const SizedBox(height: s8),
        TextField(
          controller: _token,
          autocorrect: false,
          obscureText: true,
          decoration: const InputDecoration(hintText: '和 .env 里的 API_TOKEN 一致'),
          style: tBody(),
        ),
        const SizedBox(height: s20),
        CardBox(
          child: Row(
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text('后台推送', style: tLabel().copyWith(color: Tone.ink)),
                    const SizedBox(height: 2),
                    Text(
                      _pushStatusText(),
                      style: tMeta(),
                    ),
                  ],
                ),
              ),
              Switch(
                value: _push,
                onChanged: (value) => setState(() => _push = value),
                activeThumbColor: Tone.brass,
              ),
            ],
          ),
        ),
        if (_message != null) ...[
          const SizedBox(height: s12),
          Text(
            _message!,
            style: tLabel().copyWith(
              color: _messageOk ? Tone.good : Tone.danger,
            ),
          ),
        ],
        const SizedBox(height: s20),
        PrimaryButton('保存并测试连接', busy: _busy, onPressed: () => _save(test: true)),
        const SizedBox(height: s8),
        Center(
          child: TextButton(
            onPressed: _busy ? null : () => _save(),
            child: Text('只保存', style: tLabel().copyWith(color: Tone.muted)),
          ),
        ),
        const SizedBox(height: s24),
        const Section('说明'),
        Text(
          '· 局域网：手机和 Mac 连同一个 Wi-Fi，服务用 `xiaoxiao serve --lan` 起。\n'
          '· 公网：把服务部署到云服务器、前面挂 HTTPS，这里填 https 地址。\n'
          '· 推送依赖 App 活着（Android 前台服务），省电策略里给它放行。',
          style: tMeta(),
        ),
      ],
    );

    // 引导模式由外壳提供 Scaffold；但 TextField 需要 Material 祖先，
    // 这里补一层 Material，让这个页面单独拿出来也能渲染（测试/调试都受益）。
    if (widget.onboarding) return Material(color: Tone.bg, child: body);
    return Scaffold(
      appBar: AppBar(title: const Text('设置')),
      body: body,
    );
  }
}
