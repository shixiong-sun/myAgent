/// 控制台：App 的首页。一眼看清「现在有没有事卡住」。
///
/// 版式照 Figma Make 的「小小 AI 控制台」：
///   状态卡（AGENT ONLINE + 一句结论 + 节点行）→ 四个数字 → 待审批卡
///   → 九个快捷入口 → 任务分布条 → Agent / 设备 / 事件三组列表。
/// 数据取 `/api/overview` 一次快照，15 秒自动刷新。
library;

import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../main.dart';
import 'agents_page.dart';
import 'approvals_page.dart';
import 'automations_page.dart';
import 'chat_page.dart';
import 'devices_page.dart';
import 'maintenance_page.dart';
import 'sessions_page.dart';
import 'task_detail_page.dart';
import 'tasks_page.dart';
import 'tools_page.dart';

class ConsolePage extends StatefulWidget {
  const ConsolePage({super.key, this.onOpenChat});

  /// 在标签外壳里，点「对话」是切标签，不是压一层新页。
  final VoidCallback? onOpenChat;

  @override
  State<ConsolePage> createState() => _ConsolePageState();
}

class _ConsolePageState extends State<ConsolePage> {
  Map<String, dynamic>? _data;
  String? _error;
  bool _loading = true;
  Timer? _timer;

  @override
  void initState() {
    super.initState();
    _load();
    _timer =
        Timer.periodic(const Duration(seconds: 15), (_) => _load(silent: true));
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  Future<void> _load({bool silent = false}) async {
    if (!silent) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }
    try {
      final data = await api.overview();
      if (!mounted) return;
      setState(() {
        _data = data;
        _error = null;
        _loading = false;
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        if (!silent || _data == null) _error = '$exc';
        _loading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final data = _data;
    return IosPage(
      title: '小小',
      subtitle: data == null ? '个人 Agent 控制台' : '个人 Agent 控制台 · 刚刚更新',
      onRefresh: _load,
      actions: [
        HeaderAction(icon: Icons.notifications_none, onTap: () => _push(const ApprovalsPage())),
      ],
      children: [
        if (_error != null) ErrBox(_error!, onRetry: _load),
        if (_loading && data == null)
          const Padding(
            padding: EdgeInsets.only(top: s32),
            child: Center(child: Spinner()),
          ),
        if (data != null) ...[
          _statusCard(data),
          const SizedBox(height: s12),
          _metrics(data),
          if (_approvals(data).isNotEmpty) ...[
            Section(
              '历史遗留待批',
              trailing: _link('查看全部', () => _push(const ApprovalsPage())),
            ),
            _approvalCard(_approvals(data).first),
          ],
          const Section('快速入口'),
          _quickGrid(),
          Section('任务分布', trailing: _meta('共 ${_child(data, 'tasks')['total'] ?? 0} 个')),
          _distribution(data),
          Section('Agent', trailing: _link('管理', () => _push(const AgentsPage()))),
          _agents(data),
          Section('设备', trailing: _link('全部设备', () => _push(const DevicesPage()))),
          _devices(data),
          if (_events(data).isNotEmpty) ...[
            const Section('最近事件'),
            _eventsCard(data),
          ],
          const SizedBox(height: s16),
          Center(
            child: Text(
              '每 15 秒自动刷新',
              style: tMeta(),
            ),
          ),
          const SizedBox(height: s8),
        ],
      ],
    );
  }

  // ------------------------------------------------------------------ 派生数据

  List<Map<String, dynamic>> _approvals(Map<String, dynamic> d) =>
      (d['approvals'] as List? ?? const [])
          .whereType<Map<String, dynamic>>()
          .toList();

  List<Map<String, dynamic>> _events(Map<String, dynamic> d) =>
      (d['events'] as List? ?? const [])
          .whereType<Map<String, dynamic>>()
          .toList();

  Map<String, dynamic> _child(Map<String, dynamic> d, String key) {
    final value = d[key];
    return value is Map ? Map<String, dynamic>.from(value) : <String, dynamic>{};
  }

  List<Map<String, dynamic>> _items(Map<String, dynamic> d, String key) =>
      (_child(d, key)['items'] as List? ?? const [])
          .whereType<Map<String, dynamic>>()
          .toList();

  Widget _meta(String text) => Text(text, style: tMeta());

  Widget _link(String text, VoidCallback onTap) {
    return Pressable(
      onTap: onTap,
      flash: false,
      shrink: false,
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Text(
            text,
            style: tMeta().copyWith(color: Tone.ink2, fontWeight: FontWeight.w500),
          ),
          const Chevron(size: 14),
        ],
      ),
    );
  }

  // -------------------------------------------------------------------- 视图

  /// 状态卡：AGENT ONLINE + 一句结论 + 运行时长 + 节点行。
  Widget _statusCard(Map<String, dynamic> d) {
    final runtime = _child(d, 'runtime');
    final leader = runtime['leader'] == true;
    final uptime = runtime['uptime_seconds'];
    final days = uptime is int ? uptime ~/ 86400 : null;
    final hours = uptime is int ? (uptime % 86400) ~/ 3600 : null;
    final running = days == null
        ? '运行时长未知'
        : (days > 0 ? '主节点已持续运行 $days 天 $hours 小时' : '主节点已持续运行 $hours 小时');

    return GlassCard(
      padding: const EdgeInsets.all(s16),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      children: [
                        StatusDot(leader ? 'succeeded' : 'error'),
                        const SizedBox(width: 6),
                        Text(
                          leader ? 'AGENT ONLINE' : 'AGENT UNKNOWN',
                          style: tMeta().copyWith(
                            fontSize: 10,
                            letterSpacing: 0.8,
                            fontWeight: FontWeight.w600,
                            color: leader ? Tone.good : Tone.danger,
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 8),
                    Text(
                      leader ? '一切运行正常' : '云端还没连上',
                      style: tTitle().copyWith(fontSize: 19, letterSpacing: -0.5),
                    ),
                    const SizedBox(height: 3),
                    Text(running, style: tLabel()),
                  ],
                ),
              ),
              _PulseOrb(active: leader),
            ],
          ),
          const SizedBox(height: s14),
          Divider(height: 1, color: Tone.hairline),
          const SizedBox(height: s10),
          Row(
            children: [
              Expanded(
                child: Text(
                  _deviceLabel(d),
                  style: tMeta().copyWith(fontSize: 11.5, color: Tone.ink2),
                ),
              ),
              TintedPill(
                leader ? '连接正常' : '未连接',
                color: leader ? Tone.good : Tone.danger,
              ),
            ],
          ),
        ],
      ),
    );
  }

  String _deviceLabel(Map<String, dynamic> d) {
    final devices = _items(d, 'devices');
    final online = _child(d, 'devices')['online'] ?? 0;
    if (devices.isEmpty) return '还没有执行器登记';
    final leaderDevice = devices.firstWhere(
      (item) => item['online'] == true,
      orElse: () => devices.first,
    );
    final name = '${leaderDevice['name'] ?? leaderDevice['hostname'] ?? '未知设备'}';
    return '$name · $online 台在线';
  }

  /// 四个数字。
  Widget _metrics(Map<String, dynamic> d) {
    final tasks = _child(d, 'tasks');
    final devices = _child(d, 'devices');
    final active = tasks['active'] as int? ?? 0;
    final pending = _approvals(d).length;
    final bad = tasks['bad'] as int? ?? 0;
    final online = devices['online'] as int? ?? 0;
    final total = devices['total'] as int? ?? 0;

    final tiles = <(String, String, Color)>[
      ('$active', '执行中', active > 0 ? Tone.teal : Tone.ink),
      ('$pending', '历史待批', pending > 0 ? Tone.muted : Tone.ink),
      ('$bad', '异常', bad > 0 ? Tone.danger : Tone.ink),
      ('$online/$total', '设备在线', online > 0 ? Tone.good : Tone.muted),
    ];

    return GlassCard(
      padding: const EdgeInsets.symmetric(vertical: 14),
      child: Row(
        children: [
          for (var i = 0; i < tiles.length; i++) ...[
            if (i > 0)
              Container(width: 1, height: 26, color: Tone.hairline),
            Expanded(
              child: Column(
                children: [
                  Text(
                    tiles[i].$1,
                    maxLines: 1,
                    style: TextStyle(
                      fontSize: 21,
                      height: 1.1,
                      fontWeight: FontWeight.w600,
                      letterSpacing: -0.6,
                      color: tiles[i].$3,
                      fontFamilyFallback: cjkFallback,
                    ),
                  ),
                  const SizedBox(height: 3),
                  Text(tiles[i].$2, style: tMeta().copyWith(fontSize: 11)),
                ],
              ),
            ),
          ],
        ],
      ),
    );
  }

  /// 历史待批摘要卡：只读，不再提供批准 / 驳回按钮。
  ///
  /// 全局免审批后新任务自动执行，这里只剩升级前遗留的记录；
  /// 点开进任务详情查看，处理历史遗留任务走 API 或 Web 控制台。
  Widget _approvalCard(Map<String, dynamic> row) {
    final taskId = '${row['task_id'] ?? ''}';
    final input = '${row['user_input'] ?? '（无输入）'}';
    return GlassCard(
      padding: const EdgeInsets.all(s14),
      onTap: taskId.isEmpty
          ? null
          : () => Navigator.of(context).push(
                MaterialPageRoute<void>(
                  builder: (_) => TaskDetailPage(taskId: taskId),
                ),
              ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              const TintedPill('历史待批', color: Tone.muted),
              const SizedBox(width: 6),
              Text(taskId.isEmpty ? '—' : taskId, style: tMeta()),
              const Spacer(),
              Text(shortIso(row['created_at'] ?? row['created'] ?? ''), style: tMeta()),
            ],
          ),
          const SizedBox(height: 9),
          Text(
            input,
            maxLines: 2,
            overflow: TextOverflow.ellipsis,
            style: tTitle3().copyWith(fontSize: 15, height: 1.4),
          ),
          const SizedBox(height: 4),
          Text('升级前遗留，新任务已自动执行，无需人工审批。', style: tLabel()),
        ],
      ),
    );
  }

  /// 九个快捷入口。
  Widget _quickGrid() {
    final entries = <(IconData, String, Color, Widget?)>[
      (Icons.chat_bubble_outline, '对话', Tone.brass, null),
      (Icons.checklist_outlined, '任务', const Color(0xFF5D6BC4), const TasksPage()),
      (Icons.history_outlined, '历史待批', Tone.muted, const ApprovalsPage()),
      (Icons.smart_toy_outlined, 'Agent', const Color(0xFF7C68C9), const AgentsPage()),
      (Icons.desktop_windows_outlined, '设备', Tone.teal, const DevicesPage()),
      (Icons.dynamic_feed_outlined, '会话', Tone.good, const SessionsPage()),
      (Icons.bolt_outlined, '自动化', const Color(0xFFC9A227), const AutomationsPage()),
      (Icons.handyman_outlined, '工具', const Color(0xFF5D6BC4), const ToolsPage()),
      (Icons.build_outlined, '自我维护', const Color(0xFFC4679B), const MaintenancePage()),
    ];

    return GlassCard(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: s14),
      child: GridView.count(
        crossAxisCount: 3,
        shrinkWrap: true,
        physics: const NeverScrollableScrollPhysics(),
        mainAxisSpacing: s14,
        crossAxisSpacing: s8,
        childAspectRatio: 1.55,
        children: [
          for (final entry in entries)
            Pressable(
              onTap: () {
                final page = entry.$4;
                if (page == null) {
                  if (widget.onOpenChat != null) {
                    widget.onOpenChat!();
                  } else {
                    _push(const ChatPage());
                  }
                  return;
                }
                _push(page);
              },
              flash: false,
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  IconChip(entry.$1, color: entry.$3, size: 40),
                  const SizedBox(height: 6),
                  Text(
                    entry.$2,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: tMeta().copyWith(fontSize: 11, color: Tone.ink2),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  /// 任务分布：一条堆叠条 + 图例。
  Widget _distribution(Map<String, dynamic> d) {
    final byStatus = _child(d, 'tasks')['by_status'];
    if (byStatus is! Map || byStatus.isEmpty) {
      return GlassCard(
        child: Text('还没有任务。', style: tLabel()),
      );
    }

    int count(String key) => int.tryParse('${byStatus[key] ?? 0}') ?? 0;

    final done = count('succeeded');
    final running = count('running') + count('planning') + count('approved');
    final pending = count('awaiting_approval') + count('pending') + count('blocked');
    final failed = count('failed') + count('partial') + count('timeout');
    final total = done + running + pending + failed;

    final segments = <(int, Color)>[
      (done, Tone.good),
      (running, Tone.teal),
      (pending, Tone.warn),
      (failed, Tone.danger),
    ];

    return GlassCard(
      padding: const EdgeInsets.all(s14),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          ClipRRect(
            borderRadius: BorderRadius.circular(999),
            child: SizedBox(
              height: 8,
              child: total == 0
                  ? const ColoredBox(color: Tone.hairline)
                  : Row(
                      children: [
                        for (final segment in segments)
                          if (segment.$1 > 0)
                            Expanded(
                              flex: segment.$1,
                              child: ColoredBox(color: segment.$2),
                            ),
                      ],
                    ),
            ),
          ),
          const SizedBox(height: s12),
          Wrap(
            spacing: s12,
            runSpacing: 6,
            children: [
              _legend('完成', done, Tone.good),
              _legend('进行中', running, Tone.teal),
              _legend('待处理', pending, Tone.warn),
              _legend('异常', failed, Tone.danger),
            ],
          ),
        ],
      ),
    );
  }

  Widget _legend(String label, int value, Color color) {
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        _StaticDot(color),
        const SizedBox(width: 5),
        Text('$label $value', style: tMeta().copyWith(fontSize: 11)),
      ],
    );
  }

  /// Agent 列表（最多 3 条）。
  Widget _agents(Map<String, dynamic> d) {
    final items = _items(d, 'agents');
    if (items.isEmpty) {
      return GlassCard(child: Text('注册表里没有 Agent。', style: tLabel()));
    }
    return GlassCard(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Column(
        children: [
          for (var i = 0; i < items.length && i < 3; i++) ...[
            if (i > 0)
              Padding(
                padding: const EdgeInsets.only(left: 60),
                child: Divider(height: 1, color: Tone.hairline),
              ),
            _agentRow(items[i]),
          ],
        ],
      ),
    );
  }

  Widget _agentRow(Map<String, dynamic> agent) {
    final name = '${agent['name'] ?? agent['id'] ?? ''}';
    final error = '${agent['last_error'] ?? ''}';
    final running = (agent['running'] as int?) ?? 0;
    final max = (agent['max_concurrency'] as int?) ?? 0;
    final enabled = agent['enabled'] == true;
    final caps = ((agent['capabilities'] as List?) ?? const []).take(3).join('、');

    return ListRow(
      onTap: () => _push(const AgentsPage()),
      leading: _InitialAvatar(
        name,
        color: error.isNotEmpty
            ? Tone.danger
            : (enabled ? const Color(0xFF7C68C9) : Tone.muted),
      ),
      title: name,
      subtitle: error.isNotEmpty
          ? error
          : '${agent['adapter_type'] ?? ''}${caps.isEmpty ? '' : ' · $caps'}',
      titleColor: error.isNotEmpty ? Tone.danger : null,
      trailing: Column(
        crossAxisAlignment: CrossAxisAlignment.end,
        children: [
          Text(
            max == 0 ? '$running' : '$running/$max',
            style: numStyle.copyWith(color: Tone.ink),
          ),
          const SizedBox(height: 2),
          Text(
            error.isNotEmpty ? '异常' : (enabled ? (running > 0 ? '运行中' : '空闲') : '已禁用'),
            style: tMeta().copyWith(fontSize: 10),
          ),
        ],
      ),
    );
  }

  /// 设备列表（最多 3 条）。
  Widget _devices(Map<String, dynamic> d) {
    final items = _items(d, 'devices');
    if (items.isEmpty) {
      return GlassCard(child: Text('没有执行器登记。', style: tLabel()));
    }
    return GlassCard(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Column(
        children: [
          for (var i = 0; i < items.length && i < 3; i++) ...[
            if (i > 0)
              Padding(
                padding: const EdgeInsets.only(left: 60),
                child: Divider(height: 1, color: Tone.hairline),
              ),
            ListRow(
              dense: true,
              onTap: () => _push(const DevicesPage()),
              leading: IconChip(
                items[i]['platform'] == 'darwin'
                    ? Icons.laptop_mac
                    : Icons.desktop_windows,
                color: items[i]['online'] == true ? Tone.teal : Tone.muted,
                size: 34,
              ),
              title: '${items[i]['name'] ?? items[i]['hostname'] ?? ''}',
              subtitle: '${items[i]['platform'] ?? ''} · '
                  '${items[i]['online'] == true ? '在线' : '离线'}',
              trailing: StatusDot(
                items[i]['online'] == true ? 'succeeded' : 'error',
              ),
            ),
          ],
        ],
      ),
    );
  }

  /// 最近事件。
  Widget _eventsCard(Map<String, dynamic> d) {
    return GlassCard(
      padding: const EdgeInsets.symmetric(vertical: 6),
      child: Column(
        children: [
          for (final event in _events(d).take(4))
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: s14, vertical: 7),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  SizedBox(
                    width: 42,
                    child: Text(
                      shortIso(event['at'] ?? event['created_at'] ?? event['time']),
                      style: numStyle.copyWith(fontSize: 10.5),
                    ),
                  ),
                  const SizedBox(width: 4),
                  _levelPill('${event['level'] ?? 'info'}'),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      '${event['message'] ?? event['kind'] ?? ''}',
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: tLabel().copyWith(fontSize: 12, color: Tone.ink),
                    ),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  Widget _levelPill(String level) {
    switch (level) {
      case 'error':
        return const TintedPill('ERROR', color: Tone.danger);
      case 'warn':
      case 'warning':
        return const TintedPill('WARN', color: Tone.warn);
      default:
        return TintedPill('INFO', color: Tone.teal);
    }
  }

  // -------------------------------------------------------------------- 导航

  void _push(Widget page) {
    Navigator.of(context)
        .push(MaterialPageRoute<void>(builder: (_) => page))
        .then((_) => _load(silent: true));
  }
}

/// 静止小圆点（图例用）。
class _StaticDot extends StatelessWidget {
  const _StaticDot(this.color);

  final Color color;

  @override
  Widget build(BuildContext context) {
    return Container(
      width: 6,
      height: 6,
      decoration: BoxDecoration(color: color, shape: BoxShape.circle),
    );
  }
}

/// 状态球：外圈呼吸 + 中间一颗活动图标。
class _PulseOrb extends StatefulWidget {
  const _PulseOrb({required this.active});

  final bool active;

  @override
  State<_PulseOrb> createState() => _PulseOrbState();
}

class _PulseOrbState extends State<_PulseOrb>
    with SingleTickerProviderStateMixin {
  late final AnimationController _controller = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 2200),
  );

  @override
  void initState() {
    super.initState();
    if (widget.active) _controller.repeat(reverse: true);
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final color = widget.active ? Tone.good : Tone.muted;
    return SizedBox(
      width: 48,
      height: 48,
      child: AnimatedBuilder(
        animation: _controller,
        builder: (context, child) {
          final t = _controller.value;
          return Stack(
            alignment: Alignment.center,
            children: [
              Container(
                width: 40 + 8 * t,
                height: 40 + 8 * t,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: color.withValues(alpha: 0.10 * (1 - t)),
                ),
              ),
              Container(
                width: 34,
                height: 34,
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: Colors.white.withValues(alpha: 0.7),
                  border: Border.all(color: Colors.white, width: 1),
                ),
                child: child,
              ),
            ],
          );
        },
        child: Icon(Icons.show_chart, size: 18, color: color),
      ),
    );
  }
}

/// 首字母方块（Agent 头像）。
class _InitialAvatar extends StatelessWidget {
  const _InitialAvatar(this.name, {required this.color});

  final String name;
  final Color color;

  @override
  Widget build(BuildContext context) {
    final text = name.isEmpty
        ? '?'
        : (name.length <= 2 ? name : name.substring(0, 2));
    return Container(
      width: 34,
      height: 34,
      alignment: Alignment.center,
      decoration: BoxDecoration(
        color: Tone.tintBg(color),
        borderRadius: BorderRadius.circular(11),
      ),
      child: Text(
        text,
        style: TextStyle(
          fontSize: 12,
          fontWeight: FontWeight.w600,
          color: color,
          fontFamilyFallback: cjkFallback,
        ),
      ),
    );
  }
}
