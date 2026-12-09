/// 更多：云端状态 + 三组工具入口。
///
/// 版式照 Figma Make：一张云端卡（状态点 + 延迟 + 版本 + 三个统计）
/// + 三张分组列表卡片 + 一行检查更新。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/config.dart' show appVersionCode, appVersionName;
import '../core/models.dart';
import '../main.dart';
import 'approvals_page.dart';
import 'automations_page.dart';
import 'devices_page.dart';
import 'maintenance_page.dart';
import 'memory_page.dart';
import 'reminders_page.dart';
import 'search_page.dart';
import 'sessions_page.dart';
import 'tools_page.dart';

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
    return IosPage(
      title: '更多',
      subtitle: '系统与工具',
      onRefresh: _load,
      children: [
        if (_error != null) ErrBox(_error!, onRetry: _load),
        _cloudCard(),
        ListGroup(
          header: '日常',
          children: [
            _row(Icons.psychology_outlined, '长期记忆', '12 条已保存',
                const Color(0xFF7C68C9), const MemoryPage()),
            _row(Icons.alarm, '提醒', '一次性与重复提醒', Tone.warn,
                const RemindersPage()),
            _row(Icons.search, '跨会话搜索', '搜索所有历史消息', Tone.muted,
                const SearchPage()),
          ],
        ),
        ListGroup(
          header: '执行',
          children: [
            _row(Icons.desktop_windows_outlined, '设备', _deviceHint(), Tone.teal,
                const DevicesPage()),
            _row(Icons.dynamic_feed_outlined, '会话', '管理执行会话', Tone.good,
                const SessionsPage()),
            _row(Icons.history_outlined, '历史待批', '升级前遗留的任务', Tone.muted,
                const ApprovalsPage()),
            _row(Icons.bolt_outlined, '自动化', '定时与触发规则',
                const Color(0xFFC9A227), const AutomationsPage()),
          ],
        ),
        ListGroup(
          header: '系统',
          children: [
            _row(Icons.handyman_outlined, '工具', 'Agent 可调用的工具',
                const Color(0xFF5D6BC4), const ToolsPage()),
            _row(Icons.build_outlined, '自我维护', '诊断与修复',
                const Color(0xFFC4679B), const MaintenancePage()),
            ListRow(
              leading: IconChip(Icons.settings_outlined, color: Tone.muted),
              title: '设置',
              subtitle: AppSettingsShort.baseUrl,
              trailing: const Chevron(),
              onTap: widget.onOpenSettings,
            ),
          ],
        ),
        const SizedBox(height: s10),
        GlassCard(
          padding: const EdgeInsets.symmetric(horizontal: s14, vertical: 13),
          onTap: _checkUpdate,
          child: Row(
            children: [
              const IconChip(Icons.system_update_alt, color: Tone.brass),
              const SizedBox(width: s12),
              Expanded(child: Text('检查更新', style: tTitle3())),
              Text(
                'v$appVersionName ($appVersionCode)',
                style: tMeta(),
              ),
              const Chevron(),
            ],
          ),
        ),
        const SizedBox(height: s16),
        Center(
          child: Text('小小 Android · 版本 $appVersionName ($appVersionCode)',
              style: tMeta()),
        ),
        const SizedBox(height: s8),
      ],
    );
  }

  String _deviceHint() {
    final health = _health;
    if (health == null) return '未连接';
    return '${health.devicesOnline} 台在线';
  }

  Widget _row(
    IconData icon,
    String title,
    String subtitle,
    Color color,
    Widget page,
  ) {
    return ListRow(
      leading: IconChip(icon, color: color),
      title: title,
      subtitle: subtitle,
      trailing: const Chevron(),
      onTap: () =>
          Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => page)),
    );
  }

  /// 云端卡：一行状态 + 名字 + 版本 + 三个统计。
  Widget _cloudCard() {
    final health = _health;
    final ok = health?.ok == true;
    return GlassCard(
      padding: const EdgeInsets.all(s16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              StatusDot(ok ? 'succeeded' : 'error'),
              const SizedBox(width: 6),
              Text(
                _loading
                    ? '检查中…'
                    : (ok ? '云端正常' : (health == null ? '连不上' : '服务异常')),
                style: tMeta().copyWith(
                  fontSize: 11.5,
                  fontWeight: FontWeight.w600,
                  color: ok ? Tone.good : Tone.danger,
                ),
              ),
              const Spacer(),
              if (health != null)
                Text('${health.devicesOnline} 台执行器在线', style: tMeta()),
            ],
          ),
          const SizedBox(height: s10),
          Text(
            AppSettingsShort.baseUrl.replaceFirst(RegExp(r'^https?://'), ''),
            style: tTitle().copyWith(fontSize: 18, letterSpacing: -0.4),
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
          ),
          const SizedBox(height: 3),
          Text(
            health == null
                ? '先在设置里填服务端地址与令牌'
                : '状态存档 ${health.checkpointer.startsWith('sqlite') ? '落盘（重启可恢复）' : health.checkpointer}',
            style: tMeta(),
          ),
          const SizedBox(height: s14),
          Divider(height: 1, color: Tone.hairline),
          const SizedBox(height: s10),
          Row(
            children: [
              Expanded(child: _stat('模型', health?.model ?? '—')),
              Container(width: 1, height: 26, color: Tone.hairline),
              Expanded(child: _stat('执行器', '${health?.devicesOnline ?? 0}')),
              Container(width: 1, height: 26, color: Tone.hairline),
              Expanded(
                child: _stat('版本', health == null ? '—' : appVersionName),
              ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _stat(String label, String value) {
    return Column(
      children: [
        Text(
          value,
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: tTitle3().copyWith(fontSize: 13),
        ),
        const SizedBox(height: 2),
        Text(label, style: tMeta().copyWith(fontSize: 11)),
      ],
    );
  }

  /// 检查更新：服务端 data/releases 里有更新的 versionCode 就提示。
  Future<void> _checkUpdate() async {
    try {
      final latest = await api.appLatest();
      if (!mounted) return;
      if (latest == null) {
        await _sheet('还没有发布包', '把你构建的 APK 放进服务端 data/releases 就能在这里看到。');
        return;
      }
      if (latest.versionCode <= appVersionCode) {
        await _sheet(
            '已是最新', '当前 $appVersionName（$appVersionCode），服务端 ${latest.versionName}');
        return;
      }
      final sizeMb = (latest.size / 1024 / 1024).toStringAsFixed(1);
      await _sheet(
        '有新版 ${latest.versionName}',
        '$sizeMb MB · build ${latest.versionCode}\n'
            '${latest.notes.isEmpty ? '' : '${latest.notes}\\n'}\n'
            '在浏览器打开 ${api.settings.baseUrl}${latest.url} 下载，覆盖安装即可。',
      );
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '检查更新失败：$exc');
    }
  }

  Future<void> _sheet(String title, String body) {
    return showDialog<void>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: Text(title),
        content: Text(body),
        actions: [
          GhostButton('好', onPressed: () => Navigator.of(dialogContext).pop()),
        ],
      ),
    );
  }
}

/// 只读地把地址显示出来。
class AppSettingsShort {
  static String get baseUrl {
    final url = api.settings.baseUrl;
    return url.isEmpty ? '未设置' : url;
  }
}
