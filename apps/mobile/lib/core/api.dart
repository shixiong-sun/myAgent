/// HTTP 客户端：所有请求走这里，令牌只在这一处拼。
///
/// 为什么手写而不用生成的 SDK：接口就十来个、字段由服务端的
/// `test_mobile_api_contract.py` 锁住，手写能把「错误怎么显示给用户」写清楚，
/// 而生成代码只会把 401 变成一句英文异常。
library;

import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:http/http.dart' as http;
import 'package:http_parser/http_parser.dart' show MediaType;

import 'config.dart';
import 'models.dart';

/// 服务端路径常量。改路径先改这里，再改服务端（契约测试会提醒）。
class Paths {
  static const health = '/health';
  static const chat = '/api/chat';
  static const chatStream = '/api/chat/stream';
  static const attachments = '/api/attachments';
  static const asr = '/api/asr';
  static const appLatest = '/api/app/latest';
  static const conversations = '/api/conversations';
  static const tasks = '/api/tasks';
  static const agents = '/api/agents';
  static const devices = '/api/devices';
  static const memories = '/api/memories';
  static const reminders = '/api/reminders';
  static const search = '/api/search';
  static const events = '/api/events';

  // 控制中心管理面（阶段 3/5/6/8 的服务端接口，App 只做展示与操作）
  static const overview = '/api/overview';
  static const sessions = '/api/sessions';
  static const automations = '/api/automations';
  static const automationRunsRecent = '/api/automations/runs/recent';
  static const tools = '/api/tools';
  static const toolInvoke = '/api/tools/invoke';
  static const toolLogs = '/api/tools/logs';
  static const maintenanceScan = '/api/maintenance/scan';
  static const maintenanceGates = '/api/maintenance/gates';
  static const maintenancePlans = '/api/maintenance/plans';

  static String conversationMessages(String id) =>
      '/api/conversations/$id/messages';
  static String task(String id) => '/api/tasks/$id';
  static String taskSubtasks(String id) => '/api/tasks/$id/subtasks';
  static String taskRuns(String id) => '/api/tasks/$id/runs';
  static String taskReport(String id) => '/api/tasks/$id/report';
  static String taskLogs(String id) => '/api/tasks/$id/logs';
  static String taskEvents(String id) => '/api/tasks/$id/events';
  static String taskCancel(String id) => '/api/tasks/$id/cancel';
  static String taskRetry(String id) => '/api/tasks/$id/retry';
  static String taskApprove(String id) => '/api/tasks/$id/approve';
  static String taskReject(String id) => '/api/tasks/$id/reject';
  static String subtaskApprove(String task, String subtask) =>
      '/api/tasks/$task/subtasks/$subtask/approve';
  static String agent(String id) => '/api/agents/$id';
  static String agentHealth(String id) => '/api/agents/$id/health';
  static String agentEnable(String id) => '/api/agents/$id/enable';
  static String agentDisable(String id) => '/api/agents/$id/disable';
  static String memory(String key) => '/api/memories/${Uri.encodeComponent(key)}';
  static String reminder(String id) => '/api/reminders/$id';

  static String deviceTasks(String id) => '/api/devices/$id/tasks';
  static String session(String id) => '/api/sessions/$id';
  static String sessionHistory(String id) => '/api/sessions/$id/history';
  static String sessionAction(String id, String action) =>
      '/api/sessions/$id/$action';
  static String automation(String id) => '/api/automations/$id';
  static String automationEnable(String id) => '/api/automations/$id/enable';
  static String automationDisable(String id) => '/api/automations/$id/disable';
  static String automationTrigger(String id) => '/api/automations/$id/trigger';
  static String maintenancePlan(String id) => '/api/maintenance/plans/$id';
  static String maintenanceApprove(String id) =>
      '/api/maintenance/plans/$id/approve';
  static String maintenanceReject(String id) =>
      '/api/maintenance/plans/$id/reject';
}

/// 接口错误：把服务端 `{"detail": "..."}` 抬成一句能直接显示的中文。
class ApiException implements Exception {
  ApiException(this.statusCode, this.detail);

  final int statusCode;
  final String detail;

  bool get unauthorized => statusCode == 401;

  @override
  String toString() => detail;
}

class Api {
  Api(this.settings);

  final AppSettings settings;
  final http.Client _client = http.Client();

  /// 普通请求超时：手机信号差时别让界面永远转圈。
  static const _timeout = Duration(seconds: 25);

  Uri _uri(String path, [Map<String, String>? query]) {
    final base = settings.baseUrl;
    if (base.isEmpty) {
      throw ApiException(0, '还没设置服务端地址：先在「更多 → 设置」里填上');
    }
    final uri = Uri.parse('$base$path');
    if (query == null || query.isEmpty) return uri;
    // 不覆盖服务端已有的查询串（现在没有，但别留坑）
    return uri.replace(queryParameters: {...uri.queryParameters, ...query});
  }

  Map<String, String> get _headers => {
        'Content-Type': 'application/json',
        if (settings.token.isNotEmpty) 'X-API-Token': settings.token,
      };

  Future<dynamic> get(String path, {Map<String, String>? query}) async {
    final response = await _client
        .get(_uri(path, query), headers: _headers)
        .timeout(_timeout);
    return _decode(response);
  }

  Future<dynamic> post(String path, {Object? body}) async {
    final response = await _client
        .post(
          _uri(path),
          headers: _headers,
          body: body == null ? '{}' : jsonEncode(body),
        )
        .timeout(_timeout);
    return _decode(response);
  }

  Future<dynamic> delete(String path) async {
    final response =
        await _client.delete(_uri(path), headers: _headers).timeout(_timeout);
    return _decode(response);
  }

  dynamic _decode(http.Response response) {
    final body = response.body;
    final dynamic parsed = body.isEmpty ? null : _tryJson(body);
    if (response.statusCode >= 400) {
      final detail = parsed is Map && parsed['detail'] != null
          ? '${parsed['detail']}'
          : 'HTTP ${response.statusCode}';
      throw ApiException(response.statusCode, _humanize(response.statusCode, detail));
    }
    return parsed;
  }

  static dynamic _tryJson(String body) {
    try {
      return jsonDecode(body);
    } on FormatException {
      return null;
    }
  }

  /// 把服务端的英文状态码翻成人话（能带 detail 就带上）。
  static String _humanize(int status, String detail) {
    switch (status) {
      case 401:
        return '令牌不对：检查「更多 → 设置」里的 X-API-Token';
      case 404:
        return detail;
      case 409:
        return detail;
      case 422:
        return '请求参数不对：$detail';
      default:
        return detail;
    }
  }

  // ---------------------------------------------------------------- 业务封装
  Future<HealthInfo> health() async =>
      HealthInfo.fromJson(await get(Paths.health) as Map<String, dynamic>);

  /// 流式对话：服务端边生成边推，客户端边收边渲染。
  ///
  /// 事件：`open` → `meta{conversation_id}` → 若干 `delta{text}`
  /// → 可选 `task{...}` → `done`；出错是 `error{message}`。
  Stream<ChatStreamEvent> chatStream(
    String message, {
    String? conversationId,
    List<String> attachments = const [],
  }) async* {
    final request = http.Request('POST', _uri(Paths.chatStream))
      ..headers.addAll({
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        if (settings.token.isNotEmpty) 'X-API-Token': settings.token,
      })
      ..body = jsonEncode({
        'message': message,
        if (conversationId != null) 'conversation_id': conversationId,
        if (attachments.isNotEmpty) 'attachments': attachments,
      });

    // 建连要超时：其它请求都有 25 秒上限，唯独流式这条以前没有 ——
    // 服务端不响应时「发送」按钮会永远转圈，用户只能杀进程。
    final streamed = await _client.send(request).timeout(
      const Duration(seconds: 30),
      onTimeout: () => throw ApiException(0, '连不上服务端：检查地址与 Wi-Fi'),
    );
    if (streamed.statusCode >= 400) {
      final body = await streamed.stream.bytesToString();
      throw ApiException(
        streamed.statusCode,
        _humanize(streamed.statusCode, body.isEmpty ? 'HTTP ${streamed.statusCode}' : body),
      );
    }

    var event = 'message';
    final buffer = StringBuffer();
    // 空闲看门狗：服务端每 15 秒发一次心跳，45 秒收不到任何字节说明连接已死。
    // 只给「建连」设超时不够 —— SSE 是长连接，卡住的是两次事件之间的空档。
    final lines = streamed.stream
        .transform(utf8.decoder)
        .transform(const LineSplitter())
        .timeout(const Duration(seconds: 45), onTimeout: (sink) {
      sink.addError(ApiException(0, '服务端 45 秒没有动静，连接已断开'));
      sink.close();
    });
    await for (final line in lines) {
      if (line.startsWith('event:')) {
        event = line.substring(6).trim();
      } else if (line.startsWith('data:')) {
        buffer.write(line.substring(5).trim());
      } else if (line.isEmpty) {
        if (buffer.isNotEmpty) {
          final data = _tryJson(buffer.toString());
          yield ChatStreamEvent(
              event, data is Map<String, dynamic> ? data : <String, dynamic>{});
          buffer.clear();
        }
        event = 'message';
      }
    }
    if (buffer.isNotEmpty) {
      final data = _tryJson(buffer.toString());
      yield ChatStreamEvent(
          event, data is Map<String, dynamic> ? data : <String, dynamic>{});
    }
  }

  /// 上传附件（图片/文件），拿回 id。`path` 是服务端落盘路径，agent 直接读。
  Future<UploadedAttachment> uploadAttachment(
    Uint8List bytes,
    String filename, {
    String? contentType,
  }) async {
    final request = http.MultipartRequest('POST', _uri(Paths.attachments))
      ..headers.addAll({
        if (settings.token.isNotEmpty) 'X-API-Token': settings.token,
      })
      ..files.add(http.MultipartFile.fromBytes(
        'file',
        bytes,
        filename: filename,
        contentType: contentType == null ? null : MediaType.parse(contentType),
      ));
    final streamed = await request.send().timeout(const Duration(seconds: 90));
    final body = await streamed.stream.bytesToString();
    if (streamed.statusCode >= 400) {
      final parsed = _tryJson(body);
      final detail = parsed is Map && parsed['detail'] != null
          ? '${parsed['detail']}'
          : 'HTTP ${streamed.statusCode}';
      throw ApiException(streamed.statusCode, _humanize(streamed.statusCode, detail));
    }
    return UploadedAttachment.fromJson(jsonDecode(body) as Map<String, dynamic>);
  }

  /// 一段音频 → 文字（服务端转 DashScope，key 不打进 APK）。
  Future<String> transcribe(Uint8List bytes, String filename) async {
    final request = http.MultipartRequest('POST', _uri(Paths.asr))
      ..headers.addAll({
        if (settings.token.isNotEmpty) 'X-API-Token': settings.token,
      })
      ..files.add(
          http.MultipartFile.fromBytes('file', bytes, filename: filename));
    final streamed = await request.send().timeout(const Duration(seconds: 90));
    final body = await streamed.stream.bytesToString();
    if (streamed.statusCode >= 400) {
      final parsed = _tryJson(body);
      final detail = parsed is Map && parsed['detail'] != null
          ? '${parsed['detail']}'
          : 'HTTP ${streamed.statusCode}';
      throw ApiException(streamed.statusCode, _humanize(streamed.statusCode, detail));
    }
    final parsed = jsonDecode(body) as Map<String, dynamic>;
    return '${parsed['text'] ?? ''}';
  }

  /// 服务端有没有新版本；一个都没发布时返回 null（404 不当错误）。
  Future<AppReleaseInfo?> appLatest() async {
    try {
      final json = await get(Paths.appLatest) as Map<String, dynamic>;
      return AppReleaseInfo.fromJson(json);
    } on ApiException catch (exc) {
      if (exc.statusCode == 404) return null;
      rethrow;
    }
  }

  /// 附件直链（给 Image.network 用，需要带令牌头）。
  String attachmentUrl(String id) => '${settings.baseUrl}/api/attachments/$id';

  Future<ChatResult> sendMessage(String message, {String? conversationId}) async {
    final json = await post(Paths.chat, body: {
      'message': message,
      if (conversationId != null) 'conversation_id': conversationId,
    }) as Map<String, dynamic>;
    final result = ChatResult.fromJson(json);
    return ChatResult(
      intent: result.intent,
      reply: result.reply,
      taskId: result.taskId,
      status: result.status,
      subtasks: result.subtasks,
      planTitle: result.planTitle,
      planSteps: result.planSteps,
      workingDirectory: result.workingDirectory,
      conversationId: conversationId,
    );
  }

  /// 先建会话再发消息。
  ///
  /// 为什么客户端要主动建：`/api/chat` 的响应里不带 conversation_id，
  /// 不先建的话每条消息都会在服务端新开一个会话 —— 上下文接不上，
  /// 记忆注入/检索也会散成一堆单句会话。
  Future<String> createConversation(String title) async {
    final json = await post(Paths.conversations, body: {'title': title})
        as Map<String, dynamic>;
    return '${json['id']}';
  }

  Future<List<ConversationSummary>> conversations({int limit = 30}) async {
    final rows = await get(Paths.conversations, query: {'limit': '$limit'})
        as List<dynamic>;
    return rows
        .map((e) => ConversationSummary.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<List<ChatMessage>> messages(String conversationId,
      {int limit = 50}) async {
    final rows = await get(Paths.conversationMessages(conversationId),
        query: {'limit': '$limit'}) as List<dynamic>;
    return rows
        .map((e) => ChatMessage.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<List<TaskSummary>> tasks({int limit = 30, String? status}) async {
    final rows = await get(Paths.tasks, query: {
      'limit': '$limit',
      if (status != null) 'status': status,
    }) as List<dynamic>;
    return rows
        .map((e) => TaskSummary.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<List<Subtask>> subtasks(String taskId) async {
    final rows = await get(Paths.taskSubtasks(taskId)) as List<dynamic>;
    return rows
        .map((e) => Subtask.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<List<AgentRun>> runs(String taskId) async {
    final rows = await get(Paths.taskRuns(taskId)) as List<dynamic>;
    return rows
        .map((e) => AgentRun.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  /// 汇总报告：还没汇总时服务端返回 404，这里翻译成「还没生成」。
  Future<String?> report(String taskId) async {
    try {
      final json = await get(Paths.taskReport(taskId)) as Map<String, dynamic>;
      return '${json['markdown'] ?? ''}';
    } on ApiException catch (exc) {
      if (exc.statusCode == 404) return null;
      rethrow;
    }
  }

  Future<List<Map<String, dynamic>>> logs(
    String taskId, {
    int limit = 200,
    int afterId = 0,
  }) async {
    final rows = await get(
      Paths.taskLogs(taskId),
      query: {
        'limit': '$limit',
        'after_id': '$afterId',
      },
    ) as List<dynamic>;
    return rows.cast<Map<String, dynamic>>();
  }

  Future<void> approveTask(String taskId, {String? planHash}) =>
      post(Paths.taskApprove(taskId), body: {
        'comment': '手机端批准',
        if (planHash != null) 'plan_hash': planHash,
      });

  Future<void> rejectTask(String taskId, {String comment = ''}) =>
      post(Paths.taskReject(taskId), body: {'comment': comment});

  Future<String> approveSubtask(String taskId, String subtaskId) async {
    final res = await post(Paths.subtaskApprove(taskId, subtaskId))
        as Map<String, dynamic>;
    return '${res['message'] ?? '子任务已批准'}';
  }

  Future<void> cancelTask(String taskId) => post(Paths.taskCancel(taskId));

  /// 手动重新运行失败/部分完成的任务（未完成的子任务重跑，已完成的保留）。
  Future<String> retryTask(String taskId) async {
    final res = await post(Paths.taskRetry(taskId)) as Map<String, dynamic>;
    return '${res['message'] ?? '已重新入队'}';
  }

  Future<List<AgentInfo>> agents() async {
    final rows = await get(Paths.agents) as List<dynamic>;
    return rows
        .map((e) => AgentInfo.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<void> setAgentEnabled(String id, bool enabled) =>
      post(enabled ? Paths.agentEnable(id) : Paths.agentDisable(id));

  Future<Map<String, dynamic>> checkAgentHealth(String id) async =>
      await get(Paths.agentHealth(id)) as Map<String, dynamic>;

  Future<List<MemoryItem>> memories() async {
    final rows = await get(Paths.memories) as List<dynamic>;
    return rows
        .map((e) => MemoryItem.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<void> setMemory(String key, String value) => post(Paths.memories,
      body: {'key': key, 'value': value, 'scope': 'global'});

  Future<void> deleteMemory(String key) => delete(Paths.memory(key));

  Future<List<ReminderItem>> reminders({bool includeDone = false}) async {
    final rows = await get(Paths.reminders,
        query: {'include_done': '$includeDone'}) as List<dynamic>;
    return rows
        .map((e) => ReminderItem.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  Future<void> addReminder(String text, int minutes) => post(Paths.reminders,
      body: {'text': text, 'due_in_minutes': minutes});

  Future<void> cancelReminder(String id) => delete(Paths.reminder(id));

  Future<List<SearchHit>> search(String q) async {
    final rows = await get(Paths.search, query: {'q': q}) as List<dynamic>;
    return rows.map((e) => SearchHit.fromJson(e as Map<String, dynamic>)).toList();
  }

  /// SSE：带令牌读长连接。
  ///
  /// 为什么不用 WebSocket / EventSource：令牌必须放请求头（URL 里放令牌会被
  /// 代理日志、截图、分享链接泄漏），而浏览器的 EventSource 不支持自定义头；
  /// `http` 包的流式响应配合 `LineSplitter` 就足够，也能随时 cancel。
  Stream<BusEvent> eventStream(String path) async* {
    final request = http.Request('GET', _uri(path));
    request.headers.addAll({..._headers, 'Accept': 'text/event-stream'});
    final response = await _client.send(request);
    if (response.statusCode >= 400) {
      throw ApiException(response.statusCode,
          _humanize(response.statusCode, '事件流连不上（HTTP ${response.statusCode}）'));
    }
    final lines = response.stream
        .transform(utf8.decoder)
        .transform(const LineSplitter());
    await for (final line in lines) {
      if (!line.startsWith('data:')) continue; // 注释/心跳行（": keep-alive"）
      final payload = line.substring(5).trim();
      if (payload.isEmpty) continue;
      final decoded = _tryJson(payload);
      if (decoded is Map<String, dynamic>) {
        yield BusEvent.fromJson(decoded);
      }
    }
  }

  // ------------------------------------------------------- 控制中心管理面
  //
  // 这些接口服务端都返回 `list[dict]` 或 `dict`，字段由
  // `tests/integration_tests/test_mobile_api_contract.py` 锁住。这里不发明
  // 强类型模型：管理面字段还在演进，多加一层映射只会让「服务端加了字段、
  // App 看不到」变成常态。

  /// 列表响应统一收敛（直接 list，或 `{items: [...]}` 两种都吃）。
  static List<Map<String, dynamic>> _maps(Object? raw) {
    if (raw is List) return raw.whereType<Map<String, dynamic>>().toList();
    if (raw is Map && raw['items'] is List) {
      return (raw['items'] as List).whereType<Map<String, dynamic>>().toList();
    }
    return const <Map<String, dynamic>>[];
  }

  /// 控制中心一次快照：任务/审批/Agent/设备/自动化/记忆/工具/事件。
  Future<Map<String, dynamic>> overview() async =>
      await get(Paths.overview) as Map<String, dynamic>;

  Future<List<Map<String, dynamic>>> devices() async =>
      _maps(await get(Paths.devices));

  Future<List<Map<String, dynamic>>> deviceTasks(String id) async =>
      _maps(await get(Paths.deviceTasks(id)));

  Future<List<Map<String, dynamic>>> sessions({String? state}) async =>
      _maps(await get(Paths.sessions,
          query: state == null ? null : {'state': state}));

  Future<List<Map<String, dynamic>>> sessionHistory(String id) async =>
      _maps(await get(Paths.sessionHistory(id)));

  /// 会话动作：pause / resume / interrupt / end / handoff / takeback。
  Future<Map<String, dynamic>> sessionAction(String id, String action) async =>
      await post(Paths.sessionAction(id, action)) as Map<String, dynamic>;

  Future<List<Map<String, dynamic>>> automations() async =>
      _maps(await get(Paths.automations));

  Future<List<Map<String, dynamic>>> automationRuns() async =>
      _maps(await get(Paths.automationRunsRecent));

  Future<void> setAutomationEnabled(String id, {required bool enabled}) =>
      post(enabled ? Paths.automationEnable(id) : Paths.automationDisable(id));

  Future<Map<String, dynamic>> triggerAutomation(String id) async =>
      await post(Paths.automationTrigger(id)) as Map<String, dynamic>;

  Future<List<Map<String, dynamic>>> tools() async =>
      _maps(await get(Paths.tools));

  Future<List<Map<String, dynamic>>> toolLogs({int limit = 50}) async =>
      _maps(await get(Paths.toolLogs, query: {'limit': '$limit'}));

  Future<Map<String, dynamic>> maintenanceScan() async =>
      await get(Paths.maintenanceScan) as Map<String, dynamic>;

  Future<Map<String, dynamic>> maintenanceGates() async =>
      await get(Paths.maintenanceGates) as Map<String, dynamic>;

  Future<List<Map<String, dynamic>>> maintenancePlans({int limit = 20}) async =>
      _maps(await get(Paths.maintenancePlans, query: {'limit': '$limit'}));

  /// 生成提案。`run_quality_gates` 会真跑 ruff/mypy/pytest，慢但更可信。
  Future<Map<String, dynamic>> proposeMaintenancePlan(
          {bool runQualityGates = false}) async =>
      await post(Paths.maintenancePlans,
              body: {'run_quality_gates': runQualityGates})
          as Map<String, dynamic>;

  Future<Map<String, dynamic>> approveMaintenancePlan(String id) async =>
      await post(Paths.maintenanceApprove(id)) as Map<String, dynamic>;

  Future<Map<String, dynamic>> rejectMaintenancePlan(String id) async =>
      await post(Paths.maintenanceReject(id)) as Map<String, dynamic>;
}
