/// HTTP 客户端：所有请求走这里，令牌只在这一处拼。
///
/// 为什么手写而不用生成的 SDK：接口就十来个、字段由服务端的
/// `test_mobile_api_contract.py` 锁住，手写能把「错误怎么显示给用户」写清楚，
/// 而生成代码只会把 401 变成一句英文异常。
library;

import 'dart:async';
import 'dart:convert';

import 'package:http/http.dart' as http;

import 'config.dart';
import 'models.dart';

/// 服务端路径常量。改路径先改这里，再改服务端（契约测试会提醒）。
class Paths {
  static const health = '/health';
  static const chat = '/api/chat';
  static const conversations = '/api/conversations';
  static const tasks = '/api/tasks';
  static const agents = '/api/agents';
  static const devices = '/api/devices';
  static const memories = '/api/memories';
  static const reminders = '/api/reminders';
  static const search = '/api/search';
  static const events = '/api/events';

  static String conversationMessages(String id) =>
      '/api/conversations/$id/messages';
  static String task(String id) => '/api/tasks/$id';
  static String taskSubtasks(String id) => '/api/tasks/$id/subtasks';
  static String taskRuns(String id) => '/api/tasks/$id/runs';
  static String taskReport(String id) => '/api/tasks/$id/report';
  static String taskLogs(String id) => '/api/tasks/$id/logs';
  static String taskEvents(String id) => '/api/tasks/$id/events';
  static String taskCancel(String id) => '/api/tasks/$id/cancel';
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

  Future<List<Map<String, dynamic>>> logs(String taskId) async {
    final rows = await get(Paths.taskLogs(taskId)) as List<dynamic>;
    return rows.cast<Map<String, dynamic>>();
  }

  Future<void> approveTask(String taskId, {String? planHash}) =>
      post(Paths.taskApprove(taskId), body: {
        'comment': '手机端批准',
        if (planHash != null) 'plan_hash': planHash,
      });

  Future<void> rejectTask(String taskId, {String comment = ''}) =>
      post(Paths.taskReject(taskId), body: {'comment': comment});

  Future<void> approveSubtask(String taskId, String subtaskId) =>
      post(Paths.subtaskApprove(taskId, subtaskId));

  Future<void> cancelTask(String taskId) => post(Paths.taskCancel(taskId));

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
}
