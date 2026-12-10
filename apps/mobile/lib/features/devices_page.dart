/// 设备：哪些机器在线、各自能干什么、派过哪些活。
///
/// 数据来自 `GET /api/devices`（DB 资料 + 进程内在线状态合并口径）。
/// 在线与否只看服务端此刻有没有连接，不看库里的 last_seen —— 那个会过期。
///
/// 交互照 iOS 的「disclosure 行」：点一下就地展开任务记录，不跳页。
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
    return IosPage(
      title: '设备',
      subtitle: _rows.isEmpty ? null : '$online/${_rows.length} 在线',
      onRefresh: _load,
      children: [
        if (_error != null) ErrBox(_error!, onRetry: _load),
        if (_loading && _rows.isEmpty)
          const Padding(
            padding: EdgeInsets.only(top: s32),
            child: Center(child: Spinner()),
          ),
        if (!_loading && _rows.isEmpty && _error == null)
          const EmptyState(
            '还没有设备登记',
            hint: '执行器连上服务端后会自动出现（executor --device-id ...）',
            icon: Icons.desktop_windows_outlined,
          ),
        if (_rows.isNotEmpty)
          ListGroup(
            header: '执行器',
            footer: '在线 = 服务端此刻有连接；离线不代表不能派活，执行器连回来就接。',
            children: [
              for (final row in _rows) _deviceRow(row),
            ],
          ),
      ],
    );
  }

  Widget _deviceRow(Map<String, dynamic> row) {
    final id = '${row['device_id'] ?? row['id'] ?? ''}';
    final online = row['online'] == true;
    final caps = (row['capabilities'] as List?) ?? const [];
    final open = _expanded == id;

    return Column(
      children: [
        ListRow(
          leading: SquircleIcon(
            Icons.desktop_windows,
            color: online ? SquircleIcon.teal : SquircleIcon.gray,
          ),
          title: '${row['name'] ?? id}',
          subtitle: [
            '${row['platform'] ?? '—'}',
            '${row['hostname'] ?? '—'}',
            online ? '在线' : '离线',
          ].join(' · '),
          trailing: AnimatedRotation(
            turns: open ? 0.25 : 0,
            duration: const Duration(milliseconds: 200),
            child: const Chevron(),
          ),
          onTap: () => _toggle(id),
        ),
        if (open)
          Padding(
            padding: const EdgeInsets.fromLTRB(s16, 0, s16, 14),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                KV('最近心跳', '${row['last_seen_at'] ?? '—'}'),
                if (caps.isNotEmpty) ...[
                  const SizedBox(height: s8),
                  Wrap(
                    spacing: 6,
                    runSpacing: 6,
                    children: [
                      for (final cap in caps.take(6))
                        TinyTag('${(cap as Map)['name'] ?? cap}'),
                    ],
                  ),
                ],
                const SizedBox(height: s12),
                _deviceTasks(id),
              ],
            ),
          ),
      ],
    );
  }

  Widget _deviceTasks(String id) {
    final rows = _tasks[id];
    if (rows == null) {
      return const Padding(
        padding: EdgeInsets.symmetric(vertical: 6),
        child: Spinner(size: 16),
      );
    }
    if (rows.isEmpty) {
      return Text('这台设备还没有执行记录。', style: tLabel().copyWith(color: Tone.muted));
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('在这台设备上跑过的任务',
            style: tCaption().copyWith(color: Tone.muted)),
        const SizedBox(height: 6),
        for (final task in rows.take(10))
          Pressable(
            onTap: () {
              final taskId = '${task['task_id'] ?? task['id'] ?? ''}';
              if (taskId.isEmpty) return;
              Navigator.of(context).push(MaterialPageRoute(
                  builder: (_) => TaskDetailPage(taskId: taskId)));
            },
            shrink: false,
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 7),
              child: Row(
                children: [
                  Expanded(
                    child: Text(
                      '${task['user_input'] ?? task['task_id'] ?? ''}',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: tBody().copyWith(color: Tone.ink2),
                    ),
                  ),
                  const SizedBox(width: s8),
                  Text(
                    statusLabelOf('${task['status'] ?? ''}'),
                    style: tCaption().copyWith(
                      color: statusColor('${task['status'] ?? ''}'),
                    ),
                  ),
                ],
              ),
            ),
          ),
      ],
    );
  }

  /// 设备任务行只需要一个短状态词，缺省就显示原始值。
  String statusLabelOf(String status) {
    if (status.isEmpty) return '—';
    return status;
  }
}
