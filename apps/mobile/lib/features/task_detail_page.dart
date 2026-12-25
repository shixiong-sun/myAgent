/// 任务详情：子任务 / 运行记录 / 汇总报告 / 日志，四个切页。
library;

import 'dart:async';

import 'package:material_ui/material_ui.dart';
import 'package:flutter_markdown/flutter_markdown.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/api.dart';
import '../core/models.dart';
import '../main.dart';

/// 任务主体的那一份（列表里的摘要不够用）。
class _TaskDetail {
  _TaskDetail({
    required this.id,
    required this.title,
    required this.userInput,
    required this.status,
    required this.planHash,
    this.planTitle,
    this.planSteps = const [],
    this.workingDirectory,
    this.error = '',
  });

  final String id;
  final String title;
  final String userInput;
  final String status;
  final String planHash;
  final String? planTitle;
  final List<String> planSteps;
  final String? workingDirectory;
  final String error;

  bool get awaiting => status == 'awaiting_approval';
  bool get terminal => const {
        'succeeded',
        'partial',
        'failed',
        'rejected',
        'cancelled',
      }.contains(status);

  /// 失败/部分完成的任务可以手动重跑（已成功没必要，进行中应先取消）。
  bool get retryable => status == 'failed' || status == 'partial';
}

class TaskDetailPage extends StatefulWidget {
  const TaskDetailPage({super.key, required this.taskId});

  final String taskId;

  @override
  State<TaskDetailPage> createState() => _TaskDetailPageState();
}

class _TaskDetailPageState extends State<TaskDetailPage> {
  _TaskDetail? _task;
  List<Subtask> _subtasks = [];
  List<AgentRun> _runs = [];
  String? _report;
  final List<Map<String, dynamic>> _logs = [];
  bool _logsLoading = false;
  bool _logsHasMore = true;
  final List<BusEvent> _live = [];
  StreamSubscription<BusEvent>? _sub;
  Timer? _poll;
  bool _loading = true;
  bool _busy = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
    // 事件流负责「立刻看到」；轮询兜底「事件流断了也还能更新」
    _sub = api.eventStream(Paths.taskEvents(widget.taskId)).listen(
      (event) {
        if (!mounted) return;
        setState(() => _live.add(event));
        _load(silent: true);
      },
      onError: (_) {},
      cancelOnError: true,
    );
    _poll = Timer.periodic(const Duration(seconds: 12), (_) {
      if (_task?.terminal != true) _load(silent: true);
    });
  }

  @override
  void dispose() {
    _sub?.cancel();
    _poll?.cancel();
    super.dispose();
  }

  Future<void> _load({bool silent = false}) async {
    if (!silent) setState(() => _loading = true);
    try {
      final json = await api.get(Paths.task(widget.taskId)) as Map<String, dynamic>;
      final plan = json['plan'] as Map<String, dynamic>?;
      final detail = _TaskDetail(
        id: '${json['id']}',
        title: '${json['title'] ?? ''}',
        userInput: '${json['user_input'] ?? ''}',
        status: '${json['status'] ?? ''}',
        planHash: '${json['plan_hash'] ?? ''}',
        planTitle: plan?['title'] as String?,
        planSteps: ((plan?['steps'] as List?) ?? const [])
            .map((e) => '${(e as Map)['title'] ?? ''}')
            .where((e) => e.isNotEmpty)
            .toList(),
        workingDirectory: json['working_directory'] as String?,
        error: '${json['error'] ?? ''}',
      );

      final results = await Future.wait([
        api.subtasks(widget.taskId),
        api.runs(widget.taskId),
      ]);

      String? report = _report;
      if (detail.terminal) {
        report = await api.report(widget.taskId);
      }

      if (!mounted) return;
      setState(() {
        _task = detail;
        _subtasks = results[0] as List<Subtask>;
        _runs = results[1] as List<AgentRun>;
        _report = report;
        _loading = false;
        _error = null;
      });
      await _loadLogs();
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _error = '$exc';
        _loading = false;
      });
    }
  }

  /// 按日志 id 游标补下一页；新日志也从当前最后一条之后追加。
  Future<void> _loadLogs() async {
    if (_logsLoading) return;
    setState(() => _logsLoading = true);
    try {
      final afterId = _logs.isEmpty
          ? 0
          : int.tryParse('${_logs.last['id']}') ?? 0;
      final rows = await api.logs(
        widget.taskId,
        limit: 200,
        afterId: afterId,
      );
      if (!mounted) return;
      setState(() {
        final seen = _logs.map((row) => '${row['id']}').toSet();
        _logs.addAll(
          rows.where((row) => !seen.contains('${row['id']}')),
        );
        _logsHasMore = rows.length == 200;
        _logsLoading = false;
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _logsLoading = false;
        _error = '日志加载失败：$exc';
      });
    }
  }

  /// 手动重跑：未完成子任务重新执行，已完成的保留。
  Future<void> _retry() async {
    setState(() => _busy = true);
    try {
      final message = await api.retryTask(widget.taskId);
      await _load();
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));
      }
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _cancel() async {
    setState(() => _busy = true);
    try {
      await api.cancelTask(widget.taskId);
      await _load();
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _approveTask() async {
    setState(() => _busy = true);
    try {
      await api.approveTask(
        widget.taskId,
        planHash: _task?.planHash.isNotEmpty == true ? _task!.planHash : null,
      );
      await _load();
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('方案已批准，任务开始执行')),
        );
      }
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _rejectTask() async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: const Text('拒绝这份方案？'),
        content: const Text('拒绝后任务不会执行。'),
        actions: [
          GhostButton('返回', onPressed: () => Navigator.of(dialogContext).pop(false)),
          PrimaryButton('确认拒绝', onPressed: () => Navigator.of(dialogContext).pop(true)),
        ],
      ),
    );
    if (confirmed != true || !mounted) return;
    setState(() => _busy = true);
    try {
      await api.rejectTask(widget.taskId, comment: '用户在手机端拒绝');
      await _load();
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _approveSubtask(Subtask subtask) async {
    setState(() => _busy = true);
    try {
      final message = await api.approveSubtask(widget.taskId, subtask.id);
      await _load();
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));
      }
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final task = _task;
    return DefaultTabController(
      length: 4,
      child: Scaffold(
        appBar: AppBar(
          title: Text(task?.title ?? '任务', overflow: TextOverflow.ellipsis),
          actions: [
            IconButton(
              tooltip: '刷新',
              onPressed: () => _load(),
              icon: const Icon(Icons.refresh, size: 20),
            ),
          ],
          bottom: TabBar(
            labelColor: Tone.ink,
            unselectedLabelColor: Tone.muted,
            indicatorColor: Tone.brass,
            labelStyle: TextStyle(fontSize: 13),
            dividerColor: Tone.hairline,
            tabs: [
              Tab(text: '子任务'),
              Tab(text: '运行'),
              Tab(text: '报告'),
              Tab(text: '日志'),
            ],
          ),
        ),
        extendBodyBehindAppBar: true,
        body: GlowBackground(
          child: _loading && task == null
            ? const Center(child: Spinner())
            : SafeArea(
                bottom: false,
                child: Column(
                children: [
                  _header(task),
                  if (_error != null)
                    Padding(
                      padding: const EdgeInsets.symmetric(horizontal: s16),
                      child: ErrBox(_error!, onRetry: _load),
                    ),
                  Expanded(
                    child: TabBarView(
                      children: [
                        _subtasksTab(),
                        _runsTab(),
                        _reportTab(),
                        _logsTab(),
                      ],
                    ),
                  ),
                ],
              ),
              ),
        ),
      ),
    );
  }

  Widget _header(_TaskDetail? task) {
    if (task == null) return const SizedBox.shrink();
    // 与任务列表的卡片共用 Hero tag：点开时从原位长成整页，返回时缩回去
    return Hero(
      tag: 'task-${task.id}',
      transitionOnUserGestures: true,
      child: GlassCard(
      margin: const EdgeInsets.fromLTRB(s16, s8, s16, 0),
      padding: const EdgeInsets.all(s14),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              StatusDot(task.status, label: statusLabel(task.status)),
              const SizedBox(width: s12),
              Text(task.id, style: numStyle.copyWith(fontSize: 11, color: Tone.muted)),
            ],
          ),
          const SizedBox(height: s8),
          Text(task.userInput, style: tLabel()),
          if (task.workingDirectory != null) ...[
            const SizedBox(height: s4),
            Text('工作目录 ${task.workingDirectory}', style: tMeta()),
          ],
          if (task.error.isNotEmpty) ...[
            const SizedBox(height: s4),
            Text(task.error, style: tMeta().copyWith(color: Tone.danger)),
          ],
          if (_live.isNotEmpty) ...[
            const SizedBox(height: s8),
            Text(
              _live.last.message.isEmpty ? _live.last.kind : _live.last.message,
              style: tMeta().copyWith(color: Tone.brass),
            ),
          ],
          const SizedBox(height: s12),
          if (task.awaiting && _subtasks.isEmpty) ...[
            Text('该方案包含高风险操作，批准后才会开始执行。', style: tMeta()),
            const SizedBox(height: s8),
            Row(
              children: [
                Expanded(
                  child: PrimaryButton(
                    _busy ? '批准中…' : '批准方案',
                    busy: _busy,
                    onPressed: _busy ? null : _approveTask,
                  ),
                ),
                const SizedBox(width: s8),
                Expanded(
                  child: GhostButton(
                    '拒绝方案',
                    danger: true,
                    onPressed: _busy ? null : _rejectTask,
                  ),
                ),
              ],
            ),
            const SizedBox(height: s8),
          ] else if (task.awaiting && _subtasks.any((s) => s.pendingApproval)) ...[
            Text(
              '有 ${_subtasks.where((s) => s.pendingApproval).length} 个高风险子任务等待确认，请在下方逐项批准。',
              style: tMeta().copyWith(color: Tone.brass),
            ),
            const SizedBox(height: s8),
          ],
          Row(
            children: [
              if (!task.terminal)
                Expanded(
                  child: GhostButton(
                    '取消任务',
                    danger: true,
                    onPressed: _busy ? null : _cancel,
                  ),
                ),
              if (task.retryable) ...[
                const SizedBox(width: s8),
                Expanded(
                  child: PrimaryButton(
                    _busy ? '重跑中…' : '重新运行',
                    busy: _busy,
                    onPressed: _busy ? null : _retry,
                  ),
                ),
              ],
            ],
          ),
        ],
      ),
      ),
    );
  }

  Widget _subtasksTab() {
    if (_subtasks.isEmpty) {
      return ListView(
        children: const [
          EmptyState('还没有子任务', hint: '方案可能还在规划，稍等刷新。'),
        ],
      );
    }
    return ListView(
      padding: const EdgeInsets.fromLTRB(s16, s12, s16, 32),
      children: [
        if (_task?.planTitle != null && _task!.planTitle!.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(bottom: s8),
            child: Text('方案：${_task!.planTitle}', style: tMeta()),
          ),
        for (final subtask in _subtasks) _subtaskCard(subtask),
      ],
    );
  }

  Widget _subtaskCard(Subtask subtask) {
    return CardBox(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              SizedBox(
                width: 34,
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    // 进度条：完成时从 10px 长到 20px（带一点回弹），
                    // 读起来是「这一格真的做完了」，而不是颜色突然变绿
                    AnimatedContainer(
                      duration: const Duration(milliseconds: 360),
                      curve: Curves.easeOutBack,
                      width: 2,
                      height: subtask.status == 'completed' ? 20 : 10,
                      margin: const EdgeInsets.only(top: 3, right: 6),
                      decoration: BoxDecoration(
                        color: statusColor(subtask.status).withValues(
                          alpha: subtask.status == 'completed' ? 0.85 : 0.4,
                        ),
                        borderRadius: BorderRadius.circular(1),
                      ),
                    ),
                    Text('s${subtask.seq}',
                        style: numStyle.copyWith(color: Tone.muted)),
                  ],
                ),
              ),
              Expanded(child: Text(subtask.title, style: tBody().copyWith(fontSize: 15))),
              const SizedBox(width: s8),
              StatusDot(subtask.status, label: statusLabel(subtask.status)),
            ],
          ),
          const SizedBox(height: s8),
          Row(
            children: [
              TinyTag(subtask.capability),
              if (subtask.agentId != null) ...[
                const SizedBox(width: s4),
                TinyTag(subtask.agentId!),
              ],
              if (subtask.duration.isNotEmpty) ...[
                const SizedBox(width: s4),
                TinyTag(subtask.duration),
              ],
            ],
          ),
          if (subtask.description.isNotEmpty) ...[
            const SizedBox(height: s8),
            Text(subtask.description, style: tLabel()),
          ],
          if (subtask.resultSummary.isNotEmpty) ...[
            const SizedBox(height: s8),
            Text(subtask.resultSummary, style: tMeta().copyWith(color: Tone.ink2)),
          ],
          if (subtask.error != null && subtask.error!.isNotEmpty) ...[
            const SizedBox(height: s8),
            Text(subtask.error!, style: tMeta().copyWith(color: Tone.danger)),
          ],
          if (subtask.pendingApproval) ...[
            const SizedBox(height: s12),
            Text(
              '高风险操作：执行前需要你的确认。',
              style: tCaption().copyWith(color: Tone.brass),
            ),
            const SizedBox(height: s8),
            PrimaryButton(
              _busy ? '处理中…' : '批准此步骤',
              busy: _busy,
              onPressed: _busy ? null : () => _approveSubtask(subtask),
            ),
          ],
        ],
      ),
    );
  }

  Widget _runsTab() {
    if (_runs.isEmpty) {
      return ListView(
        children: const [
          EmptyState('还没有运行记录', hint: '任务开始执行后，每个 Agent 的一次执行算一条。'),
        ],
      );
    }
    return ListView.builder(
      padding: const EdgeInsets.fromLTRB(s16, s12, s16, 32),
      itemCount: _runs.length,
      itemBuilder: (context, index) {
        final run = _runs[index];
        return CardBox(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Expanded(
                    child: Text(run.subtaskTitle,
                        style: tBody().copyWith(fontSize: 15),
                        overflow: TextOverflow.ellipsis),
                  ),
                  const SizedBox(width: s8),
                  StatusDot(run.status, label: statusLabel(run.status)),
                ],
              ),
              const SizedBox(height: s4),
              Row(
                children: [
                  TinyTag(run.agentId),
                  const SizedBox(width: s4),
                  TinyTag('第 ${run.attempt} 次'),
                  if (run.exitCode != null) ...[
                    const SizedBox(width: s4),
                    TinyTag('退出码 ${run.exitCode}', color: run.exitCode == 0 ? Tone.good : Tone.danger),
                  ],
                  if (run.duration.isNotEmpty) ...[
                    const SizedBox(width: s4),
                    TinyTag(run.duration),
                  ],
                ],
              ),
              if (run.outputTail.isNotEmpty) ...[
                const SizedBox(height: s8),
                Container(
                  width: double.infinity,
                  padding: const EdgeInsets.all(s8),
                  decoration: BoxDecoration(
                    color: Tone.bg,
                    borderRadius: BorderRadius.circular(rControl),
                    border: Border.all(color: Tone.hairline),
                  ),
                  child: Text(
                    run.outputTail,
                    style: numStyle.copyWith(fontSize: 11, height: 1.5, color: Tone.ink2),
                  ),
                ),
              ],
              if (run.error != null && run.error!.isNotEmpty) ...[
                const SizedBox(height: s8),
                Text(run.error!, style: tMeta().copyWith(color: Tone.danger)),
              ],
            ],
          ),
        );
      },
    );
  }

  Widget _reportTab() {
    final report = _report;
    if (report == null || report.isEmpty) {
      return ListView(
        children: const [
          EmptyState('报告还没生成',
              hint: '所有子任务跑完以后，云端会汇总成一份中文报告。'),
        ],
      );
    }
    return Markdown(
      data: report,
      padding: const EdgeInsets.fromLTRB(s16, s12, s16, 32),
      styleSheet: MarkdownStyleSheet(
        p: tBody().copyWith(fontSize: 14),
        h1: tTitle(),
        h2: tTitle().copyWith(fontSize: 15),
        h3: tTitle().copyWith(fontSize: 14),
        listBullet: tBody().copyWith(fontSize: 14),
        code: numStyle.copyWith(fontSize: 12, color: Tone.ink2),
        codeblockDecoration: BoxDecoration(
          color: Tone.surfaceHigh,
          borderRadius: BorderRadius.circular(rControl),
        ),
      ),
    );
  }

  Widget _logsTab() {
    if (_logs.isEmpty && _logsLoading) {
      return const Center(child: CircularProgressIndicator());
    }
    if (_logs.isEmpty) {
      return ListView(children: const [EmptyState('没有日志')]);
    }
    return ListView.builder(
      padding: const EdgeInsets.fromLTRB(s16, s12, s16, 32),
      itemCount: _logs.length + (_logsHasMore ? 1 : 0),
      itemBuilder: (context, index) {
        if (index == _logs.length) {
          return Center(
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: s16),
              child: TextButton(
                onPressed: _logsLoading ? null : _loadLogs,
                child: Text(_logsLoading ? '正在加载…' : '加载更多日志'),
              ),
            ),
          );
        }
        final log = _logs[index];
        final level = '${log['level'] ?? 'info'}';
        return Padding(
          padding: const EdgeInsets.symmetric(vertical: 2),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              SizedBox(
                width: 44,
                child: Text(shortIso(log['time']), style: tMeta()),
              ),
              SizedBox(
                width: 46,
                child: Text(
                  level,
                  style: tMeta().copyWith(
                    color: level == 'error'
                        ? Tone.danger
                        : level == 'warning'
                            ? Tone.warn
                            : Tone.muted,
                  ),
                ),
              ),
              Expanded(
                child: Text('${log['message'] ?? ''}',
                    style: tMeta().copyWith(color: Tone.ink2)),
              ),
            ],
          ),
        );
      },
    );
  }
}
