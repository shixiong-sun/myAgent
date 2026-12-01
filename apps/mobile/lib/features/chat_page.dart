/// 对话页：说一句话 → 闲聊直接回，干活就出方案 → 批准 → 看进度。
///
/// 这里的交互只有一条主线，刻意不加多余按钮：
///   输入 → 发送 → （方案卡）批准/拒绝 → 进度 → 结果。
library;

import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/api.dart';
import '../core/models.dart';
import '../main.dart';
import 'task_detail_page.dart';

class ChatPage extends StatefulWidget {
  const ChatPage({super.key});

  @override
  State<ChatPage> createState() => _ChatPageState();
}

/// 列表里的一行：用户气泡 / 小小回复 / 方案卡。
class _Item {
  _Item.user(this.text) : role = 'user', task = null;
  _Item.assistant(this.text, {this.task}) : role = 'assistant';

  final String role;
  final String text;
  final ChatResult? task;
}

class _ChatPageState extends State<ChatPage> {
  final _input = TextEditingController();
  final _scroll = ScrollController();
  final List<_Item> _items = [];
  final Map<String, List<BusEvent>> _events = {};
  final Map<String, StreamSubscription<BusEvent>> _subs = {};

  bool _sending = false;
  String? _conversationId;
  String? _error;

  @override
  void dispose() {
    for (final sub in _subs.values) {
      sub.cancel();
    }
    _input.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _send() async {
    final text = _input.text.trim();
    if (text.isEmpty || _sending) return;
    _input.clear();
    setState(() {
      _items.add(_Item.user(text));
      _sending = true;
      _error = null;
    });
    _scrollToEnd();

    try {
      // 首条消息先建会话：/api/chat 不回 conversation_id，不主动建就会一句一会话
      var conversationId = _conversationId;
      if (conversationId == null) {
        conversationId = await api.createConversation(
          text.length > 40 ? text.substring(0, 40) : text,
        );
        _conversationId = conversationId;
      }
      final result = await api.sendMessage(text, conversationId: conversationId);
      setState(() {
        _items.add(_Item.assistant(result.reply,
            task: result.hasTask ? result : null));
        _sending = false;
      });
      if (result.hasTask) {
        _listenTask(result.taskId!);
      }
    } catch (exc) {
      setState(() {
        _sending = false;
        _error = '$exc';
      });
    }
    _scrollToEnd();
  }

  /// 订阅任务事件流：批准之后进度会自己长出来，不用手动刷新。
  void _listenTask(String taskId) {
    _subs[taskId]?.cancel();
    _subs[taskId] = api.eventStream(Paths.taskEvents(taskId)).listen(
      (event) {
        if (!mounted) return;
        setState(() {
          _events.putIfAbsent(taskId, () => []).add(event);
        });
      },
      onError: (_) {
        // 任务流断了不影响使用：详情页还能手动刷新
      },
      cancelOnError: true,
    );
  }

  Future<void> _approve(ChatResult result) async {
    final taskId = result.taskId!;
    try {
      await api.approveTask(taskId);
      if (!mounted) return;
      setState(() {
        _items.add(_Item.assistant('已批准，开始执行。'));
      });
      _listenTask(taskId);
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '$exc');
    }
  }

  Future<void> _reject(ChatResult result) async {
    final taskId = result.taskId!;
    try {
      await api.rejectTask(taskId, comment: '手机端拒绝');
      if (!mounted) return;
      setState(() => _items.add(_Item.assistant('已拒绝，任务不会执行。')));
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '$exc');
    }
  }

  void _scrollToEnd() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_scroll.hasClients) return;
      _scroll.animateTo(
        _scroll.position.maxScrollExtent,
        duration: const Duration(milliseconds: 180),
        curve: Curves.easeOut,
      );
    });
  }

  void _newConversation() {
    setState(() {
      _items.clear();
      _conversationId = null;
      _events.clear();
    });
  }

  void _openTask(String taskId) {
    Navigator.of(context).push(
      MaterialPageRoute(builder: (_) => TaskDetailPage(taskId: taskId)),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('小小'),
        actions: [
          IconButton(
            tooltip: '新会话',
            onPressed: _newConversation,
            icon: const Icon(Icons.add, size: 20),
          ),
        ],
      ),
      body: Column(
        children: [
          Expanded(
            child: _items.isEmpty && _error == null
                ? const EmptyState('说一句话给她',
                    hint: '「查一下我的 Mac 磁盘」会先出方案，你批准了才动手。')
                : ListView.builder(
                    controller: _scroll,
                    padding: const EdgeInsets.fromLTRB(s16, s8, s16, s16),
                    itemCount: _items.length + (_error == null ? 0 : 1),
                    itemBuilder: (context, index) {
                      if (_error != null && index == _items.length) {
                        // 重试只清掉错误提示：输入框已清空，再调 _send 会发一条空消息
                        return ErrBox(_error!, onRetry: () => setState(() => _error = null));
                      }
                      final item = _items[index];
                      if (item.role == 'user') return _userBubble(item.text);
                      return Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          _assistantText(item.text),
                          if (item.task != null)
                            _taskCard(item.task!, _events[item.task!.taskId] ?? []),
                        ],
                      );
                    },
                  ),
          ),
          _composer(),
        ],
      ),
    );
  }

  Widget _userBubble(String text) {
    return Align(
      alignment: Alignment.centerRight,
      child: Container(
        margin: const EdgeInsets.only(bottom: s12, left: 48),
        padding: const EdgeInsets.symmetric(horizontal: s12, vertical: 10),
        decoration: BoxDecoration(
          color: Tone.surfaceHigh,
          borderRadius: BorderRadius.circular(rCard),
        ),
        child: Text(text, style: tBody()),
      ),
    );
  }

  Widget _assistantText(String text) {
    return Padding(
      padding: const EdgeInsets.only(bottom: s12, right: 24),
      child: Text(text, style: tBody().copyWith(color: Tone.ink)),
    );
  }

  /// 方案卡：子任务清单 + 批准/拒绝；批准后同一张卡显示实时进度。
  Widget _taskCard(ChatResult result, List<BusEvent> events) {
    final awaiting = result.awaitingApproval;
    return CardBox(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(
                child: Text(
                  result.planTitle ?? '子任务方案',
                  style: tTitle().copyWith(fontSize: 15),
                ),
              ),
              StatusDot(result.status ?? '', label: statusLabel(result.status ?? '')),
            ],
          ),
          const SizedBox(height: s8),
          for (var i = 0; i < result.subtasks.length; i++)
            _subtaskRow(result.subtasks[i], index: i),
          if (result.planSteps.isNotEmpty)
            for (var i = 0; i < result.planSteps.length; i++)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 2),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    SizedBox(
                      width: 22,
                      child: Text('${i + 1}', style: numStyle.copyWith(color: Tone.muted)),
                    ),
                    Expanded(child: Text(result.planSteps[i], style: tLabel())),
                  ],
                ),
              ),
          if (result.workingDirectory != null) ...[
            const SizedBox(height: s8),
            Text('工作目录 ${result.workingDirectory}', style: tMeta()),
          ],
          if (events.isNotEmpty) ...[
            const SizedBox(height: s12),
            const Divider(height: 1, color: Tone.hairline),
            const SizedBox(height: s8),
            for (final event in events.reversed.take(5).toList().reversed)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 2),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    SizedBox(width: 34, child: Text(shortTime(event.at), style: tMeta())),
                    Expanded(
                      child: Text(
                        event.message.isEmpty ? event.kind : event.message,
                        style: tMeta().copyWith(color: Tone.ink2),
                      ),
                    ),
                  ],
                ),
              ),
          ],
          const SizedBox(height: s12),
          Row(
            children: [
              if (awaiting) ...[
                Expanded(
                  child: PrimaryButton('批准执行', onPressed: () => _approve(result)),
                ),
                const SizedBox(width: s8),
                GhostButton('拒绝', danger: true, onPressed: () => _reject(result)),
              ] else
                Expanded(
                  child: GhostButton('查看详情',
                      onPressed: () => _openTask(result.taskId!)),
                ),
            ],
          ),
        ],
      ),
    );
  }

  Widget _subtaskRow(SubtaskBrief subtask, {required int index}) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 22,
            child: Text('s${index + 1}', style: numStyle.copyWith(color: Tone.muted)),
          ),
          Expanded(child: Text(subtask.title, style: tLabel())),
          const SizedBox(width: s8),
          TinyTag(subtask.capability),
          if (subtask.dependsOn.isNotEmpty) ...[
            const SizedBox(width: s4),
            TinyTag('依赖 ${subtask.dependsOn.join(",")}'),
          ],
        ],
      ),
    );
  }

  Widget _composer() {
    // 底部让出导航栏高度：外壳 Scaffold 开了 extendBody（让列表从半透明导航栏
    // 后面滚过），页面自己必须避开这块，否则输入框会被导航栏压住、点不到。
    final bottomInset =
        MediaQuery.viewPaddingOf(context).bottom + kBottomNavigationBarHeight;
    return Container(
      padding: EdgeInsets.fromLTRB(s16, s8, s16, s12 + bottomInset),
      decoration: const BoxDecoration(
        border: Border(top: BorderSide(color: Tone.hairline)),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.end,
        children: [
          Expanded(
            child: TextField(
              controller: _input,
              minLines: 1,
              maxLines: 4,
              textInputAction: TextInputAction.send,
              onSubmitted: (_) => _send(),
              decoration: const InputDecoration(hintText: '说点什么…'),
              style: tBody(),
            ),
          ),
          const SizedBox(width: s8),
          SizedBox(
            height: 44,
            width: 64,
            child: FilledButton(
              onPressed: _sending ? null : _send,
              style: FilledButton.styleFrom(
                backgroundColor: Tone.brass,
                foregroundColor: const Color(0xFF141414),
                disabledBackgroundColor: Tone.surfaceHigh,
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(rControl),
                ),
              ),
              child: _sending
                  ? const SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(strokeWidth: 2, color: Tone.muted),
                    )
                  : const Text('发送', style: TextStyle(fontSize: 14)),
            ),
          ),
        ],
      ),
    );
  }
}
