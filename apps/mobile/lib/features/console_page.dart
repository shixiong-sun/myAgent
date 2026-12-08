/// 控制台：App 的首页。一眼看清「现在有没有事卡住」。
///
/// 它不是聊天软件的首页 —— 首页要回答四个问题：在跑什么、卡在哪、
/// Agent 活着没、设备在线没。数据取 `/api/overview` 一次快照，
/// 15 秒自动刷新一次（轮询比长连接简单，且手机锁屏后不用管重连）。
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
  const ConsolePage({super.key});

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
    // 控制台是「仪表盘」：不刷新就跟不上任务状态，15 秒是经验值。
    _timer = Timer.periodic(const Duration(seconds: 15), (_) => _load(silent: true));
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
      // 静默轮询失败不要把已经显示的数据擦成错误页。
      setState(() {
        if (!silent || _data == null) _error = '$exc';
        _loading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final data = _data;
    return Scaffold(
      appBar: AppBar(
        title: const Text('控制台'),
        actions: [
          IconButton(
            tooltip: '对话',
            onPressed: _openChat,
            icon: const Icon(Icons.forum_outlined, size: 20),
          ),
          IconButton(
            tooltip: '刷新',
            onPressed: _load,
            icon: const Icon(Icons.refresh, size: 20),
          ),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: _load,
        color: Tone.brass,
        child: ListView(
          padding: const EdgeInsets.fromLTRB(s16, s8, s16, 96),
          children: [
            if (_error != null) ErrBox(_error!, onRetry: _load),
            if (_loading && data == null)
              const Padding(
                padding: EdgeInsets.only(top: s32),
                child: Center(child: CircularProgressIndicator()),
              ),
            if (data != null) ...[
              _statusLine(data),
              const SizedBox(height: s12),
              _tiles(data),
              if (_approvals(data).isNotEmpty) ...[
                const Section('等待你审批'),
                for (final row in _approvals(data).take(3)) _approvalRow(row),
              ],
              const Section('快捷入口'),
              _entries(),
              const Section('任务分布'),
              _taskBreakdown(data),
              const Section('Agent'),
              _agentList(data),
              const Section('设备'),
              _deviceList(data),
              if (_events(data).isNotEmpty) ...[
                const Section('最近事件'),
                for (final event in _events(data).take(6)) _eventRow(event),
              ],
            ],
          ],
        ),
      ),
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

  // -------------------------------------------------------------------- 视图

  Widget _statusLine(Map<String, dynamic> d) {
    final runtime = _child(d, 'runtime');
    final leader = runtime['leader'] == true;
    final uptime = runtime['uptime_seconds'];
    final minutes = uptime is int ? (uptime ~/ 60) : null;
    return Row(
      children: [
        StatusDot(leader ? 'succeeded' : 'error', label: leader ? '主节点' : '从节点'),
        const SizedBox(width: s12),
        Text(
          minutes == null ? '云端状态未知' : (minutes < 1 ? '刚启动' : '已运行 $minutes 分钟'),
          style: tMeta(),
        ),
      ],
    );
  }

  Widget _tiles(Map<String, dynamic> d) {
    final tasks = _child(d, 'tasks');
    final devices = _child(d, 'devices');
    final tiles = <(String, Object?, Color?)>[
      ('执行中', tasks['active'], (tasks['active'] as int? ?? 0) > 0 ? Tone.good : null),
      ('待审批', _approvals(d).length, _approvals(d).isEmpty ? null : Tone.warn),
      ('异常', tasks['bad'], (tasks['bad'] as int? ?? 0) > 0 ? Tone.danger : null),
      ('设备在线', '${devices['online'] ?? 0}/${devices['total'] ?? 0}',
          (devices['online'] as int? ?? 0) > 0 ? Tone.good : Tone.warn),
    ];
    return Row(
      children: [
        for (final tile in tiles) ...[
          Expanded(child: _tile(tile.$1, '${tile.$2 ?? 0}', tile.$3)),
          if (tile != tiles.last) const SizedBox(width: s8),
        ],
      ],
    );
  }

  Widget _tile(String label, String value, Color? color) {
    return Container(
      padding: const EdgeInsets.symmetric(vertical: s12, horizontal: s8),
      decoration: BoxDecoration(
        color: Tone.surface,
        borderRadius: BorderRadius.circular(rCard),
        border: Border.all(color: Tone.hairline),
      ),
      child: Column(
        children: [
          Text(value,
              style: TextStyle(
                  fontSize: 22,
                  fontWeight: FontWeight.w600,
                  color: color ?? Tone.ink)),
          const SizedBox(height: s4),
          Text(label, style: tMeta().copyWith(fontSize: 11)),
        ],
      ),
    );
  }

  Widget _approvalRow(Map<String, dynamic> row) {
    final taskId = '${row['task_id'] ?? ''}';
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: CardBox(
        onTap: () => taskId.isEmpty ? _push(ApprovalsPage()) : _openTask(taskId),
        child: Row(
          children: [
            Icon(Icons.pending_actions_outlined, size: 16, color: Tone.warn),
            const SizedBox(width: s8),
            Expanded(
              child: Text('${row['user_input'] ?? taskId}',
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: tLabel().copyWith(color: Tone.ink2)),
            ),
            Icon(Icons.chevron_right, size: 16, color: Tone.muted),
          ],
        ),
      ),
    );
  }

  Widget _entries() {
    final entries = <(IconData, String, Widget)>[
      (Icons.forum_outlined, '对话', ChatPage()),
      (Icons.checklist_outlined, '任务', TasksPage()),
      (Icons.pending_actions_outlined, '审批', ApprovalsPage()),
      (Icons.memory_outlined, 'Agent', AgentsPage()),
      (Icons.devices_outlined, '设备', DevicesPage()),
      (Icons.dynamic_feed_outlined, 'Session', SessionsPage()),
      (Icons.bolt_outlined, '自动化', AutomationsPage()),
      (Icons.handyman_outlined, '工具', ToolsPage()),
      (Icons.build_outlined, '自维护', MaintenancePage()),
    ];
    return GridView.count(
      crossAxisCount: 3,
      shrinkWrap: true,
      physics: const NeverScrollableScrollPhysics(),
      mainAxisSpacing: s8,
      crossAxisSpacing: s8,
      childAspectRatio: 1.7,
      children: [
        for (final entry in entries)
          Pressable(
            onTap: () => _push(entry.$3),
            child: Container(
              decoration: BoxDecoration(
                color: Tone.surface,
                borderRadius: BorderRadius.circular(rCard),
                border: Border.all(color: Tone.hairline),
              ),
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Icon(entry.$1, size: 17, color: Tone.brass),
                  const SizedBox(height: s4),
                  Text(entry.$2, style: tMeta().copyWith(color: Tone.ink2)),
                ],
              ),
            ),
          ),
      ],
    );
  }

  Widget _taskBreakdown(Map<String, dynamic> d) {
    final byStatus = _child(d, 'tasks')['by_status'];
    if (byStatus is! Map || byStatus.isEmpty) {
      return Text('还没有任务。', style: tMeta());
    }
    final entries = byStatus.entries.toList()
      ..sort((a, b) => '${b.value}'.compareTo('${a.value}'));
    return CardBox(
      child: Wrap(
        spacing: s8,
        runSpacing: s8,
        children: [
          for (final entry in entries)
            TinyTag('${entry.key} ${entry.value}',
                color: '${entry.key}' == 'failed' || '${entry.key}' == 'partial'
                    ? Tone.danger
                    : null),
        ],
      ),
    );
  }

  Widget _agentList(Map<String, dynamic> d) {
    final items = _items(d, 'agents');
    final stats = _child(d, 'agents');
    if (items.isEmpty) return Text('没有注册 Agent。', style: tMeta());
    return CardBox(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          KV('启用', '${stats['enabled'] ?? 0}/${stats['total'] ?? items.length}'),
          if ((stats['error'] as int? ?? 0) > 0)
            KV('异常', '${stats['error']} 个', valueColor: Tone.danger),
          const SizedBox(height: s8),
          for (final agent in items.take(6))
            Padding(
              padding: const EdgeInsets.symmetric(vertical: s4),
              child: Row(
                children: [
                  StatusDot(
                    agent['status'] == 'error'
                        ? 'error'
                        : (agent['enabled'] == true ? 'succeeded' : 'idle'),
                  ),
                  const SizedBox(width: s8),
                  Expanded(
                    child: Text('${agent['name'] ?? agent['id']}',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: tLabel().copyWith(color: Tone.ink2)),
                  ),
                  TinyTag('${agent['adapter_type'] ?? ''}'),
                ],
              ),
            ),
        ],
      ),
    );
  }

  Widget _deviceList(Map<String, dynamic> d) {
    final items = _items(d, 'devices');
    if (items.isEmpty) return Text('没有执行器登记。', style: tMeta());
    return CardBox(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          for (final device in items.take(6))
            Padding(
              padding: const EdgeInsets.symmetric(vertical: s4),
              child: Row(
                children: [
                  StatusDot(device['online'] == true ? 'succeeded' : 'error'),
                  const SizedBox(width: s8),
                  Expanded(
                    child: Text('${device['name'] ?? device['hostname'] ?? ''}',
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: tLabel().copyWith(color: Tone.ink2)),
                  ),
                  Text('${device['platform'] ?? ''}', style: tMeta()),
                ],
              ),
            ),
        ],
      ),
    );
  }

  Widget _eventRow(Map<String, dynamic> event) {
    final level = '${event['level'] ?? 'info'}';
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: Row(
        children: [
          StatusDot(level == 'error' ? 'error' : (level == 'warn' ? 'warn' : 'succeeded')),
          const SizedBox(width: s8),
          Expanded(
            child: Text('${event['message'] ?? event['kind'] ?? ''}',
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
                style: tMeta()),
          ),
        ],
      ),
    );
  }

  // -------------------------------------------------------------------- 导航

  void _push(Widget page) {
    Navigator.of(context)
        .push(MaterialPageRoute(builder: (_) => page))
        .then((_) => _load(silent: true));
  }

  void _openChat() {
    if (!mounted) return;
    Navigator.of(context).push(MaterialPageRoute(builder: (_) => const ChatPage()));
  }

  /// 待审批项点击进任务详情（预留：列表里目前直接跳审批中心）。
  void _openTask(String taskId) {
    Navigator.of(context)
        .push(MaterialPageRoute(builder: (_) => TaskDetailPage(taskId: taskId)));
  }
}
