/// Session：Agent 运行时会话的列表与状态机操作。
///
/// 服务端 `/api/sessions/{id}/{action}` 只认六个动作
/// （pause / resume / interrupt / end / handoff / takeback），
/// 这里按当前状态只亮合法按钮 —— 让用户点出 409 是最差的设计。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../main.dart';

class SessionsPage extends StatefulWidget {
  const SessionsPage({super.key});

  @override
  State<SessionsPage> createState() => _SessionsPageState();
}

class _SessionsPageState extends State<SessionsPage> {
  List<Map<String, dynamic>> _rows = const [];
  bool _loading = true;
  String? _error;
  String? _busyId;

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
      final rows = await api.sessions();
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

  Future<void> _act(String id, String action) async {
    setState(() => _busyId = id);
    try {
      await api.sessionAction(id, action);
      if (!mounted) return;
      await _load();
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '操作失败（$action）：$exc');
    } finally {
      if (mounted) setState(() => _busyId = null);
    }
  }

  /// 状态 → 合法动作。状态机在服务端，这里只是别让用户白点。
  ///
  /// 状态值取自 `SessionStatus`：active / paused / handed_off / ended / interrupted。
  /// 之前这里写成 `handoff`，人工接管中的会话就永远不亮「收回」—— 名字必须对齐枚举。
  static List<String> _actionsFor(String state) {
    switch (state) {
      case 'active':
        return const ['pause', 'interrupt', 'end'];
      case 'paused':
        return const ['resume', 'end'];
      case 'handed_off':
        return const ['takeback', 'end'];
      case 'ended':
      case 'interrupted':
        return const [];
      default:
        return const ['pause', 'end'];
    }
  }

  static String _label(String action) {
    const map = {
      'pause': '暂停',
      'resume': '恢复',
      'interrupt': '打断',
      'end': '结束',
      'handoff': '交人工',
      'takeback': '收回',
    };
    return map[action] ?? action;
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Session'),
        actions: [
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
              const EmptyState('没有运行中的 Session',
                  hint: 'Agent 执行任务时会自动建会话；这里能看到状态并暂停/恢复。'),
            for (final row in _rows) _sessionCard(row),
          ],
        ),
      ),
    );
  }

  Widget _sessionCard(Map<String, dynamic> row) {
    final id = '${row['id'] ?? row['session_id'] ?? ''}';
    final state = '${row['state'] ?? row['status'] ?? '—'}';
    final actions = _actionsFor(state);
    final busy = _busyId == id;

    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: CardBox(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text('${row['agent_id'] ?? row['title'] ?? id}',
                      style: tLabel().copyWith(fontSize: 15, color: Tone.ink),
                      overflow: TextOverflow.ellipsis),
                ),
                TinyTag(state,
                    color: state == 'active' || state == 'running'
                        ? Tone.good
                        : null),
              ],
            ),
            const SizedBox(height: s8),
            KV('会话', id),
            if (row['native_session_id'] != null)
              KV('原生 ID', '${row['native_session_id']}'),
            if (row['workspace_id'] != null)
              KV('工作区', '${row['workspace_id']}'),
            KV('任务', '${row['task_id'] ?? '—'}'),
            if (actions.isNotEmpty) ...[
              const SizedBox(height: s12),
              Wrap(
                spacing: s8,
                runSpacing: s8,
                children: [
                  for (final action in actions)
                    GhostButton(
                      busy ? '处理中…' : _label(action),
                      danger: action == 'end' || action == 'interrupt',
                      onPressed: busy ? null : () => _act(id, action),
                    ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
