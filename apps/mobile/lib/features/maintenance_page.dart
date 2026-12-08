/// 自我维护：给项目做只读体检、跑质量门禁、看维护提案。
///
/// 服务端的边界很清楚：不改代码、不合并、不发布；建分支要显式 env 开关。
/// 手机上只做「体检 / 门禁 / 看提案 + 批或驳」，点不出任何写操作。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../main.dart';

class MaintenancePage extends StatefulWidget {
  const MaintenancePage({super.key});

  @override
  State<MaintenancePage> createState() => _MaintenancePageState();
}

class _MaintenancePageState extends State<MaintenancePage> {
  List<Map<String, dynamic>> _plans = const [];
  Map<String, dynamic>? _scan;
  Map<String, dynamic>? _gates;
  bool _loadingPlans = true;
  bool _scanning = false;
  bool _gating = false;
  String? _error;
  String? _busyId;

  @override
  void initState() {
    super.initState();
    _loadPlans();
  }

  Future<void> _loadPlans() async {
    setState(() {
      _loadingPlans = true;
      _error = null;
    });
    try {
      final rows = await api.maintenancePlans();
      if (!mounted) return;
      setState(() {
        _plans = rows;
        _loadingPlans = false;
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _error = '$exc';
        _loadingPlans = false;
      });
    }
  }

  Future<void> _runScan() async {
    setState(() {
      _scanning = true;
      _error = null;
    });
    try {
      final data = await api.maintenanceScan();
      if (!mounted) return;
      setState(() => _scan = data);
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '体检失败：$exc');
    } finally {
      if (mounted) setState(() => _scanning = false);
    }
  }

  Future<void> _runGates() async {
    setState(() {
      _gating = true;
      _error = null;
    });
    try {
      final data = await api.maintenanceGates();
      if (!mounted) return;
      setState(() => _gates = data);
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '门禁失败：$exc');
    } finally {
      if (mounted) setState(() => _gating = false);
    }
  }

  Future<void> _propose() async {
    setState(() => _error = null);
    try {
      await api.proposeMaintenancePlan();
      if (!mounted) return;
      await _loadPlans();
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '生成提案失败：$exc');
    }
  }

  Future<void> _decide(String id, {required bool approve}) async {
    setState(() => _busyId = id);
    try {
      if (approve) {
        await api.approveMaintenancePlan(id);
      } else {
        await api.rejectMaintenancePlan(id);
      }
      if (!mounted) return;
      await _loadPlans();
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
        title: const Text('自我维护'),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: _loadPlans,
            icon: const Icon(Icons.refresh, size: 20),
          ),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.fromLTRB(s16, s8, s16, 96),
        children: [
          if (_error != null) ErrBox(_error!, onRetry: _loadPlans),
          CardBox(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('体检与门禁', style: tLabel().copyWith(fontSize: 15, color: Tone.ink)),
                const SizedBox(height: s8),
                Text('体检只读（规模/待办/大文件/git）；门禁会真跑 ruff+mypy+pytest，约 40 秒。',
                    style: tMeta()),
                const SizedBox(height: s12),
                Wrap(
                  spacing: s8,
                  runSpacing: s8,
                  children: [
                    GhostButton(_scanning ? '体检中…' : '只读体检',
                        onPressed: _scanning ? null : _runScan),
                    GhostButton(_gating ? '门禁运行中…' : '跑质量门禁',
                        onPressed: _gating ? null : _runGates),
                    GhostButton('生成提案', onPressed: _propose),
                  ],
                ),
              ],
            ),
          ),
          if (_scan != null) ...[
            const Section('体检结果'),
            _scanCard(_scan!),
          ],
          if (_gates != null) ...[
            const Section('门禁结果'),
            for (final entry in _gates!.entries) _gateRow(entry.key, entry.value),
          ],
          const Section('维护提案'),
          if (_loadingPlans)
            const Padding(
              padding: EdgeInsets.only(top: s16),
              child: Center(child: CircularProgressIndicator()),
            ),
          if (!_loadingPlans && _plans.isEmpty)
            const EmptyState('还没有提案', hint: '点「生成提案」让服务端扫一遍并给出动作清单。'),
          for (final plan in _plans) _planCard(plan),
        ],
      ),
    );
  }

  Widget _scanCard(Map<String, dynamic> data) {
    final scan = (data['scan'] as Map?) ?? const {};
    final git = (data['git'] as Map?) ?? const {};
    return CardBox(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          for (final entry in scan.entries.take(8))
            KV('${entry.key}', '${entry.value}'),
          if (git.isNotEmpty) ...[
            const SizedBox(height: s8),
            KV('分支', '${git['branch'] ?? '—'}'),
            KV('未提交', '${git['dirty'] ?? git['changes'] ?? '—'}'),
            KV('HEAD', '${git['head'] ?? git['commit'] ?? '—'}'),
          ],
        ],
      ),
    );
  }

  Widget _gateRow(String name, dynamic value) {
    bool ok = false;
    String detail = '$value';
    if (value is Map) {
      ok = value['ok'] == true || value['returncode'] == 0;
      detail = '${value['summary'] ?? value['tail'] ?? value['returncode'] ?? ''}';
    }
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: Row(
        children: [
          StatusDot(ok ? 'succeeded' : 'error'),
          const SizedBox(width: s8),
          Text(name, style: tLabel().copyWith(color: Tone.ink)),
          const SizedBox(width: s8),
          Expanded(
            child: Text(detail,
                maxLines: 1, overflow: TextOverflow.ellipsis, style: tMeta()),
          ),
        ],
      ),
    );
  }

  Widget _planCard(Map<String, dynamic> plan) {
    final id = '${plan['id'] ?? ''}';
    final status = '${plan['status'] ?? '—'}';
    final pending = status == 'proposed';
    final busy = _busyId == id;
    final risk = '${plan['risk_level'] ?? 'low'}';
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: CardBox(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text('${plan['title'] ?? id}',
                      style: tLabel().copyWith(fontSize: 15, color: Tone.ink)),
                ),
                TinyTag(status,
                    color: pending ? Tone.warn : Tone.muted),
              ],
            ),
            const SizedBox(height: s8),
            KV('动作数', '${plan['actions'] ?? 0}'),
            KV('风险', risk,
                valueColor: risk == 'high' ? Tone.danger : null),
            if (plan['branch'] != null) KV('分支', '${plan['branch']}'),
            KV('创建于', '${plan['created_at'] ?? '—'}'),
            if (pending) ...[
              const SizedBox(height: s12),
              Row(
                children: [
                  Expanded(
                    child: PrimaryButton(busy ? '处理中…' : '批准',
                        busy: busy,
                        onPressed: busy ? null : () => _decide(id, approve: true)),
                  ),
                  const SizedBox(width: s8),
                  GhostButton('驳回',
                      danger: true,
                      onPressed: busy ? null : () => _decide(id, approve: false)),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
