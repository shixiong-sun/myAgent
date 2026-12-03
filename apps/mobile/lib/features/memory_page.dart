/// 长期记忆：看她记住了什么，也能手写一条/删一条。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/models.dart';
import '../main.dart';

class MemoryPage extends StatefulWidget {
  const MemoryPage({super.key});

  @override
  State<MemoryPage> createState() => _MemoryPageState();
}

class _MemoryPageState extends State<MemoryPage> {
  List<MemoryItem> _items = [];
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
      final items = await api.memories();
      if (!mounted) return;
      setState(() {
        _items = items;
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

  Future<void> _add() async {
    final key = TextEditingController();
    final value = TextEditingController();
    final saved = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: Tone.surface,
        title: Text('写一条记忆', style: tTitle().copyWith(fontSize: 16)),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            TextField(
              controller: key,
              decoration: const InputDecoration(hintText: '键，例如 repo_path'),
              style: tBody().copyWith(fontSize: 14),
            ),
            const SizedBox(height: s8),
            TextField(
              controller: value,
              maxLines: 3,
              decoration: const InputDecoration(hintText: '值'),
              style: tBody().copyWith(fontSize: 14),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: Text('取消', style: tLabel()),
          ),
          TextButton(
            onPressed: () => Navigator.of(context).pop(true),
            child: Text('保存', style: tLabel().copyWith(color: Tone.brass)),
          ),
        ],
      ),
    );
    if (saved != true) return;
    try {
      await api.setMemory(key.text.trim(), value.text.trim());
      await _load();
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    }
  }

  Future<void> _delete(MemoryItem item) async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: Tone.surface,
        title: Text('删掉这条记忆？', style: tTitle().copyWith(fontSize: 16)),
        content: Text('${item.key}\n${item.value}', style: tLabel()),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: Text('算了', style: tLabel()),
          ),
          TextButton(
            onPressed: () => Navigator.of(context).pop(true),
            child: Text('删掉', style: tLabel().copyWith(color: Tone.danger)),
          ),
        ],
      ),
    );
    if (ok != true) return;
    try {
      await api.deleteMemory(item.key);
      await _load();
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('长期记忆'),
        actions: [
          IconButton(onPressed: _add, icon: const Icon(Icons.add, size: 20)),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.fromLTRB(s16, s8, s16, 96),
        children: [
          if (_error != null) ErrBox(_error!, onRetry: _load),
          if (_loading && _items.isEmpty)
            const Padding(
              padding: EdgeInsets.only(top: s32),
              child: Center(
                child: SizedBox(
                  width: 18,
                  height: 18,
                  child: CircularProgressIndicator(strokeWidth: 2, color: Tone.muted),
                ),
              ),
            ),
          if (!_loading && _items.isEmpty)
            const EmptyState('还没有记忆',
                hint: '聊几句之后她会自动提炼；也可以点右上角手写一条。'),
          for (final item in _items)
            CardBox(
              flat: true,
              onTap: () => _delete(item),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(item.key, style: numStyle.copyWith(fontSize: 12, color: Tone.brass)),
                  const SizedBox(height: 4),
                  Text(item.value, style: tLabel()),
                ],
              ),
            ),
          if (_items.isNotEmpty)
            Padding(
              padding: const EdgeInsets.only(top: s12),
              child: Text('点一条可以删掉（她会真的忘掉）。', style: tMeta()),
            ),
        ],
      ),
    );
  }
}
