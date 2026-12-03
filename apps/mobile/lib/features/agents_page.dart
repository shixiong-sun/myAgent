/// Agent 页：谁在待命、会什么、现在忙不忙，能启停、能探活。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/models.dart';
import '../main.dart';

class AgentsPage extends StatefulWidget {
  const AgentsPage({super.key});

  @override
  State<AgentsPage> createState() => _AgentsPageState();
}

class _AgentsPageState extends State<AgentsPage> {
  List<AgentInfo> _agents = [];
  final Set<String> _checking = {};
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
      final agents = await api.agents();
      if (!mounted) return;
      setState(() {
        _agents = agents;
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

  Future<void> _toggle(AgentInfo agent, bool enabled) async {
    try {
      await api.setAgentEnabled(agent.id, enabled);
      await _load();
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(content: Text('${agent.id} 已${enabled ? "启用" : "禁用"}')),
      );
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '$exc');
    }
  }

  Future<void> _health(AgentInfo agent) async {
    setState(() => _checking.add(agent.id));
    try {
      final result = await api.checkAgentHealth(agent.id);
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            result['ok'] == true
                ? '${agent.id} 健康（${result['status'] ?? ''}）'
                : '${agent.id} 不健康：${result['last_error'] ?? '未知原因'}',
          ),
        ),
      );
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '$exc');
    } finally {
      if (mounted) setState(() => _checking.remove(agent.id));
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Agent'),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: _load,
            icon: const Icon(Icons.refresh, size: 20),
          ),
        ],
      ),
      body: RefreshIndicator(
        color: Tone.brass,
        backgroundColor: Tone.surface,
        onRefresh: _load,
        child: _loading && _agents.isEmpty
            ? const Center(
                child: SizedBox(
                  width: 18,
                  height: 18,
                  child: CircularProgressIndicator(strokeWidth: 2, color: Tone.muted),
                ),
              )
            : ListView(
                padding: const EdgeInsets.fromLTRB(s16, s8, s16, 96),
                children: [
                  if (_error != null) ErrBox(_error!, onRetry: _load),
                  if (_agents.isEmpty)
                    const EmptyState('注册表里没有 Agent',
                        hint: '检查 config/agents.yaml 与服务端启动日志。'),
                  for (final agent in _agents) _agentCard(agent),
                  const SizedBox(height: s12),
                  Text(
                    '启用 = 允许调度器把子任务派给它；禁用时正在跑的 run 不受影响。',
                    style: tMeta(),
                  ),
                ],
              ),
      ),
    );
  }

  Widget _agentCard(AgentInfo agent) {
    final busy = _checking.contains(agent.id);
    return CardBox(
      flat: true,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(agent.name, style: tBody().copyWith(fontSize: 15)),
                    const SizedBox(height: 2),
                    Text('${agent.id} · ${agent.adapterType}', style: tMeta()),
                  ],
                ),
              ),
              Column(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  StatusDot(
                    agent.enabled ? agent.status : 'disabled',
                    label: agent.enabled ? statusLabel(agent.status) : '已禁用',
                  ),
                  const SizedBox(height: s4),
                  Text('${agent.running}/${agent.maxConcurrency}',
                      style: numStyle.copyWith(fontSize: 11, color: Tone.muted)),
                ],
              ),
            ],
          ),
          const SizedBox(height: s12),
          Wrap(
            spacing: s4,
            runSpacing: s4,
            children: [
              for (final capability in agent.capabilities)
                TinyTag(
                  capability,
                  color: Tone.muted,
                ),
            ],
          ),
          if (agent.lastError != null && agent.lastError!.isNotEmpty) ...[
            const SizedBox(height: s8),
            Text(agent.lastError!, style: tMeta().copyWith(color: Tone.danger)),
          ],
          const SizedBox(height: s12),
          Row(
            children: [
              GhostButton(
                busy ? '检查中…' : '健康检查',
                onPressed: busy ? null : () => _health(agent),
              ),
              const Spacer(),
              Switch(
                value: agent.enabled,
                onChanged: (value) => _toggle(agent, value),
                activeThumbColor: Tone.brass,
              ),
            ],
          ),
        ],
      ),
    );
  }
}
