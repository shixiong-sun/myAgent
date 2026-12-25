/// 待审批：高风险子任务与需要整体确认的旧式执行方案。
///
/// 普通任务自动执行；高风险操作会在执行前暂停，用户可进入任务详情逐项批准。
///
/// 数据取 `/api/overview` 的 approvals（服务端口径：只列 AWAITING_APPROVAL）。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../main.dart';
import 'task_detail_page.dart';

class ApprovalsPage extends StatefulWidget {
  const ApprovalsPage({super.key});

  @override
  State<ApprovalsPage> createState() => _ApprovalsPageState();
}

class _ApprovalsPageState extends State<ApprovalsPage> {
  List<Map<String, dynamic>> _rows = const [];
  bool _loading = true;
  String? _error;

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
      final data = await api.overview();
      if (!mounted) return;
      setState(() {
        _rows = (data['approvals'] as List? ?? const [])
            .whereType<Map<String, dynamic>>()
            .toList();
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

  Future<void> _openTask(String taskId) async {
    await Navigator.of(context).push(
      MaterialPageRoute(builder: (_) => TaskDetailPage(taskId: taskId)),
    );
    if (mounted) await _load();
  }

  @override
  Widget build(BuildContext context) {
    return IosPage(
      title: '待审批',
      subtitle: _rows.isEmpty ? '当前没有待审批任务' : '${_rows.length} 项等待确认',
      onRefresh: _load,
      children: [
        if (_error != null) ErrBox(_error!, onRetry: _load),
        if (_loading && _rows.isEmpty)
          const Padding(
            padding: EdgeInsets.only(top: s32),
            child: Center(child: Spinner()),
          ),
        if (!_loading && _rows.isEmpty)
          const EmptyState(
            '当前没有待审批任务',
            hint: '普通任务会自动执行；涉及删除、部署、权限或密钥变更等高风险操作时，需要先确认。',
            icon: Icons.check_circle_outline,
          ),
        for (var i = 0; i < _rows.length; i++)
          StaggeredFadeIn(index: i, child: _card(_rows[i])),
      ],
    );
  }

  Widget _card(Map<String, dynamic> row) {
    final taskId = '${row['task_id'] ?? ''}';
    return Padding(
      padding: const EdgeInsets.only(bottom: s12),
      child: CardBox(
        onTap: taskId.isEmpty ? null : () => _openTask(taskId),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const SquircleIcon(
                  Icons.hourglass_top_outlined,
                  color: SquircleIcon.orange,
                ),
                const SizedBox(width: s12),
                Expanded(
                  child: Text(
                    '${row['user_input'] ?? '（无输入）'}',
                    maxLines: 3,
                    overflow: TextOverflow.ellipsis,
                    style: tCallout().copyWith(fontWeight: FontWeight.w500),
                  ),
                ),
              ],
            ),
            const SizedBox(height: s12),
            Row(
              children: [
                Text('任务', style: tLabel().copyWith(color: Tone.muted)),
                const SizedBox(width: s8),
                Expanded(
                  child: Text(
                    taskId,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: numStyle.copyWith(color: Tone.ink2),
                  ),
                ),
                const TintedPill('等待确认', color: Tone.brass),
              ],
            ),
            const SizedBox(height: s8),
            Text(
              '打开任务详情，批准整份方案或逐项确认高风险子任务。',
              style: tCaption(),
            ),
          ],
        ),
      ),
    );
  }
}
