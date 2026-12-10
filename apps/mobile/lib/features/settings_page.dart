/// 设置：服务端地址、令牌、推送开关。
///
/// 也是首次启动的引导页（`onboarding: true`）——没地址的 App 什么都做不了，
/// 与其让它显示一堆报错，不如直接把表单推到眼前。
///
/// 版式是 iOS 的「分组表单」：白卡里一行输入、一行开关，下面一行蓝字说明。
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

class _SettingsPageState extends State<SettingsPage> {
  late final TextEditingController _base;
  late final TextEditingController _token;
  bool _push = AppSettings.instance.pushEnabled;
  bool _busy = false;
  String? _message;
  bool _messageOk = true;
  bool _serviceRunning = false;

  @override
  void initState() {
    super.initState();
    _base = TextEditingController(text: AppSettings.instance.baseUrl);
    _token = TextEditingController(text: AppSettings.instance.token);
    _refreshService();
  }

  Future<void> _refreshService() async {
    final running = await PushBridge.isRunning();
    if (mounted) setState(() => _serviceRunning = running);
  }

  @override
  void dispose() {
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
    await AppSettings.instance.save(
      baseUrl: _base.text,
      token: _token.text,
      pushEnabled: _push,
    );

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

    if (ok && AppSettings.instance.configured) {
      await PushBridge.sync(
        enabled: _push,
        baseUrl: AppSettings.instance.baseUrl,
        token: AppSettings.instance.token,
      );
    } else if (!_push) {
      await PushBridge.stop();
    }

    await _refreshService();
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
    // 公网明文地址：地址栏下面直接把风险说出来（局域网地址不提示，那是正常用法）
    final cleartext = cleartextWarning(_base.text);
    return IosPage(
      title: widget.onboarding ? '连上你的小小' : '设置',
      subtitle: widget.onboarding ? '这台手机只是个窗口，脑子在 Mac 上。' : null,
      showBack: !widget.onboarding,
      padding: const EdgeInsets.fromLTRB(pagePad, 0, pagePad, 40),
      children: [
        ListGroup(
          header: '服务端',
          footer: cleartext ??
              '在 Mac 上跑 `xiaoxiao serve --lan`，终端会打印这个地址；要出门用就填云服务器地址。',
          children: [
            _field(
              icon: Icons.link,
              color: cleartext == null ? SquircleIcon.blue : SquircleIcon.red,
              controller: _base,
              hint: 'http://192.168.1.8:8765',
              keyboardType: TextInputType.url,
              onChanged: (_) => setState(() {}),
            ),
            _field(
              icon: Icons.lock,
              color: SquircleIcon.gray,
              controller: _token,
              hint: '和 .env 里的 API_TOKEN 一致',
              obscure: true,
            ),
          ],
        ),
        ListGroup(
          header: '通知',
          children: [
            ListRow(
              leading: const SquircleIcon(
                Icons.notifications_active_outlined,
                color: SquircleIcon.red,
              ),
              title: '后台推送',
              subtitle: _serviceRunning
                  ? '服务运行中：任务完成 / 待审批 / 提醒会弹通知'
                  : '未运行：打开后 App 在后台也能收到通知',
              trailing: Switch(
                value: _push,
                onChanged: (value) => setState(() => _push = value),
              ),
            ),
          ],
        ),
        if (_message != null) ...[
          const SizedBox(height: s16),
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(
                _messageOk
                    ? Icons.check_circle
                    : Icons.error_outline,
                size: 16,
                color: _messageOk ? Tone.good : Tone.danger,
              ),
              const SizedBox(width: 6),
              Expanded(
                child: Text(
                  _message!,
                  style: tLabel().copyWith(
                    color: _messageOk ? Tone.good : Tone.danger,
                  ),
                ),
              ),
            ],
          ),
        ],
        const SizedBox(height: s24),
        PrimaryButton('保存并测试连接',
            busy: _busy, onPressed: () => _save(test: true)),
        const SizedBox(height: s8),
        Center(
          child: TextButton(
            onPressed: _busy ? null : () => _save(),
            child: const Text('只保存'),
          ),
        ),
        const SizedBox(height: s24),
        const Section('说明'),
        SectionFooter(
          '· 局域网：手机和 Mac 连同一个 Wi-Fi，服务用 `xiaoxiao serve --lan` 起。\n'
          '· 公网：把服务部署到云服务器、前面挂 HTTPS，这里填 https 地址。\n'
          '· 推送依赖 App 活着（Android 前台服务），省电策略里给它放行。',
        ),
      ],
    );
  }

  /// 一行输入：左图标 + 无边框输入框（iOS 的「表单行」）。
  Widget _field({
    required IconData icon,
    required Color color,
    required TextEditingController controller,
    required String hint,
    TextInputType? keyboardType,
    bool obscure = false,
    ValueChanged<String>? onChanged,
  }) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(s16, 2, s16, 2),
      child: Row(
        children: [
          SquircleIcon(icon, color: color),
          const SizedBox(width: s12),
          Expanded(
            child: TextField(
              controller: controller,
              keyboardType: keyboardType,
              autocorrect: false,
              obscureText: obscure,
              onChanged: onChanged,
              style: tCallout(),
              decoration: InputDecoration(
                hintText: hint,
                hintStyle: tCallout().copyWith(color: Tone.muted),
                filled: false,
                isDense: true,
                border: InputBorder.none,
                enabledBorder: InputBorder.none,
                focusedBorder: InputBorder.none,
                contentPadding: const EdgeInsets.symmetric(vertical: 13),
              ),
            ),
          ),
        ],
      ),
    );
  }
}
