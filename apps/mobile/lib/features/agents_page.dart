/// Agent 页：谁在待命、会什么、现在忙不忙，能启停、能探活。
///
/// iOS 的排法：一组开关行（左边图标、右边开关），行点进去是健康检查。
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
    return IosPage(
      title: 'Agent',
      subtitle: _agents.isEmpty ? null : '${_agents.length} 个注册',
      onRefresh: _load,
      children: [
        if (_error != null) ErrBox(_error!, onRetry: _load),
        if (_loading && _agents.isEmpty)
          const Padding(
            padding: EdgeInsets.only(top: s32),
            child: Center(child: Spinner()),
          ),
        if (!_loading && _agents.isEmpty && _error == null)
          const EmptyState(
            '注册表里没有 Agent',
            hint: '检查 config/agents.yaml 与服务端启动日志。',
            icon: Icons.memory_outlined,
          ),
        if (_agents.isNotEmpty) ...[
          ListGroup(
            header: '在册',
            footer: '启用 = 允许调度器把子任务派给它；禁用时正在跑的 run 不受影响。\n点一行做健康检查。',
            children: [
              for (final agent in _agents) _agentRow(agent),
            ],
          ),
        ],
      ],
    );
  }

  Widget _agentRow(AgentInfo agent) {
    final busy = _checking.contains(agent.id);
    final caps = agent.capabilities.take(3).join(' · ');
    return ListRow(
      leading: SquircleIcon(
        Icons.memory,
        color: agent.lastError != null && agent.lastError!.isNotEmpty
            ? SquircleIcon.red
            : (agent.enabled ? SquircleIcon.purple : SquircleIcon.gray),
      ),
      title: agent.name,
      subtitle: busy
          ? '检查中…'
          : '$caps${caps.isEmpty ? '' : ''}'
              '${agent.running > 0 ? ' · 正在跑 ${agent.running}/${agent.maxConcurrency}' : ''}',
      trailing: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Switch(
            value: agent.enabled,
            onChanged: (value) => _toggle(agent, value),
          ),
        ],
      ),
      onTap: busy ? null : () => _health(agent),
    );
  }
}
