/// 任务列表：最近做的事，按状态过滤。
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

  static const _filters = <String?, String>{
    null: '全部',
    'awaiting_approval': '待审批',
    'running': '执行中',
    'cancelling': '正在取消',
    'succeeded': '完成',
  };

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('任务'),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: _load,
            icon: const Icon(Icons.refresh, size: 20),
          ),
        ],
      ),
      body: Column(
        children: [
          SingleChildScrollView(
            scrollDirection: Axis.horizontal,
            padding: const EdgeInsets.symmetric(horizontal: s16, vertical: s4),
            child: Row(
              children: [
                for (final entry in _filters.entries)
                  Padding(
                    padding: const EdgeInsets.only(right: s8),
                    child: ChoiceChip(
                      label: Text(entry.value,
                          style: TextStyle(
                            fontSize: 13,
                            color: _status == entry.key ? Tone.ink : Tone.muted,
                          )),
                      selected: _status == entry.key,
                      showCheckmark: false,
                      backgroundColor: Colors.transparent,
                      selectedColor: Tone.surfaceHigh,
                      side: BorderSide(
                        color: _status == entry.key ? Tone.muted : Tone.hairline,
                      ),
                      onSelected: (_) {
                        setState(() => _status = entry.key);
                        _load();
                      },
                    ),
                  ),
              ],
            ),
          ),
          if (_error != null)
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: s16),
              child: ErrBox(_error!, onRetry: _load),
            ),
          Expanded(
            child: _loading && _tasks.isEmpty
                ? const Center(
                    child: SizedBox(
                      width: 18,
                      height: 18,
                      child: CircularProgressIndicator(
                        strokeWidth: 2,
                        color: Tone.muted,
                      ),
                    ),
                  )
                : Stack(
                    children: [
                      RefreshIndicator(
                        color: Tone.brass,
                        backgroundColor: Tone.surface,
                        onRefresh: _load,
                        child: _tasks.isEmpty
                            ? ListView(
                                children: const [
                                  EmptyState('还没有任务',
                                      hint: '去「对话」里说一句想让她做的事。'),
                                ],
                              )
                            : ListView.builder(
                                padding:
                                    const EdgeInsets.fromLTRB(s16, s8, s16, s24),
                                itemCount: _tasks.length,
                                itemBuilder: (context, index) =>
                                    StaggeredFadeIn(
                                  // key 绑任务 id：只有新出现的行才播入场，滚动回来不重播
                                  key: ValueKey(_tasks[index].id),
                                  index: index,
                                  child: _taskRow(_tasks[index]),
                                ),
                              ),
                      ),
                      // 顶部渐隐：列表滚到筛选条下面时自然淡出，
                      // 比一条硬分割线更像「内容还在下面继续」
                      Positioned(
                        top: 0,
                        left: 0,
                        right: 0,
                        child: IgnorePointer(
                          child: Container(
                            height: 14,
                            decoration: BoxDecoration(
                              gradient: LinearGradient(
                                begin: Alignment.topCenter,
                                end: Alignment.bottomCenter,
                                colors: [
                                  Tone.bg,
                                  Tone.bg.withValues(alpha: 0),
                                ],
                              ),
                            ),
                          ),
                        ),
                      ),
                    ],
                  ),
          ),
        ],
      ),
    );
  }

  Widget _taskRow(TaskSummary task) {
    return CardBox(
      flat: true,
      // Hero tag 与详情页一致：点开时卡片从原位长成整页，而不是凭空换屏
      heroTag: 'task-${task.id}',
      onTap: () async {
        await Navigator.of(context).push(
          MaterialPageRoute(builder: (_) => TaskDetailPage(taskId: task.id)),
        );
        _load();
      },
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(child: Text(task.title, style: tBody().copyWith(fontSize: 15))),
              const SizedBox(width: s8),
              StatusDot(task.status, label: statusLabel(task.status)),
            ],
          ),
          const SizedBox(height: s4),
          Row(
            children: [
              Text(task.id, style: numStyle.copyWith(fontSize: 11, color: Tone.muted)),
              const SizedBox(width: s8),
              Text(shortTime(task.createdAt), style: tMeta()),
              const Spacer(),
              if (task.risk != 'low')
                TinyTag(task.risk == 'high' ? '高风险' : '中等风险',
                    color: task.risk == 'high' ? Tone.danger : Tone.warn),
            ],
          ),
        ],
      ),
    );
  }
}
