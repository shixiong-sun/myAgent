/// 设备：哪些机器在线、各自能干什么、派过哪些活。
///
/// 数据来自 `GET /api/devices`（DB 资料 + 进程内在线状态合并口径）。
/// 在线与否只看服务端此刻有没有连接，不看库里的 last_seen —— 那个会过期。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../main.dart';
import 'task_detail_page.dart';

class DevicesPage extends StatefulWidget {
  const DevicesPage({super.key});

  @override
  State<DevicesPage> createState() => _DevicesPageState();
}

class _DevicesPageState extends State<DevicesPage> {
  List<Map<String, dynamic>> _rows = const [];
  bool _loading = true;
  String? _error;

  /// 展开中的设备 → 它的任务列表（懒加载，只拉点过的那台）。
  final Map<String, List<Map<String, dynamic>>> _tasks = {};
  String? _expanded;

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
      final rows = await api.devices();
      if (!mounted) return;
      setState(() {
        _rows = rows;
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

  Future<void> _toggle(String id) async {
    if (_expanded == id) {
      setState(() => _expanded = null);
      return;
    }
    setState(() => _expanded = id);
    if (_tasks.containsKey(id)) return;
    try {
      final rows = await api.deviceTasks(id);
      if (!mounted) return;
      setState(() => _tasks[id] = rows);
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _error = '设备任务加载失败：$exc';
        _expanded = null;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final online = _rows.where((e) => e['online'] == true).length;
    return Scaffold(
      appBar: AppBar(
        title: const Text('设备'),
        actions: [
          Padding(
            padding: const EdgeInsets.only(right: s16),
            child: Center(
              child: Text('$online/${_rows.length} 在线',
                  style: tMeta().copyWith(
                      color: online > 0 ? Tone.good : Tone.warn)),
            ),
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
            if (_loading && _rows.isEmpty)
              const Padding(
                padding: EdgeInsets.only(top: s32),
                child: Center(child: CircularProgressIndicator()),
              ),
            if (!_loading && _rows.isEmpty)
              const EmptyState('还没有设备登记',
                  hint: '执行器连上服务端后会自动出现（executor --device-id ...）'),
            for (final row in _rows) _deviceCard(row),
          ],
        ),
      ),
    );
  }

  Widget _deviceCard(Map<String, dynamic> row) {
    final id = '${row['device_id'] ?? row['id'] ?? ''}';
    final online = row['online'] == true;
    final caps = (row['capabilities'] as List?) ?? const [];
    final lastSeen = row['last_seen_at'] == null ? '—' : '${row['last_seen_at']}';
    final open = _expanded == id;

    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: CardBox(
        onTap: () => _toggle(id),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                StatusDot(online ? 'succeeded' : 'error',
                    label: online ? '在线' : '离线'),
                const SizedBox(width: s8),
                Expanded(
                  child: Text('${row['name'] ?? id}',
                      style: tLabel().copyWith(
                          fontSize: 15, color: Tone.ink),
                      overflow: TextOverflow.ellipsis),
                ),
                Icon(open ? Icons.expand_less : Icons.expand_more,
                    size: 18, color: Tone.muted),
              ],
            ),
            const SizedBox(height: s8),
            KV('平台', '${row['platform'] ?? '—'}'),
            KV('主机名', '${row['hostname'] ?? '—'}'),
            KV('最近心跳', lastSeen),
            if (caps.isNotEmpty) ...[
              const SizedBox(height: s8),
              Wrap(
                spacing: s8,
                runSpacing: s8,
                children: [
                  for (final cap in caps.take(6))
                    TinyTag('${(cap as Map)['name'] ?? cap}'),
                ],
              ),
            ],
            if (open) ...[
              const SizedBox(height: s12),
              _deviceTasks(id),
            ],
          ],
        ),
      ),
    );
  }

  Widget _deviceTasks(String id) {
    final rows = _tasks[id];
    if (rows == null) {
      return Text('加载中…', style: tMeta());
    }
    if (rows.isEmpty) {
      return Text('这台设备还没有执行记录。', style: tMeta());
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('在这台设备上跑过的任务', style: tMeta().copyWith(fontSize: 12)),
        const SizedBox(height: s8),
        for (final task in rows.take(10))
          Pressable(
            onTap: () {
              final taskId = '${task['task_id'] ?? task['id'] ?? ''}';
              if (taskId.isEmpty) return;
              Navigator.of(context).push(MaterialPageRoute(
                  builder: (_) => TaskDetailPage(taskId: taskId)));
            },
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: s4),
              child: Row(
                children: [
                  Expanded(
                    child: Text(
                      '${task['user_input'] ?? task['task_id'] ?? ''}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: tLabel().copyWith(color: Tone.ink2),
                    ),
                  ),
                  const SizedBox(width: s8),
                  TinyTag('${task['status'] ?? '—'}'),
                ],
              ),
            ),
          ),
      ],
    );
  }
}
