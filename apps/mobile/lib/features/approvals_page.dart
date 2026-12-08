/// 审批中心：所有卡在人工闸门的任务，就地批/驳。
///
/// 数据取 `/api/overview` 的 approvals（服务端口径：只列 AWAITING_APPROVAL），
/// 批/驳走 `/api/tasks/{id}/approve|reject` —— 和控制中心页面、CLI 同一套接口。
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

  Future<void> _decide(String taskId, {required bool approve}) async {
    setState(() => _busyId = taskId);
    try {
      if (approve) {
        await api.approveTask(taskId);
      } else {
        await api.rejectTask(taskId, comment: '手机端驳回');
      }
      if (!mounted) return;
      await _load();
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(approve ? '已批准，开始执行' : '已驳回', style: tLabel()),
        backgroundColor: Tone.surfaceHigh,
      ));
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '${approve ? '批准' : '驳回'}失败：$exc');
    } finally {
      if (mounted) setState(() => _busyId = null);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('审批'),
        actions: [
          Padding(
            padding: const EdgeInsets.only(right: s8),
            child: Center(
              child: Text('${_rows.length} 待批',
                  style: tMeta().copyWith(
                      color: _rows.isEmpty ? Tone.muted : Tone.warn)),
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
              const EmptyState('没有待审批的任务',
                  hint: '需要确认的计划会在任务进入 AWAITING_APPROVAL 时出现在这里。'),
            for (final row in _rows) _card(row),
          ],
        ),
      ),
    );
  }

  Widget _card(Map<String, dynamic> row) {
    final taskId = '${row['task_id'] ?? ''}';
    final busy = _busyId == taskId;
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: CardBox(
        onTap: taskId.isEmpty
            ? null
            : () => Navigator.of(context).push(MaterialPageRoute(
                builder: (_) => TaskDetailPage(taskId: taskId))),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text('${row['user_input'] ?? '（无输入）'}',
                maxLines: 3,
                overflow: TextOverflow.ellipsis,
                style: tBody().copyWith(fontSize: 14)),
            const SizedBox(height: s8),
            KV('任务', taskId),
            KV('创建于', '${row['created_at'] ?? '—'}'),
            const SizedBox(height: s12),
            Row(
              children: [
                Expanded(
                  child: PrimaryButton(
                    busy ? '处理中…' : '批准并执行',
                    busy: busy,
                    onPressed: busy ? null : () => _decide(taskId, approve: true),
                  ),
                ),
                const SizedBox(width: s8),
                GhostButton('驳回',
                    danger: true,
                    onPressed: busy ? null : () => _decide(taskId, approve: false)),
              ],
            ),
          ],
        ),
      ),
    );
  }
}
