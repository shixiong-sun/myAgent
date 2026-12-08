/// 自动化：事件驱动的规则清单，可启停、可手动触发、可看最近运行。
///
/// 设计守住一条线：这里只能「启停 / 触发 / 删除」，没有新建入口 ——
/// 规则的签名密钥、事件过滤条件在服务端配置更安全，手机上误建一条
/// interval 规则会真的开始造任务。看运行记录比造规则重要。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/api.dart' show Paths;
import '../main.dart';

class AutomationsPage extends StatefulWidget {
  const AutomationsPage({super.key});

  @override
  State<AutomationsPage> createState() => _AutomationsPageState();
}

class _AutomationsPageState extends State<AutomationsPage> {
  List<Map<String, dynamic>> _rows = const [];
  List<Map<String, dynamic>> _runs = const [];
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
      final rows = await api.automations();
      final runs = await api.automationRuns();
      if (!mounted) return;
      setState(() {
        _rows = rows;
        _runs = runs;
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

  Future<void> _toggle(Map<String, dynamic> row) async {
    final id = '${row['id'] ?? ''}';
    final enabled = row['enabled'] == true;
    setState(() => _busyId = id);
    try {
      await api.setAutomationEnabled(id, enabled: !enabled);
      if (!mounted) return;
      await _load();
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '启停失败：$exc');
    } finally {
      if (mounted) setState(() => _busyId = null);
    }
  }

  Future<void> _trigger(Map<String, dynamic> row) async {
    final id = '${row['id'] ?? ''}';
    setState(() => _busyId = id);
    try {
      final result = await api.triggerAutomation(id);
      if (!mounted) return;
      final created = result['task_id'] ?? result['task'];
      await _load();
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(created == null ? '已触发' : '已触发，新任务 $created',
            style: tLabel()),
        backgroundColor: Tone.surfaceHigh,
      ));
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '触发失败：$exc');
    } finally {
      if (mounted) setState(() => _busyId = null);
    }
  }

  Future<void> _delete(Map<String, dynamic> row) async {
    final id = '${row['id'] ?? ''}';
    final ok = await showDialog<bool>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        backgroundColor: Tone.surface,
        title: Text('删除这条规则？', style: tTitle().copyWith(fontSize: 15)),
        content: Text('${row['name'] ?? id}\n删除后不再触发；已产生的任务不受影响。',
            style: tLabel()),
        actions: [
          GhostButton('取消', onPressed: () => Navigator.of(dialogContext).pop(false)),
          GhostButton('删除',
              danger: true,
              onPressed: () => Navigator.of(dialogContext).pop(true)),
        ],
      ),
    );
    if (ok != true) return;
    setState(() => _busyId = id);
    try {
      await api.delete(Paths.automation(id));
      if (!mounted) return;
      await _load();
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '删除失败：$exc');
    } finally {
      if (mounted) setState(() => _busyId = null);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('自动化'),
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
              const EmptyState('还没有自动化规则',
                  hint: '规则在服务端/CLI 创建：定时、Webhook、任务事件三类。'),
            for (final row in _rows) _card(row),
            if (_runs.isNotEmpty) ...[
              const Section('最近运行'),
              for (final run in _runs.take(10)) _runRow(run),
            ],
          ],
        ),
      ),
    );
  }

  Widget _card(Map<String, dynamic> row) {
    final id = '${row['id'] ?? ''}';
    final enabled = row['enabled'] == true;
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
                  child: Text('${row['name'] ?? id}',
                      style: tLabel().copyWith(fontSize: 15, color: Tone.ink),
                      overflow: TextOverflow.ellipsis),
                ),
                TinyTag(enabled ? '已启用' : '已停用',
                    color: enabled ? Tone.good : Tone.muted),
              ],
            ),
            const SizedBox(height: s8),
            KV('类型', '${row['kind'] ?? row['trigger_type'] ?? '—'}'),
            KV('动作', '${row['action'] ?? 'create_task'}'),
            if (row['next_run_at'] != null) KV('下次', '${row['next_run_at']}'),
            const SizedBox(height: s12),
            Wrap(
              spacing: s8,
              runSpacing: s8,
              children: [
                GhostButton(enabled ? '停用' : '启用',
                    onPressed: busy ? null : () => _toggle(row)),
                GhostButton(busy ? '处理中…' : '立即触发',
                    onPressed: busy ? null : () => _trigger(row)),
                GhostButton('删除',
                    danger: true, onPressed: busy ? null : () => _delete(row)),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _runRow(Map<String, dynamic> run) {
    final status = '${run['status'] ?? '—'}';
    final color = status == 'completed'
        ? Tone.good
        : status == 'failed'
            ? Tone.danger
            : null;
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: Row(
        children: [
          TinyTag(status, color: color),
          const SizedBox(width: s8),
          Expanded(
            child: Text(
              '${run['automation_name'] ?? run['automation_id'] ?? ''} · ${run['triggered_at'] ?? run['created_at'] ?? ''}',
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: tMeta(),
            ),
          ),
        ],
      ),
    );
  }
}
