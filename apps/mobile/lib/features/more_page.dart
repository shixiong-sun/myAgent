/// 更多：系统状态 + 记忆 / 提醒 / 搜索 / 设置。
library;

import 'package:flutter/services.dart' show Clipboard, ClipboardData;
import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../core/config.dart' show appVersionCode, appVersionName;
import '../app/widgets.dart';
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
        padding: const EdgeInsets.fromLTRB(s16, s8, s16, 96),
        children: [
          if (_error != null) ErrBox(_error!, onRetry: _load),
          _statusCard(),
          const Section('工具'),
          // 官方「更多」是一张工具卡片网格；一列一行的列表在这个层级太重了
          GridView.count(
            crossAxisCount: 2,
            shrinkWrap: true,
            physics: const NeverScrollableScrollPhysics(),
            mainAxisSpacing: 10,
            crossAxisSpacing: 10,
            childAspectRatio: 2.1,
            children: [
              _tool(Icons.memory, '长期记忆', () => _push(const MemoryPage())),
              _tool(Icons.alarm, '提醒', () => _push(const RemindersPage())),
              _tool(Icons.search, '跨会话搜索', () => _push(const SearchPage())),
              _tool(Icons.devices_outlined, '设备', () => _push(const DevicesPage())),
              _tool(Icons.dynamic_feed_outlined, 'Session', () => _push(const SessionsPage())),
              _tool(Icons.pending_actions_outlined, '审批', () => _push(const ApprovalsPage())),
              _tool(Icons.bolt_outlined, '自动化', () => _push(const AutomationsPage())),
              _tool(Icons.handyman_outlined, '工具', () => _push(const ToolsPage())),
              _tool(Icons.build_outlined, '自我维护', () => _push(const MaintenancePage())),
              _tool(Icons.settings, '设置', widget.onOpenSettings),
              _tool(Icons.system_update_alt, '检查更新', _checkUpdate),
              _tool(Icons.monitor_heart, '重新连云端', _load),
            ],
          ),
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

  /// 检查更新：服务端 data/releases 里有更新的 versionCode 就提示。
  Future<void> _checkUpdate() async {
    try {
      final latest = await api.appLatest();
      if (!mounted) return;
      if (latest == null) {
        await showDialog<void>(
          context: context,
          builder: (dialogContext) => AlertDialog(
            backgroundColor: Tone.surface,
            title: Text('还没有发布包', style: tTitle().copyWith(fontSize: 15)),
            content: Text('把你构建的 APK 放进服务端 data/releases 就能在这里看到。',
                style: tLabel()),
            actions: [
              GhostButton('知道了', onPressed: () => Navigator.of(dialogContext).pop()),
            ],
          ),
        );
        return;
      }
      if (latest.versionCode <= appVersionCode) {
        await showDialog<void>(
          context: context,
          builder: (dialogContext) => AlertDialog(
            backgroundColor: Tone.surface,
            title: Text('已是最新', style: tTitle().copyWith(fontSize: 15)),
            content: Text('当前 $appVersionName（$appVersionCode），服务端 ${latest.versionName}',
                style: tLabel()),
            actions: [
              GhostButton('知道了', onPressed: () => Navigator.of(dialogContext).pop()),
            ],
          ),
        );
        return;
      }

      final sizeMb = (latest.size / 1024 / 1024).toStringAsFixed(1);
      await showDialog<void>(
        context: context,
        builder: (dialogContext) => AlertDialog(
          backgroundColor: Tone.surface,
          title: Text('有新版 ${latest.versionName}', style: tTitle().copyWith(fontSize: 15)),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('$sizeMb MB · build ${latest.versionCode}', style: tMeta()),
              if (latest.notes.isNotEmpty) ...[
                const SizedBox(height: s8),
                Text(latest.notes, style: tLabel()),
              ],
              const SizedBox(height: s12),
              Text('复制下载链接后在浏览器里打开，装完覆盖安装即可（同签名，不用卸载）。',
                  style: tMeta()),
            ],
          ),
          actions: [
            GhostButton('知道了', onPressed: () => Navigator.of(dialogContext).pop()),
            PrimaryButton('复制链接', onPressed: () async {
              final url = '${api.settings.baseUrl}${latest.url}?token=${api.settings.token}';
              await Clipboard.setData(ClipboardData(text: url));
              if (dialogContext.mounted) Navigator.of(dialogContext).pop();
              if (mounted) {
                ScaffoldMessenger.of(context).showSnackBar(
                  SnackBar(
                    content: Text('下载链接已复制', style: tLabel()),
                    backgroundColor: Tone.surfaceHigh,
                  ),
                );
              }
            }),
          ],
        ),
      );
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '检查更新失败：$exc');
    }
  }

  /// 工具网格里的一格：图标 + 名字，点击整格生效。
  Widget _tool(IconData icon, String label, VoidCallback onTap) {
    return Pressable(
      onTap: onTap,
      child: Container(
        padding: const EdgeInsets.fromLTRB(s12, s12, s12, s12),
        decoration: BoxDecoration(
          color: Tone.surface,
          borderRadius: BorderRadius.circular(rCard),
          border: Border.all(color: Tone.hairline),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            Icon(icon, size: 17, color: Tone.brass),
            Text(label, style: tLabel().copyWith(fontSize: 13, color: Tone.ink)),
          ],
        ),
      ),
    );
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

}

/// 只读地把地址显示出来（避免在文案里拼 settings 单例的多种形态）。
class AppSettingsShort {
  static String get baseUrl {
    final url = api.settings.baseUrl;
    return url.isEmpty ? '未设置' : url;
  }
}
