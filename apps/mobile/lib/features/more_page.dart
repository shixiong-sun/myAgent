/// 更多：系统状态 + 记忆 / 提醒 / 搜索 / 设置。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/models.dart';
import '../main.dart';
import 'memory_page.dart';
import 'reminders_page.dart';
import 'search_page.dart';

class MorePage extends StatefulWidget {
  const MorePage({super.key, required this.onOpenSettings});

  final VoidCallback onOpenSettings;

  @override
  State<MorePage> createState() => _MorePageState();
}

class _MorePageState extends State<MorePage> {
  HealthInfo? _health;
  String? _error;
  bool _loading = true;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final health = await api.health();
      if (!mounted) return;
      setState(() {
        _health = health;
        _loading = false;
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _error = '$exc';
        _loading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('更多'),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: _load,
            icon: const Icon(Icons.refresh, size: 20),
          ),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.fromLTRB(s16, s8, s16, s24),
        children: [
          if (_error != null) ErrBox(_error!, onRetry: _load),
          _statusCard(),
          const Section('内容'),
          _entry(Icons.memory, '长期记忆', '她记住的事实：路径、偏好、口径',
              () => _push(const MemoryPage())),
          _entry(Icons.alarm, '提醒', '到点弹通知，走 App 后台服务',
              () => _push(const RemindersPage())),
          _entry(Icons.search, '跨会话搜索', '以前聊过什么，一句话找回来',
              () => _push(const SearchPage())),
          const Section('连接'),
          _entry(Icons.settings, '设置', '服务端地址、令牌、后台推送', widget.onOpenSettings),
          const SizedBox(height: s16),
          Text(
            '地址：${AppSettingsShort.baseUrl}\n'
            '数据都在这台 Mac 上；App 只是窗口。',
            style: tMeta(),
          ),
        ],
      ),
    );
  }

  Future<void> _push(Widget page) async {
    await Navigator.of(context).push(MaterialPageRoute(builder: (_) => page));
  }

  Widget _statusCard() {
    final health = _health;
    return CardBox(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Text('云端状态', style: tTitle().copyWith(fontSize: 15)),
              const Spacer(),
              if (_loading)
                Text('检查中…', style: tMeta())
              else
                StatusDot(health == null ? 'error' : 'succeeded',
                    label: health == null ? '连不上' : '在跑'),
            ],
          ),
          const SizedBox(height: s8),
          if (health != null) ...[
            KV('模型', health.model),
            KV('执行器', '${health.devicesOnline} 台在线',
                valueColor: health.devicesOnline > 0 ? Tone.good : Tone.warn),
            KV('状态存档', health.checkpointer.startsWith('sqlite') ? '落盘（重启可恢复）' : health.checkpointer),
          ] else
            Text('先在设置里填服务端地址与令牌。', style: tLabel()),
        ],
      ),
    );
  }

  Widget _entry(IconData icon, String title, String subtitle, VoidCallback onTap) {
    return CardBox(
      onTap: onTap,
      child: Row(
        children: [
          SizedBox(
            width: 20,
            child: Icon(icon, size: 18, color: Tone.muted),
          ),
          const SizedBox(width: s12),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(title, style: tBody().copyWith(fontSize: 15)),
                const SizedBox(height: 2),
                Text(subtitle, style: tMeta()),
              ],
            ),
          ),
          const Icon(Icons.chevron_right, size: 18, color: Tone.muted),
        ],
      ),
    );
  }
}

/// 只读地把地址显示出来（避免在文案里拼 settings 单例的多种形态）。
class AppSettingsShort {
  static String get baseUrl {
    final url = api.settings.baseUrl;
    return url.isEmpty ? '未设置' : url;
  }
}
