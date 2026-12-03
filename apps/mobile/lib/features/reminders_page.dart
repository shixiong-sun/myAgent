/// 提醒：到点由服务端推送 → 手机后台服务收事件 → 本地通知。
library;

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/models.dart';
import '../main.dart';

class RemindersPage extends StatefulWidget {
  const RemindersPage({super.key});

  @override
  State<RemindersPage> createState() => _RemindersPageState();
}

class _RemindersPageState extends State<RemindersPage> {
  List<ReminderItem> _items = [];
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
      final items = await api.reminders();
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
    final text = TextEditingController();
    final minutes = TextEditingController(text: '30');
    final saved = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: Tone.surface,
        title: Text('新建提醒', style: tTitle().copyWith(fontSize: 16)),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            TextField(
              controller: text,
              decoration: const InputDecoration(hintText: '提醒什么'),
              style: tBody().copyWith(fontSize: 14),
            ),
            const SizedBox(height: s8),
            TextField(
              controller: minutes,
              keyboardType: TextInputType.number,
              decoration: const InputDecoration(hintText: '多少分钟后'),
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
            child: Text('创建', style: tLabel().copyWith(color: Tone.brass)),
          ),
        ],
      ),
    );
    if (saved != true) return;
    final value = int.tryParse(minutes.text.trim());
    if (text.text.trim().isEmpty || value == null || value <= 0) return;
    try {
      await api.addReminder(text.text.trim(), value);
      await _load();
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    }
  }

  Future<void> _cancel(ReminderItem item) async {
    try {
      await api.cancelReminder(item.id);
      await _load();
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('提醒'),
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
            const EmptyState('没有待推送的提醒', hint: '点右上角加一个，到点手机弹通知。'),
          for (final item in _items)
            CardBox(
              flat: true,
              onTap: () => _cancel(item),
              child: Row(
                children: [
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(item.text, style: tBody().copyWith(fontSize: 15)),
                        const SizedBox(height: 4),
                        Text(
                          '${shortTime(item.dueAt)} 推送 · ${item.status}',
                          style: tMeta(),
                        ),
                      ],
                    ),
                  ),
                  const Icon(Icons.close, size: 16, color: Tone.muted),
                ],
              ),
            ),
        ],
      ),
    );
  }
}
