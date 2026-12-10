/// 任务列表：最近做的事，按状态过滤。
///
/// 版式照 Figma Make：顶部筛选胶囊 + 一条任务一张玻璃卡
/// （状态图标块 / 标题 / 编号·时间 / 状态与风险胶囊）。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/models.dart';
import '../main.dart';
import 'task_detail_page.dart';

class TasksPage extends StatefulWidget {
  const TasksPage({super.key});

  @override
  State<TasksPage> createState() => _TasksPageState();
}

class _TasksPageState extends State<TasksPage> {
  List<TaskSummary> _tasks = [];
  String? _status;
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
      final tasks = await api.tasks(status: _status);
      if (!mounted) return;
      setState(() {
        _tasks = tasks;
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

  /// 筛选顺序，和 `_status` 一一对应。
  static const _filters = <String?, String>{
    null: '全部',
    'awaiting_approval': '待审批',
    'running': '执行中',
    'succeeded': '完成',
  };

  @override
  Widget build(BuildContext context) {
    final labels = _filters.values.toList();
    final keys = _filters.keys.toList();
    final index = keys.indexOf(_status);

    return IosPage(
      title: '任务',
      subtitle: _tasks.isEmpty ? '还没有任务' : '${_tasks.length} 个任务',
      onRefresh: _load,
      actions: [HeaderAction(icon: Icons.search, onTap: () => _showSearchHint())],
      children: [
        Padding(
          padding: const EdgeInsets.only(bottom: s14),
          child: FilterChips(
            labels: labels,
            index: index < 0 ? 0 : index,
            onChanged: (i) {
              setState(() => _status = keys[i]);
              _load();
            },
          ),
        ),
        if (_error != null) ErrBox(_error!, onRetry: _load),
        if (_loading && _tasks.isEmpty)
          const Padding(
            padding: EdgeInsets.only(top: s32),
            child: Center(child: Spinner()),
          ),
        if (!_loading && _tasks.isEmpty && _error == null)
          const GlassCard(
            child: EmptyState(
              '还没有任务',
              hint: '去「对话」里说一句想让她做的事。',
              icon: Icons.checklist_outlined,
            ),
          ),
        for (var i = 0; i < _tasks.length; i++)
          StaggeredFadeIn(index: i, child: _taskCard(_tasks[i])),
      ],
    );
  }

  void _showSearchHint() {
    ScaffoldMessenger.of(context).showSnackBar(
      const SnackBar(content: Text('跨会话搜索在「更多 → 跨会话搜索」里')),
    );
  }

  Widget _taskCard(TaskSummary task) {
    final color = statusColor(task.status);
    final risky = task.risk != 'low';
    return GlassCard(
      margin: const EdgeInsets.only(bottom: s10),
      padding: const EdgeInsets.fromLTRB(s12, s12, s12, s12),
      onTap: () async {
        await Navigator.of(context).push(
          MaterialPageRoute<void>(
            builder: (_) => TaskDetailPage(taskId: task.id),
          ),
        );
        _load();
      },
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          IconChip(_iconFor(task.status), color: color, size: 36),
          const SizedBox(width: s12),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Expanded(
                      child: Text(
                        task.title,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: tTitle3().copyWith(height: 1.35),
                      ),
                    ),
                    const SizedBox(width: 4),
                    const Chevron(),
                  ],
                ),
                const SizedBox(height: 3),
                Text(
                  '${task.id} · ${shortTime(task.createdAt)}',
                  style: tMeta(),
                ),
                const SizedBox(height: 8),
                Wrap(
                  spacing: 5,
                  runSpacing: 5,
                  children: [
                    TintedPill(statusLabel(task.status), color: color),
                    if (risky)
                      TintedPill(
                        task.risk == 'high' ? '高风险' : '中风险',
                        color: task.risk == 'high' ? Tone.danger : Tone.warn,
                      ),
                  ],
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  IconData _iconFor(String status) {
    switch (status) {
      case 'succeeded':
        return Icons.check_rounded;
      case 'running':
      case 'planning':
        return Icons.show_chart;
      case 'failed':
      case 'error':
      case 'timeout':
        return Icons.close_rounded;
      case 'awaiting_approval':
      case 'blocked':
        return Icons.schedule;
      default:
        return Icons.schedule;
    }
  }
}
