/// 对话页：iOS 消息界面的排法（参照「信息」和 ChatGPT 的 iOS 版）：
///   · 顶栏是 iOS 导航栏：左边菜单、中间「小小」、右边新会话，字是蓝色的；
///   · 用户消息是系统蓝气泡（左下角收一个尖），助手消息没有气泡、全宽 markdown；
///   · 输入栏是悬浮胶囊：空输入只有 ＋/🎙，有字才长出发送键（蓝圆钮）；
///   · 方案用白卡（圆角 16）+ 蓝按钮，不用发丝线拼表格
///
/// 能力：真流式、附件（图片/文件）、语音输入（服务端 ASR）、朗读（系统 TTS）、
/// 消息复制/编辑重发/重新生成、会话历史侧边栏。
library;

import 'dart:async';
import 'dart:ui' show ImageFilter;
import 'dart:typed_data';

import 'package:file_picker/file_picker.dart';
import 'package:flutter_markdown/flutter_markdown.dart';
import 'package:flutter_tts/flutter_tts.dart';
import 'package:image_picker/image_picker.dart';
import 'package:flutter/services.dart' show Clipboard, ClipboardData;
import 'package:material_ui/material_ui.dart';
import 'package:path_provider/path_provider.dart';
import 'package:record/record.dart';

import '../app/theme.dart';
import '../app/widgets.dart';
import '../core/api.dart';
import '../core/config.dart';
import '../core/models.dart';
import '../main.dart';
import 'agents_page.dart';
import 'more_page.dart';
import 'search_page.dart';
import 'settings_page.dart';
import 'task_detail_page.dart';

class ChatPage extends StatefulWidget {
  const ChatPage({super.key, this.bottomInset = 78});

  /// 底部已经被别的控件占掉多少（标签外壳里是悬浮底栏，单独打开时是安全区）。
  final double bottomInset;

  @override
  State<ChatPage> createState() => _ChatPageState();
}

/// 列表里的一行。`text` 可变：流式时一个占位消息会被反复追加。
class _Msg {
  _Msg.user(this.text, {this.files = const []})
      : role = 'user',
        task = null,
        taskId = null,
        streaming = false;

  _Msg.assistant(this.text, {this.task})
      : role = 'assistant',
        files = const [],
        taskId = task?.taskId,
        streaming = false;

  /// 从历史里恢复：只有 task_id，拿不到完整方案。
  _Msg.history(this.text, {this.taskId})
      : role = 'assistant',
        files = const [],
        task = null,
        streaming = false;

  /// 流式中的占位：先插进列表，再一块块往上写。
  _Msg.placeholder()
      : role = 'assistant',
        text = '',
        files = const [],
        task = null,
        taskId = null,
        streaming = true;

  final String role;
  String text;
  final List<UploadedAttachment> files;
  ChatResult? task;
  String? taskId;
  bool streaming;
}

/// 会话分组：ChatGPT 抽屉按「今天 / 昨天 / 过去 7 天 / 更早」分段。
class ConversationGroup {
  const ConversationGroup(this.label, this.items);

  final String label;
  final List<ConversationSummary> items;
}

/// 把会话按创建时间分组。分组顺序固定，空组不输出。
///
/// 不变量：传进来的每一条会话都会出现在某一组里（不会漏）；
/// `createdAt` 为空或来自未来的会话归到「更早」，保证不丢。
/// `now` 可注入，测试好造跨天边界。
List<ConversationGroup> groupConversations(
  List<ConversationSummary> rows, {
  DateTime? now,
}) {
  final reference = now ?? DateTime.now();
  final today = DateTime(reference.year, reference.month, reference.day);
  int daysAgo(DateTime time) {
    final day = DateTime(time.year, time.month, time.day);
    return today.difference(day).inDays;
  }

  final groups = <String, List<ConversationSummary>>{
    '今天': [],
    '昨天': [],
    '过去 7 天': [],
    '更早': [],
  };
  for (final row in rows) {
    final at = row.createdAt;
    if (at == null) {
      groups['更早']!.add(row);
      continue;
    }
    final diff = daysAgo(at);
    if (diff < 0) {
      // 未来时间是异常数据，跟无时间一样归「更早」，不让它冒充最新会话。
      groups['更早']!.add(row);
    } else if (diff == 0) {
      groups['今天']!.add(row);
    } else if (diff == 1) {
      groups['昨天']!.add(row);
    } else if (diff <= 7) {
      groups['过去 7 天']!.add(row);
    } else {
      groups['更早']!.add(row);
    }
  }
  return groups.entries
      .where((entry) => entry.value.isNotEmpty)
      .map((entry) => ConversationGroup(entry.key, entry.value))
      .toList();
}

class _ChatPageState extends State<ChatPage> {
  final _input = TextEditingController();
  final _scroll = ScrollController();
  final _scaffoldKey = GlobalKey<ScaffoldState>();
  final _items = <_Msg>[];
  final _events = <String, List<BusEvent>>{};
  final _subs = <String, StreamSubscription<BusEvent>>{};

  final _picker = ImagePicker();
  final _recorder = AudioRecorder();
  final _tts = FlutterTts();
  Timer? _recordTicker;

  bool _sending = false;
  bool _recording = false;
  int _recordSeconds = 0;
  String? _conversationId;
  String? _error;

  /// 正在进行的对话流。留住订阅是为了能「停止生成」：以前用 await for，
  /// 服务端一慢或卡住，用户除了杀进程没有别的办法中止。
  StreamSubscription<ChatStreamEvent>? _chatSub;

  /// 这一轮流式回答落在哪条消息上：停止/收尾时要把它置回非 streaming。
  _Msg? _streamPlaceholder;

  /// 已选但还没发出去的附件；发送成功后清空。
  final _pending = <UploadedAttachment>[];
  bool _uploading = false;

  List<ConversationSummary> _conversations = const [];
  bool _loadingConversations = false;
  String? _conversationsError;

  /// 只为「无真机时做界面核对」：`--dart-define=CHAT_PREVIEW=true` 会塞示例数据，
  /// 不开这个编译开关时这段代码不存在，正常包不受影响。
  static const _preview = bool.fromEnvironment('CHAT_PREVIEW');

  @override
  void initState() {
    super.initState();
    _input.addListener(_onInputChanged);
    _tts.setLanguage('zh-CN');
    _tts.setSpeechRate(0.5);
    if (_preview) {
      _conversations = [
        ConversationSummary(
            id: 'c1', title: '磁盘还剩多少', messageCount: 4, createdAt: DateTime.now()),
        ConversationSummary(
            id: 'c2',
            title: '清理 Xcode 缓存',
            messageCount: 2,
            createdAt: DateTime.now().subtract(const Duration(hours: 3))),
        ConversationSummary(
            id: 'c3',
            title: 'Agent 健康检查',
            messageCount: 6,
            createdAt: DateTime.now().subtract(const Duration(days: 1))),
      ];
      _items.addAll([
        _Msg.user('帮我看看 Mac 磁盘还剩多少'),
        _Msg.assistant(
          '磁盘 **46 GB** 可用，占 18%。缓存目录最占地方：\n\n'
          '```bash\n\$ df -h /\nFilesystem   Size  Used  Avail  Cap\n'
          '/dev/disk3  228Gi 9.6Gi  46Gi   18%\n```',
        ),
      ]);
    }
  }

  void _onInputChanged() => setState(() {});

  @override
  void dispose() {
    _chatSub?.cancel();
    for (final sub in _subs.values) {
      sub.cancel();
    }
    _recordTicker?.cancel();
    _recorder.dispose();
    _input.removeListener(_onInputChanged);
    _input.dispose();
    _scroll.dispose();
    super.dispose();
  }

  // ---------------------------------------------------------------- 会话

  Future<void> _openDrawer() async {
    _scaffoldKey.currentState?.openDrawer();
    await _loadConversations();
  }

  Future<void> _loadConversations() async {
    if (_preview) return; // 预览模式用假数据，不打网络
    if (_loadingConversations) return;
    setState(() {
      _loadingConversations = true;
      _conversationsError = null;
    });
    try {
      final rows = await api.conversations();
      if (!mounted) return;
      setState(() {
        _conversations = rows;
        _loadingConversations = false;
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _loadingConversations = false;
        _conversationsError = '$exc';
      });
    }
  }

  Future<void> _switchTo(ConversationSummary conversation) async {
    Navigator.of(context).pop();
    if (_preview) {
      setState(() => _conversationId = conversation.id);
      return;
    }
    setState(() {
      _conversationId = conversation.id;
      _items.clear();
      _events.clear();
      _error = null;
      _sending = true;
    });
    try {
      final rows = await api.messages(conversation.id);
      if (!mounted) return;
      setState(() {
        for (final row in rows) {
          if (row.role == 'user') {
            _items.add(_Msg.user(row.content));
          } else {
            _items.add(_Msg.history(row.content, taskId: row.taskId));
          }
        }
        _sending = false;
      });
      _scrollToEnd();
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _sending = false;
        _error = '$exc';
      });
    }
  }

  void _newConversation() {
    setState(() {
      _items.clear();
      _conversationId = null;
      _events.clear();
      _pending.clear();
      _error = null;
    });
  }

  // ---------------------------------------------------------------- 发送

  Future<void> _send() async {
    final text = _input.text.trim();
    if (text.isEmpty || _sending) return;
    _input.clear();
    final files = List<UploadedAttachment>.from(_pending);
    setState(() {
      _items.add(_Msg.user(text, files: files));
      _pending.clear();
      _error = null;
    });
    await _runStream(text, files);
  }

  /// 重新生成：丢掉最后一条用户消息之后的内容，用同样的输入再跑一次。
  Future<void> _regenerate() async {
    final index = _items.lastIndexWhere((item) => item.role == 'user');
    if (index < 0 || _sending) return;
    final last = _items[index];
    setState(() => _items.removeRange(index + 1, _items.length));
    await _runStream(last.text, last.files);
  }

  Future<void> _editAndResend(_Msg target) async {
    final controller = TextEditingController(text: target.text);
    final edited = await showDialog<String>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        backgroundColor: Tone.surface,
        title: Text('编辑后重发', style: tTitle().copyWith(fontSize: 15)),
        content: TextField(
          controller: controller,
          minLines: 1,
          maxLines: 6,
          autofocus: true,
          style: tLabel().copyWith(fontSize: 15, color: Tone.ink),
        ),
        actions: [
          GhostButton('取消', onPressed: () => Navigator.of(dialogContext).pop()),
          PrimaryButton(
            '重发',
            onPressed: () => Navigator.of(dialogContext).pop(controller.text),
          ),
        ],
      ),
    );
    if (edited == null || edited.trim().isEmpty || !mounted) return;
    final index = _items.indexOf(target);
    if (index < 0) return;
    setState(() => _items.removeRange(index, _items.length));
    await _runStream(edited.trim(), target.files);
  }

  /// 真正的发送：走 SSE，边收边写进占位消息。
  Future<void> _runStream(String text, List<UploadedAttachment> files) async {
    if (_preview) return;
    setState(() => _sending = true);

    final placeholder = _Msg.placeholder();
    _streamPlaceholder = placeholder;
    setState(() => _items.add(placeholder));
    _scrollToEnd();

    try {
      var conversationId = _conversationId;
      if (conversationId == null) {
        // 先建会话：/api/chat 不回 conversation_id，不主动建就会一句一会话
        conversationId = await api.createConversation(
          text.length > 40 ? text.substring(0, 40) : text,
        );
        _conversationId = conversationId;
      }

      // 用 listen 而不是 await for：订阅要留住，用户点「停止」才取消得掉。
      _chatSub = api.chatStream(
        text,
        conversationId: conversationId,
        attachments: files.map((file) => file.id).toList(),
      ).listen(
        (event) {
          if (!mounted) return;
          switch (event.event) {
            case 'meta':
              final id = '${event.data['conversation_id'] ?? ''}';
              if (id.isNotEmpty) _conversationId = id;
            case 'delta':
              setState(() => placeholder.text += event.text);
              _scrollToEnd();
            case 'task':
              final result = ChatResult.fromJson(event.data);
              setState(() {
                placeholder.task = result;
                placeholder.taskId = result.taskId;
                placeholder.streaming = false;
                if (placeholder.text.trim().isEmpty) {
                  placeholder.text = result.reply;
                }
              });
              if (result.taskId != null) _listenTask(result.taskId!);
            case 'error':
              setState(() => _error = '${event.data['message'] ?? '对话失败'}');
            case 'done':
              setState(() => placeholder.streaming = false);
          }
        },
        onError: (Object exc) {
          if (mounted) setState(() => _error = '$exc');
          _endStream();
        },
        onDone: _endStream,
        cancelOnError: true,
      );
    } catch (exc) {
      if (mounted) setState(() => _error = '$exc');
      _endStream();
    }
  }

  /// 收尾：把这一轮的状态复位。幂等 —— 正常结束 / 出错 / 用户停止都走这里。
  void _endStream() {
    final placeholder = _streamPlaceholder;
    _streamPlaceholder = null;
    _chatSub = null;
    if (!mounted) return;
    setState(() {
      _sending = false;
      if (placeholder != null) {
        placeholder.streaming = false;
        // 一个字都没收到、也没有方案：别留一个空气泡
        if (placeholder.text.trim().isEmpty && placeholder.task == null) {
          _items.remove(placeholder);
        }
      }
    });
    _scrollToEnd();
  }

  /// 用户主动停止生成：取消订阅，已经收到的部分回答留着。
  void _stopStreaming() {
    final sub = _chatSub;
    _chatSub = null;
    sub?.cancel();
    _endStream();
  }

  void _listenTask(String taskId) {
    _subs[taskId]?.cancel();
    _subs[taskId] = api.eventStream(Paths.taskEvents(taskId)).listen(
      (event) {
        if (!mounted) return;
        setState(() => _events.putIfAbsent(taskId, () => []).add(event));
        // 任务到终态就摘掉订阅：以前只增不减，一场长对话下来订阅越积越多，
        // 每条都还连着一条 SSE。
        if (_isTerminalEvent(event)) {
          _subs.remove(taskId)?.cancel();
        }
      },
      onError: (_) {
        // 任务流断了不影响使用：详情页还能手动刷新
        _subs.remove(taskId)?.cancel();
      },
      cancelOnError: true,
    );
  }

  /// 事件里出现终态才算结束（文案与服务端 `→ succeeded` 一致）。
  static bool _isTerminalEvent(BusEvent event) {
    if (event.kind != 'task_status') return false;
    return RegExp(r'→\s*(succeeded|failed|partial|cancelled|rejected)')
        .hasMatch(event.message);
  }

  // ---------------------------------------------------------------- 附件

  /// ＋ 号：相册 / 拍照 / 文件，三条都通到同一个上传接口。
  Future<void> _pickAttachments() async {
    final choice = await showIosSheet<String>(
      context,
      builder: (sheetContext) => Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          _sheetRow(Icons.photo_library_outlined, '照片', 'gallery', sheetContext),
          _sheetRow(Icons.photo_camera_outlined, '拍照', 'camera', sheetContext),
          _sheetRow(Icons.attach_file, '文件', 'file', sheetContext),
          const SizedBox(height: 8),
        ],
      ),
    );
    if (choice == null || !mounted) return;

    try {
      if (choice == 'gallery') {
        final picked = await _picker.pickMultiImage();
        for (final file in picked) {
          await _upload(await file.readAsBytes(), file.name,
              contentType: file.mimeType);
        }
      } else if (choice == 'camera') {
        final shot = await _picker.pickImage(source: ImageSource.camera);
        if (shot != null) {
          await _upload(await shot.readAsBytes(), shot.name,
              contentType: shot.mimeType);
        }
      } else {
        // file_picker 13 起是静态方法，PlatformFile 自带 xFile（能直接读字节，
        // 不用再传 withData，大文件不会一次性全塞进内存）
        final files = await FilePicker.pickFiles();
        for (final file in files) {
          await _upload(await file.xFile.readAsBytes(), file.name);
        }
      }
    } catch (exc) {
      if (mounted) setState(() => _error = '选文件失败：$exc');
    }
  }

  Widget _sheetRow(
      IconData icon, String label, String value, BuildContext sheetContext) {
    return SheetAction(icon, label, value: value, sheetContext: sheetContext);
  }

  Future<void> _upload(Uint8List bytes, String name, {String? contentType}) async {
    setState(() => _uploading = true);
    try {
      final uploaded = await api.uploadAttachment(bytes, name, contentType: contentType);
      if (!mounted) return;
      setState(() => _pending.add(uploaded));
    } catch (exc) {
      if (!mounted) return;
      setState(() => _error = '上传失败：$exc');
    } finally {
      if (mounted) setState(() => _uploading = false);
    }
  }

  // ---------------------------------------------------------------- 语音

  /// 点一下开始录，再点一下结束 → 传服务端 ASR → 文字填进输入框。
  Future<void> _toggleRecording() async {
    if (_recording) {
      await _stopRecording();
      return;
    }
    try {
      if (!await _recorder.hasPermission()) {
        setState(() => _error = '没有录音权限：去系统设置里给「小小」开麦克风');
        return;
      }
      final dir = await getTemporaryDirectory();
      final path =
          '${dir.path}/xiaoxiao_${DateTime.now().millisecondsSinceEpoch}.m4a';
      await _recorder.start(const RecordConfig(encoder: AudioEncoder.aacLc), path: path);
      if (!mounted) return;
      setState(() {
        _recording = true;
        _recordSeconds = 0;
      });
      _recordTicker?.cancel();
      _recordTicker = Timer.periodic(const Duration(seconds: 1), (_) {
        if (mounted) setState(() => _recordSeconds++);
      });
    } catch (exc) {
      if (mounted) setState(() => _error = '录音启动失败：$exc');
    }
  }

  Future<void> _stopRecording() async {
    _recordTicker?.cancel();
    setState(() => _recording = false);
    try {
      final path = await _recorder.stop();
      if (path == null) return;
      // 用 XFile 读字节：既能在 Android 上读真实路径，也能在 web 预览里读 blob
      final bytes = await XFile(path).readAsBytes();
      setState(() => _sending = true);
      final text = (await api.transcribe(bytes, path.split('/').last)).trim();
      if (!mounted) return;
      setState(() {
        _sending = false;
        if (text.isEmpty) {
          _error = '这段没听出文字，再说一次';
        } else {
          _input.text = text;
          _input.selection = TextSelection.collapsed(offset: text.length);
        }
      });
    } catch (exc) {
      if (!mounted) return;
      setState(() {
        _sending = false;
        _error = '转文字失败：$exc';
      });
    }
  }

  Future<void> _speak(String text) async {
    try {
      await _tts.stop();
      await _tts.speak(text.replaceAll(RegExp(r'[#*`>\-]{1,}'), ''));
    } catch (exc) {
      if (mounted) setState(() => _error = '朗读失败：$exc');
    }
  }

  // ---------------------------------------------------------------- 消息菜单

  Future<void> _showMessageMenu(_Msg item) async {
    final action = await showIosSheet<String>(
      context,
      builder: (sheetContext) => Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          _sheetRow(Icons.copy, '复制', 'copy', sheetContext),
          if (item.role == 'assistant')
            _sheetRow(Icons.volume_up_outlined, '朗读', 'speak', sheetContext),
          if (item.role == 'assistant')
            _sheetRow(Icons.refresh, '重新生成', 'regenerate', sheetContext),
          if (item.role == 'user')
            _sheetRow(Icons.edit_outlined, '编辑重发', 'edit', sheetContext),
          const SizedBox(height: 8),
        ],
      ),
    );
    if (action == null || !mounted) return;
    switch (action) {
      case 'copy':
        await Clipboard.setData(ClipboardData(text: item.text));
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
              content: Text('已复制', style: tLabel()),
              backgroundColor: Tone.surfaceHigh,
            ),
          );
        }
      case 'speak':
        await _speak(item.text);
      case 'regenerate':
        await _regenerate();
      case 'edit':
        await _editAndResend(item);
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

  void _openTask(String taskId) {
    Navigator.of(context).push(
      MaterialPageRoute(builder: (_) => TaskDetailPage(taskId: taskId)),
    );
  }

  // ---------------------------------------------------------------- 构建

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      key: _scaffoldKey,
      body: GlowBackground(
        child: Column(
        children: [
          _topBar(),
          Expanded(
            child: _items.isEmpty && _error == null
                ? _homeEmpty()
                : ListView.builder(
                    controller: _scroll,
                    padding: const EdgeInsets.fromLTRB(s16, s16, s16, s12),
                    itemCount: _items.length + (_error == null ? 0 : 1),
                    itemBuilder: (context, index) {
                      if (_error != null && index == _items.length) {
                        return ErrBox(_error!,
                            onRetry: () => setState(() => _error = null));
                      }
                      final item = _items[index];
                      if (item.role == 'user') return _userBubble(item);
                      return _assistantBlock(item);
                    },
                  ),
          ),
          _composer(),
        ],
        ),
      ),
      drawer: _drawer(),
    );
  }

  Widget _topBar() {
    return SafeArea(
      bottom: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(s12, 6, s12, 6),
        child: SizedBox(
          height: 50,
          child: Row(
            children: [
              _RoundIcon(icon: Icons.menu, tooltip: '菜单', onTap: _openDrawer),
              Expanded(
                child: Column(
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    Text('新对话', style: tTitle()),
                    const SizedBox(height: 1),
                    Text('小小 · 在线', style: tMeta()),
                  ],
                ),
              ),
              _RoundIcon(icon: Icons.add, tooltip: '新会话', onTap: _newConversation),
            ],
          ),
        ),
      ),
    );
  }

  /// 空态首页：一枚「小」标记 + 一句问候 + 三条能直接点走的建议。
  Widget _homeEmpty() {
    final hour = DateTime.now().hour;
    final greeting = hour < 6
        ? '还没睡？'
        : hour < 12
            ? '早上好，要做点什么？'
            : hour < 18
                ? '下午好，要做点什么？'
                : '晚上好，要做点什么？';
    const suggestions = <String>[
      '帮我看看 Downloads 里有哪些文件可以清理',
      '分析最近一次项目构建失败的原因',
      '总结这周 Git 提交并生成周报',
    ];
    void fill(String text) => setState(() {
          _input.text = text;
          _input.selection = TextSelection.collapsed(offset: text.length);
        });
    return ListView(
      padding: EdgeInsets.fromLTRB(s24, 44, s24, 24 + widget.bottomInset),
      children: [
        Center(
          child: Container(
            width: 56,
            height: 56,
            alignment: Alignment.center,
            decoration: BoxDecoration(
              shape: BoxShape.circle,
              color: Colors.white.withValues(alpha: 0.72),
              border: Border.all(color: Colors.white, width: 1),
              boxShadow: Tone.cardShadow,
            ),
            child: Text(
              '小',
              style: tTitle().copyWith(fontSize: 22, color: Tone.brass),
            ),
          ),
        ),
        const SizedBox(height: s20),
        Center(
          child: Text(
            greeting,
            textAlign: TextAlign.center,
            style: tTitle2().copyWith(fontSize: 21, letterSpacing: -0.5),
          ),
        ),
        const SizedBox(height: 6),
        Center(
          child: Text(
            '我会先给计划，关键操作等你批准再动手。',
            textAlign: TextAlign.center,
            style: tLabel(),
          ),
        ),
        const SizedBox(height: 28),
        for (final text in suggestions)
          GlassCard(
            margin: const EdgeInsets.only(bottom: s10),
            padding: const EdgeInsets.fromLTRB(s14, 13, s10, 13),
            radius: 18,
            onTap: () => fill(text),
            child: Row(
              children: [
                Expanded(
                  child: Text(
                    text,
                    style: tBody().copyWith(fontSize: 13.5, height: 1.45),
                  ),
                ),
                const SizedBox(width: s8),
                const Chevron(),
              ],
            ),
          ),
      ],
    );
  }

  Widget _drawer() {
    return Drawer(
      width: 320,
      backgroundColor: Tone.surface,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.horizontal(right: Radius.circular(16)),
      ),
      child: SafeArea(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: const EdgeInsets.fromLTRB(s20, 14, s12, 6),
              child: Text('历史', style: tTitle2()),
            ),
            _drawerRow(Icons.edit_square, '新对话', SquircleIcon.blue, () {
              Navigator.of(context).pop();
              _newConversation();
            }),
            Padding(
              padding: const EdgeInsets.fromLTRB(s20, s16, s20, 2),
              child: Text('最近', style: tCaption().copyWith(color: Tone.muted)),
            ),
            Expanded(
              child: _loadingConversations && _conversations.isEmpty
                  ? const Center(child: Spinner(size: 16))
                  : _conversationsError != null && _conversations.isEmpty
                      ? Padding(
                          padding: const EdgeInsets.symmetric(
                              horizontal: s20, vertical: s8),
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Text('拉不到会话列表', style: tLabel()),
                              const SizedBox(height: s4),
                              Text(_conversationsError!,
                                  style: tMeta().copyWith(color: Tone.danger)),
                              const SizedBox(height: s8),
                              GhostButton('重试', onPressed: _loadConversations),
                            ],
                          ),
                        )
                      : _conversations.isEmpty
                          ? Padding(
                              padding: const EdgeInsets.symmetric(
                                  horizontal: s20, vertical: s8),
                              child: Text('还没有历史会话',
                                  style: tLabel().copyWith(color: Tone.muted)),
                            )
                          : ListView(
                              padding: EdgeInsets.zero,
                              children: [
                                for (final group
                                    in groupConversations(_conversations))
                                  _conversationGroup(group),
                              ],
                            ),
            ),
            Divider(height: 1, color: Tone.hairline),
            _drawerRow(Icons.search, '会话搜索', SquircleIcon.gray,
                () => _pushPage(const SearchPage())),
            _drawerRow(Icons.memory, 'Agent', SquircleIcon.purple,
                () => _pushPage(const AgentsPage())),
            _drawerRow(
                Icons.tune,
                '更多',
                SquircleIcon.blue,
                () => _pushPage(MorePage(onOpenSettings: _openSettingsFromDrawer))),
            Divider(height: 1, color: Tone.hairline),
            _userFooter(),
          ],
        ),
      ),
    );
  }

  Widget _userFooter() {
    final settings = AppSettings.instance;
    final server =
        settings.configured ? _shortServer(settings.baseUrl) : '未连接服务器';
    return Pressable(
      onTap: () => _pushPage(const SettingsPage()),
      flash: true,
      shrink: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(s20, 12, s16, 14),
        child: Row(
          children: [
            Container(
              width: 32,
              height: 32,
              decoration: BoxDecoration(
                color: Tone.brass,
                borderRadius: BorderRadius.circular(9),
              ),
              alignment: Alignment.center,
              child: const Text(
                '小',
                style: TextStyle(
                  color: Colors.white,
                  fontSize: 16,
                  fontWeight: FontWeight.w600,
                ),
              ),
            ),
            const SizedBox(width: s12),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('小小',
                      style: tBody().copyWith(fontWeight: FontWeight.w500)),
                  const SizedBox(height: 1),
                  Text(server,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: tMeta()),
                ],
              ),
            ),
            const Chevron(),
          ],
        ),
      ),
    );
  }

  /// 把 http://192.168.1.8:8765 压成 192.168.1.8:8765，省掉协议头。
  String _shortServer(String url) {
    var value = url.trim();
    for (final scheme in ['https://', 'http://']) {
      if (value.startsWith(scheme)) {
        value = value.substring(scheme.length);
        break;
      }
    }
    if (value.endsWith('/')) value = value.substring(0, value.length - 1);
    return value.isEmpty ? '未连接服务器' : value;
  }

  /// 一组会话：分组标题 + 该组各行（iOS 里「今天 / 昨天 / 更早」的分段）。
  Widget _conversationGroup(ConversationGroup group) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(s20, s12, s20, 4),
          child: Text(group.label,
              style: tCaption().copyWith(color: Tone.muted)),
        ),
        for (final row in group.items) _conversationRow(row),
      ],
    );
  }

  Widget _conversationRow(ConversationSummary row) {
    final active = row.id == _conversationId;
    return Pressable(
      onTap: () => _switchTo(row),
      flash: true,
      shrink: false,
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: s20, vertical: 9),
        color: active ? Tone.brass.withValues(alpha: 0.1) : null,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              row.title.isEmpty ? '未命名会话' : row.title,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: tBody().copyWith(
                fontWeight: active ? FontWeight.w600 : FontWeight.w400,
                color: active ? Tone.brass : Tone.ink,
              ),
            ),
            const SizedBox(height: 1),
            Text(
              '${row.messageCount} 条 · ${shortTime(row.createdAt)}',
              style: tMeta(),
            ),
          ],
        ),
      ),
    );
  }

  /// 抽屉里推页面：先关抽屉再推，返回时抽屉不会再弹出来。
  void _pushPage(Widget page) {
    Navigator.of(context).pop();
    Navigator.of(context).push(MaterialPageRoute(builder: (_) => page));
  }

  void _openSettingsFromDrawer() {
    Navigator.of(context).push(MaterialPageRoute(builder: (_) => const SettingsPage()));
  }

  Widget _drawerRow(
      IconData icon, String label, Color color, VoidCallback onTap) {
    return Pressable(
      onTap: onTap,
      flash: true,
      shrink: false,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: s20, vertical: 10),
        child: Row(
          children: [
            SquircleIcon(icon, color: color),
            const SizedBox(width: s12),
            Expanded(child: Text(label, style: tBody())),
          ],
        ),
      ),
    );
  }

  /// 用户消息：系统蓝气泡，右对齐，左下角收一个小尖（iOS「信息」的长相）。
  /// 全屏唯一有底色的消息，长按出菜单。
  Widget _userBubble(_Msg item) {
    return Align(
      alignment: Alignment.centerRight,
      child: GestureDetector(
        onLongPress: () => _showMessageMenu(item),
        child: Container(
          margin: const EdgeInsets.only(bottom: s12, left: 56),
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 9),
          decoration: BoxDecoration(
            color: Tone.brass,
            borderRadius: const BorderRadius.only(
              topLeft: Radius.circular(20),
              topRight: Radius.circular(20),
              bottomLeft: Radius.circular(20),
              bottomRight: Radius.circular(6),
            ),
          ),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              for (final file in item.files) _attachmentBubble(file),
              SelectableText(
                item.text,
                style: tBody().copyWith(color: Colors.white, height: 1.35),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _attachmentBubble(UploadedAttachment file) {
    if (file.isImage) {
      return Padding(
        padding: const EdgeInsets.only(bottom: 6),
        child: ClipRRect(
          borderRadius: BorderRadius.circular(10),
          child: Image.network(
            api.attachmentUrl(file.id),
            headers: {
              if (api.settings.token.isNotEmpty) 'X-API-Token': api.settings.token,
            },
            width: 180,
            fit: BoxFit.cover,
            errorBuilder: (context, error, trace) => Container(
              width: 180,
              height: 90,
              color: Tone.surface,
              alignment: Alignment.center,
              child: Text(file.name, style: tMeta(), maxLines: 2),
            ),
          ),
        ),
      );
    }
    return Padding(
      padding: const EdgeInsets.only(bottom: 6),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          const Icon(Icons.insert_drive_file_outlined,
              size: 14, color: Colors.white70),
          const SizedBox(width: 6),
          ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 190),
            child: Text(file.name,
                style: tCaption().copyWith(color: Colors.white),
                maxLines: 1,
                overflow: TextOverflow.ellipsis),
          ),
        ],
      ),
    );
  }

  /// 助手消息：没有头像、没有气泡、全宽 markdown，长按出菜单。
  Widget _assistantBlock(_Msg item) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        GestureDetector(
          onLongPress: () => _showMessageMenu(item),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.end,
            children: [
              Expanded(
                child: item.text.isEmpty && item.streaming
                    ? Padding(
                        padding: const EdgeInsets.symmetric(vertical: 6),
                        child: Text('…', style: tLabel().copyWith(color: Tone.muted)),
                      )
                    : _markdown(item.text),
              ),
              if (item.streaming)
                const Padding(
                  padding: EdgeInsets.only(left: 4, bottom: 4),
                  child: _Caret(),
                ),
            ],
          ),
        ),
        if (item.task != null)
          _planBlock(item, _events[item.taskId] ?? [])
        else if (item.taskId != null)
          _taskLink(item.taskId!),
        if (item.text.trim().isNotEmpty && !item.streaming) _messageActions(item),
      ],
    );
  }

  /// 每条助手消息下面的极小操作条：复制 / 朗读 / 重新生成。
  Widget _messageActions(_Msg item) {
    return Padding(
      padding: const EdgeInsets.only(bottom: s16, top: 2),
      child: Row(
        children: [
          _miniAction(Icons.copy, '复制', () async {
            await Clipboard.setData(ClipboardData(text: item.text));
          }),
          _miniAction(Icons.volume_up_outlined, '朗读', () => _speak(item.text)),
          _miniAction(Icons.refresh, '重新生成', _regenerate),
        ],
      ),
    );
  }

  Widget _miniAction(IconData icon, String tooltip, Future<void> Function() action) {
    return Tooltip(
      message: tooltip,
      child: Pressable(
        onTap: () => unawaited(action()),
        child: Padding(
          padding: const EdgeInsets.only(right: s12, top: 4, bottom: 4),
          child: Icon(icon, size: 16, color: Tone.muted),
        ),
      ),
    );
  }

  Widget _markdown(String text) {
    return Padding(
      padding: const EdgeInsets.only(bottom: s16, right: 8),
      child: MarkdownBody(
        data: text,
        selectable: true,
        styleSheet: MarkdownStyleSheet.fromTheme(Theme.of(context)).copyWith(
          p: tLabel().copyWith(fontSize: 15, color: Tone.ink, height: 1.62),
          h1: tTitle(),
          h2: tTitle().copyWith(fontSize: 15),
          h3: tTitle().copyWith(fontSize: 15),
          strong: tLabel().copyWith(
              fontSize: 15, color: Tone.ink, fontWeight: FontWeight.w500),
          em: tLabel().copyWith(fontSize: 15, color: Tone.ink),
          a: tLabel().copyWith(fontSize: 15, color: Tone.brass),
          code: numStyle.copyWith(fontSize: 13, color: Tone.ink),
          codeblockDecoration: BoxDecoration(
            color: Tone.surfaceHigh,
            borderRadius: BorderRadius.circular(rControl),
          ),
          codeblockPadding: const EdgeInsets.all(s12),
          blockquote: tLabel().copyWith(color: Tone.ink2),
          blockquoteDecoration: BoxDecoration(
            border: Border(left: BorderSide(color: Tone.brass, width: 2)),
          ),
          listBullet: tLabel().copyWith(fontSize: 15, color: Tone.ink),
          horizontalRuleDecoration: BoxDecoration(
            border: Border(top: BorderSide(color: Tone.hairline)),
          ),
        ),
      ),
    );
  }

  Widget _planBlock(_Msg item, List<BusEvent> events) {
    final result = item.task!;
    return Container(
      margin: const EdgeInsets.only(bottom: s12),
      padding: const EdgeInsets.all(s16),
      decoration: BoxDecoration(
        color: Tone.surface,
        borderRadius: BorderRadius.circular(rCard),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              const SquircleIcon(Icons.route, color: SquircleIcon.indigo),
              const SizedBox(width: s12),
              Expanded(
                child: Text(
                  result.planTitle ?? '子任务方案',
                  style: tCallout().copyWith(fontWeight: FontWeight.w600),
                ),
              ),
              StatusDot(result.status ?? '',
                  label: statusLabel(result.status ?? '')),
            ],
          ),
          const SizedBox(height: s12),
          for (var i = 0; i < result.subtasks.length; i++)
            _subtaskRow(result.subtasks[i], index: i),
          for (var i = 0; i < result.planSteps.length; i++)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 3),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  SizedBox(
                    width: 24,
                    child: Text('${i + 1}',
                        style: numStyle.copyWith(color: Tone.muted)),
                  ),
                  Expanded(child: Text(result.planSteps[i], style: tBody())),
                ],
              ),
            ),
          if (result.workingDirectory != null) ...[
            const SizedBox(height: s8),
            Text('工作目录 ${result.workingDirectory}',
                style: tCaption().copyWith(color: Tone.muted)),
          ],
          if (events.isNotEmpty) ...[
            const SizedBox(height: s12),
            for (final event in events.reversed.take(5).toList().reversed)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 2),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    SizedBox(
                        width: 40,
                        child: Text(shortTime(event.at), style: tMeta())),
                    Expanded(
                      child: Text(
                        event.message.isEmpty ? event.kind : event.message,
                        style: tCaption().copyWith(color: Tone.ink2),
                      ),
                    ),
                  ],
                ),
              ),
          ],
          if (result.awaitingApproval) ...[
            const SizedBox(height: s8),
            Text(
              '检测到高风险操作，任务已暂停；请进入详情页确认后继续。',
              style: tCaption().copyWith(color: Tone.brass),
            ),
          ],
          const SizedBox(height: s16),
          Row(
            children: [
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
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 24,
            child: Text('${index + 1}', style: numStyle.copyWith(color: Tone.muted)),
          ),
          Expanded(child: Text(subtask.title, style: tLabel())),
          const SizedBox(width: s8),
          TinyTag(subtask.capability),
          if (subtask.requiresApproval) ...[
            const SizedBox(width: s4),
            TinyTag('需确认', color: Tone.brass),
          ],
          if (subtask.dependsOn.isNotEmpty) ...[
            const SizedBox(width: s4),
            TinyTag('依赖 ${subtask.dependsOn.join(",")}'),
          ],
        ],
      ),
    );
  }

  Widget _taskLink(String taskId) {
    return Padding(
      padding: const EdgeInsets.only(bottom: s16),
      child: Align(
        alignment: Alignment.centerLeft,
        child: GhostButton('查看任务 $taskId', onPressed: () => _openTask(taskId)),
      ),
    );
  }

  /// 输入栏：悬浮胶囊。空输入只有 ＋/🎙，有字才出现发送键；录音时换成波形 + 计时。
  Widget _composer() {
    final hasText = _input.text.trim().isNotEmpty;
    return Padding(
      padding: EdgeInsets.fromLTRB(s12, s4, s12, 8 + widget.bottomInset),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (_pending.isNotEmpty || _uploading)
            Padding(
              padding: const EdgeInsets.only(bottom: s8, left: s4, right: s4),
              child: Wrap(
                spacing: s8,
                runSpacing: s8,
                children: [
                  for (final file in _pending) _chip(file),
                  if (_uploading)
                    Chip(
                      backgroundColor: Tone.surface,
                      side: BorderSide(color: Tone.hairline),
                      avatar: SizedBox(
                        width: 10,
                        height: 10,
                        child: CircularProgressIndicator(
                            strokeWidth: 1.5, color: Tone.muted),
                      ),
                      label: Text('上传中', style: tMeta()),
                    ),
                ],
              ),
            ),
          // 悬浮玻璃胶囊：半透明白 + 白描边 + 背后模糊。
          ClipRRect(
            borderRadius: BorderRadius.circular(26),
            child: BackdropFilter(
              filter: ImageFilter.blur(sigmaX: 16, sigmaY: 16),
              child: Container(
            decoration: BoxDecoration(
              color: Colors.white.withValues(alpha: 0.62),
              borderRadius: BorderRadius.circular(26),
              border: Border.all(
                color: _recording
                    ? Tone.danger.withValues(alpha: 0.5)
                    : Colors.white,
                width: 1,
              ),
              boxShadow: Tone.cardShadow,
            ),
            padding: const EdgeInsets.fromLTRB(6, 4, 6, 4),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                _ComposerIcon(icon: Icons.add, tooltip: '附件', onTap: _pickAttachments),
                Expanded(
                  child: _recording
                      ? Padding(
                          padding:
                              const EdgeInsets.symmetric(horizontal: 8, vertical: 9),
                          child: Row(
                            children: [
                              const _Wave(),
                              const SizedBox(width: 10),
                              Text(
                                '${_recordSeconds}s',
                                style: numStyle.copyWith(color: Tone.muted),
                              ),
                              const SizedBox(width: 8),
                              Text('再点一下结束', style: tMeta()),
                            ],
                          ),
                        )
                      : Padding(
                          padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 4),
                          child: TextField(
                            controller: _input,
                            minLines: 1,
                            maxLines: 4,
                            textInputAction: TextInputAction.send,
                            onSubmitted: (_) => _send(),
                            cursorColor: Tone.brass,
                            style: tLabel().copyWith(fontSize: 15, color: Tone.ink),
                            decoration: InputDecoration(
                              isDense: true,
                              filled: false,
                              border: InputBorder.none,
                              enabledBorder: InputBorder.none,
                              focusedBorder: InputBorder.none,
                              hintText: '发消息…',
                              hintStyle:
                                  tBody().copyWith(color: Tone.muted),
                            ),
                          ),
                        ),
                ),
                if (_recording)
                  Padding(
                    padding: const EdgeInsets.only(left: 2),
                    child: SizedBox(
                      width: 32,
                      height: 32,
                      child: Pressable(
                        onTap: _toggleRecording,
                        child: Container(
                          decoration: BoxDecoration(
                              color: Tone.danger, shape: BoxShape.circle),
                          child: const Icon(Icons.stop_rounded,
                              size: 18, color: Colors.white),
                        ),
                      ),
                    ),
                  )
                else if (hasText)
                  Padding(
                    padding: const EdgeInsets.only(left: 2),
                    child: SizedBox(
                      width: 32,
                      height: 32,
                      child: _sending
                          // 生成中：按钮变成「停止」。以前这里是个转圈且不可点，
                          // 服务端一旦卡住，用户唯一的出路是杀进程。
                          ? Pressable(
                              onTap: _stopStreaming,
                              child: Container(
                                decoration: BoxDecoration(
                                  color: Tone.surface,
                                  shape: BoxShape.circle,
                                  border: Border.all(color: Tone.hairline),
                                ),
                                child: Icon(Icons.stop_rounded,
                                    size: 18, color: Tone.ink),
                              ),
                            )
                          : Pressable(
                              onTap: _send,
                              child: Container(
                                decoration: BoxDecoration(
                                  color: Tone.brass,
                                  shape: BoxShape.circle,
                                ),
                                child: Icon(Icons.arrow_upward,
                                    size: 18, color: Tone.onAccent),
                              ),
                            ),
                    ),
                  )
                else
                  _ComposerIcon(
                    icon: Icons.mic_none,
                    tooltip: '语音',
                    onTap: _toggleRecording,
                  ),
              ],
            ),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _chip(UploadedAttachment file) {
    return Container(
      padding: const EdgeInsets.fromLTRB(8, 5, 6, 5),
      decoration: BoxDecoration(
        color: Tone.surface,
        borderRadius: BorderRadius.circular(9),
        border: Border.all(color: Tone.hairline),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(
            file.isImage ? Icons.image_outlined : Icons.insert_drive_file_outlined,
            size: 14,
            color: Tone.ink2,
          ),
          const SizedBox(width: 6),
          ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 150),
            child: Text(file.name,
                style: tMeta(), maxLines: 1, overflow: TextOverflow.ellipsis),
          ),
          const SizedBox(width: 4),
          Pressable(
            onTap: () => setState(() => _pending.remove(file)),
            child: Icon(Icons.close, size: 13, color: Tone.muted),
          ),
        ],
      ),
    );
  }
}

/// 顶栏的圆钮：34px，细边，无底色。
/// 顶栏的图标键：iOS 的导航栏按钮就是一颗蓝色字形 —— 无描边、无底色、44pt 热区。
class _RoundIcon extends StatelessWidget {
  const _RoundIcon({required this.icon, required this.tooltip, required this.onTap});

  final IconData icon;
  final String tooltip;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return Tooltip(
      message: tooltip,
      child: Pressable(
        onTap: onTap,
        flash: false,
        shrink: true,
        radius: 999,
        child: Container(
          width: 34,
          height: 34,
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            color: Colors.white.withValues(alpha: 0.6),
            border: Border.all(color: Colors.white, width: 1),
          ),
          child: Icon(icon, size: 19, color: Tone.ink),
        ),
      ),
    );
  }
}

/// 输入栏里的图标键：32px，无底色。
class _ComposerIcon extends StatelessWidget {
  const _ComposerIcon({required this.icon, required this.tooltip, required this.onTap});

  final IconData icon;
  final String tooltip;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return Tooltip(
      message: tooltip,
      child: Pressable(
        onTap: onTap,
        child: SizedBox(
          width: 32,
          height: 32,
          child: Icon(icon, size: 20, color: Tone.ink2),
        ),
      ),
    );
  }
}

/// 流式光标：一个闪烁的竖条表示「还在写」。
class _Caret extends StatefulWidget {
  const _Caret();

  @override
  State<_Caret> createState() => _CaretState();
}

class _CaretState extends State<_Caret> with SingleTickerProviderStateMixin {
  late final AnimationController _controller = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 1000),
  )..repeat();

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return FadeTransition(
      opacity: _controller.drive(
        TweenSequence<double>([
          TweenSequenceItem(tween: ConstantTween(1), weight: 50),
          TweenSequenceItem(tween: ConstantTween(0), weight: 50),
        ]),
      ),
      child: Container(width: 2, height: 14, color: Tone.brass),
    );
  }
}

/// 录音时的波形：五根柱子错峰呼吸，纯装饰，不代表音量。
class _Wave extends StatefulWidget {
  const _Wave();

  @override
  State<_Wave> createState() => _WaveState();
}

class _WaveState extends State<_Wave> with SingleTickerProviderStateMixin {
  late final AnimationController _controller = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 900),
  )..repeat(reverse: true);

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    const heights = [6.0, 12.0, 16.0, 9.0, 13.0];
    return AnimatedBuilder(
      animation: _controller,
      builder: (context, _) => Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          for (var i = 0; i < heights.length; i++)
            Container(
              width: 2,
              height: heights[i] * (0.6 + 0.4 * ((_controller.value + i * 0.2) % 1)),
              margin: const EdgeInsets.only(right: 2),
              color: Tone.brass,
            ),
        ],
      ),
    );
  }
}
