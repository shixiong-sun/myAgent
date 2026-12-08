/// 工具中心：统一说明书 + 最近调用审计。
///
/// 只读。不在手机上做工具调用 —— 参数是自由 JSON Schema，键盘上填不对，
/// 而且 `allow_writes` / `allow_bash` 这种授权开关放在手机上点太危险。
/// 这里要回答的问题是「系统一共有哪些手、刚才用哪只干了什么」。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../main.dart';

class ToolsPage extends StatefulWidget {
  const ToolsPage({super.key});

  @override
  State<ToolsPage> createState() => _ToolsPageState();
}

class _ToolsPageState extends State<ToolsPage> {
  List<Map<String, dynamic>> _tools = const [];
  List<Map<String, dynamic>> _logs = const [];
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
      final tools = await api.tools();
      final logs = await api.toolLogs();
      if (!mounted) return;
      setState(() {
        _tools = tools;
        _logs = logs;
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

  static Color? _riskColor(String risk) {
    switch (risk) {
      case 'high':
        return Tone.danger;
      case 'medium':
        return Tone.warn;
      default:
        return null;
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('工具'),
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
            if (_loading && _tools.isEmpty)
              const Padding(
                padding: EdgeInsets.only(top: s32),
                child: Center(child: CircularProgressIndicator()),
              ),
            if (!_loading && _tools.isEmpty)
              const EmptyState('没有注册任何工具'),
            for (final tool in _tools) _toolCard(tool),
            if (_logs.isNotEmpty) ...[
              const Section('最近调用'),
              for (final log in _logs.take(20)) _logRow(log),
            ],
          ],
        ),
      ),
    );
  }

  Widget _toolCard(Map<String, dynamic> tool) {
    final risk = '${tool['risk_level'] ?? 'low'}';
    final params = (tool['parameters'] as Map?) ?? const {};
    final guards = <String>[
      if (tool['requires_write'] == true) '写文件',
      if (tool['requires_bash'] == true) '跑命令',
    ];
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: CardBox(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text('${tool['name'] ?? ''}',
                      style: tLabel().copyWith(fontSize: 15, color: Tone.ink),
                      overflow: TextOverflow.ellipsis),
                ),
                TinyTag('${tool['kind'] ?? 'custom'}'),
                const SizedBox(width: s8),
                TinyTag(risk, color: _riskColor(risk)),
              ],
            ),
            const SizedBox(height: s8),
            Text('${tool['description'] ?? ''}', style: tMeta()),
            if (params.isNotEmpty) ...[
              const SizedBox(height: s8),
              Text('参数：${params.keys.join(' / ')}', style: tMeta()),
            ],
            if (guards.isNotEmpty) ...[
              const SizedBox(height: s8),
              Wrap(
                spacing: s8,
                runSpacing: s8,
                children: [
                  for (final guard in guards) TinyTag('需要 $guard', color: Tone.warn),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }

  Widget _logRow(Map<String, dynamic> log) {
    final ok = log['ok'] != false && log['status'] != 'error';
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: Row(
        children: [
          StatusDot(ok ? 'succeeded' : 'error'),
          const SizedBox(width: s8),
          Expanded(
            child: Text(
              '${log['name'] ?? log['tool'] ?? ''} · ${log['at'] ?? log['time'] ?? ''}',
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: tMeta(),
            ),
          ),
          if (log['duration_ms'] != null)
            Text('${log['duration_ms']}ms', style: tMeta()),
        ],
      ),
    );
  }
}
