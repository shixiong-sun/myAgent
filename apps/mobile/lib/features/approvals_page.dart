/// 历史待批（只读）：升级前遗留的、卡在人工闸门的任务。
///
/// 全局免审批后，新任务创建即自动执行，不再经过人工闸门；
/// 本页只保留历史记录的查询能力，不再提供「批准 / 驳回」操作。
/// 需要处理历史遗留任务时，走 API 或 Web 控制台。
///
/// 数据仍取 `/api/overview` 的 approvals（服务端口径：只列 AWAITING_APPROVAL）。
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

  @override
  Widget build(BuildContext context) {
    return IosPage(
      title: '历史待批',
      subtitle: _rows.isEmpty ? '没有遗留任务' : '${_rows.length} 条历史遗留',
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
            '没有历史遗留的待审批任务',
            hint: '新任务创建后自动执行，不再需要人工审批。此页仅用于查询升级前遗留的任务。',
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
        onTap: taskId.isEmpty
            ? null
            : () => Navigator.of(context).push(MaterialPageRoute(
                builder: (_) => TaskDetailPage(taskId: taskId))),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const SquircleIcon(
                  Icons.history_outlined,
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
                const TintedPill('历史遗留', color: Tone.muted),
              ],
            ),
            const SizedBox(height: s8),
            Text(
              '新任务已自动执行，此记录仅作历史查询。',
              style: tCaption(),
            ),
          ],
        ),
      ),
    );
  }
}
