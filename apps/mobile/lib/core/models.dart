/// 服务端数据结构（与 `tests/integration_tests/test_mobile_api_contract.py` 锁定的字段一致）。
///
/// 取舍：不用 json_serializable / freezed。
/// 字段就这些、变化由服务端契约测试守住，手写 fromJson 比加一层 codegen 更省心，
/// 也不会出现「改了模型忘了跑 build_runner」这种事。
library;

/// 子任务摘要（聊天响应里的计划）。
class SubtaskBrief {
  SubtaskBrief({
    required this.id,
    required this.title,
    required this.capability,
    required this.dependsOn,
    this.requiresApproval = false,
  });

  final String id;
  final String title;
  final String capability;
  final List<String> dependsOn;
  final bool requiresApproval;

  factory SubtaskBrief.fromJson(Map<String, dynamic> json) => SubtaskBrief(
        id: '${json['id']}',
        title: '${json['title'] ?? ''}',
        capability: '${json['capability'] ?? ''}',
        dependsOn: ((json['depends_on'] as List?) ?? const [])
            .map((e) => '$e')
            .toList(),
        requiresApproval: json['requires_approval'] == true,
      );
}

/// 一次 chat 的返回：闲聊只有 reply，执行任务带 taskId + 子任务/方案。
class ChatResult {
  ChatResult({
    required this.intent,
    required this.reply,
    this.taskId,
    this.status,
    this.subtasks = const [],
    this.planTitle,
    this.planSteps = const [],
    this.workingDirectory,
    this.conversationId,
  });

  final String intent;
  final String reply;
  final String? taskId;
  final String? status;
  final List<SubtaskBrief> subtasks;

  /// local 模式（单 Agent 逐步执行）才有方案；agents 模式是子任务 DAG。
  final String? planTitle;
  final List<String> planSteps;
  final String? workingDirectory;
  final String? conversationId;

  bool get hasTask => taskId != null && taskId!.isNotEmpty;
  bool get awaitingApproval => status == 'awaiting_approval';

  factory ChatResult.fromJson(Map<String, dynamic> json) {
    final plan = json['plan'] as Map<String, dynamic>?;
    final steps = ((plan?['steps'] as List?) ?? const [])
        .map((e) => '${(e as Map)['title'] ?? ''}')
        .where((e) => e.isNotEmpty)
        .toList();
    return ChatResult(
      intent: '${json['intent'] ?? ''}',
      reply: '${json['reply'] ?? ''}',
      taskId: json['task_id'] as String?,
      status: json['status'] as String?,
      subtasks: ((json['subtasks'] as List?) ?? const [])
          .map((e) => SubtaskBrief.fromJson(e as Map<String, dynamic>))
          .toList(),
      planTitle: plan?['title'] as String?,
      planSteps: steps,
      workingDirectory: json['working_directory'] as String?,
    );
  }
}

/// 任务列表里的一行。
class TaskSummary {
  TaskSummary({
    required this.id,
    required this.title,
    required this.status,
    required this.risk,
    this.createdAt,
  });

  final String id;
  final String title;
  final String status;
  final String risk;
  final DateTime? createdAt;

  factory TaskSummary.fromJson(Map<String, dynamic> json) => TaskSummary(
        id: '${json['id']}',
        title: '${json['title'] ?? ''}',
        status: '${json['status'] ?? ''}',
        risk: '${json['risk_level'] ?? 'low'}',
        createdAt: parseTime(json['created_at']),
      );
}

/// 子任务（详情页读的那一份，字段比摘要多）。
class Subtask {
  Subtask({
    required this.id,
    required this.seq,
    required this.title,
    required this.description,
    required this.capability,
    required this.status,
    this.agentId,
    this.dependencies = const [],
    this.requiresApproval = false,
    this.approvedAt,
    this.duration = '',
    this.resultSummary = '',
    this.error,
  });

  final String id;
  final int seq;
  final String title;
  final String description;
  final String capability;
  final String status;
  final String? agentId;
  final List<String> dependencies;
  final bool requiresApproval;
  final String? approvedAt;
  final String duration;
  final String resultSummary;
  final String? error;

  bool get pendingApproval =>
      requiresApproval &&
      approvedAt == null &&
      (status == 'pending' || status == 'ready');

  factory Subtask.fromJson(Map<String, dynamic> json) => Subtask(
        id: '${json['id']}',
        seq: (json['seq'] as num?)?.toInt() ?? 0,
        title: '${json['title'] ?? ''}',
        description: '${json['description'] ?? ''}',
        capability: '${json['capability'] ?? ''}',
        status: '${json['status'] ?? ''}',
        agentId: json['agent_id'] as String?,
        dependencies: ((json['dependencies'] as List?) ?? const [])
            .map((e) => '$e')
            .toList(),
        requiresApproval: json['requires_approval'] == true,
        approvedAt: json['approved_at'] as String?,
        duration: '${json['duration'] ?? ''}',
        resultSummary: '${json['result_summary'] ?? ''}',
        error: json['error'] as String?,
      );
}

/// 一次 Agent 运行记录。
class AgentRun {
  AgentRun({
    required this.id,
    required this.subtaskTitle,
    required this.agentId,
    required this.attempt,
    required this.status,
    this.exitCode,
    this.duration = '',
    this.outputTail = '',
    this.error,
  });

  final String id;
  final String subtaskTitle;
  final String agentId;
  final int attempt;
  final String status;
  final int? exitCode;
  final String duration;
  final String outputTail;
  final String? error;

  factory AgentRun.fromJson(Map<String, dynamic> json) => AgentRun(
        id: '${json['id']}',
        subtaskTitle: '${json['subtask_title'] ?? '（未知子任务）'}',
        agentId: '${json['agent_id'] ?? ''}',
        attempt: (json['attempt'] as num?)?.toInt() ?? 1,
        status: '${json['status'] ?? ''}',
        exitCode: (json['exit_code'] as num?)?.toInt(),
        duration: '${json['duration'] ?? ''}',
        outputTail: '${json['output_tail'] ?? ''}',
        error: json['error'] as String?,
      );
}

/// 注册表里的一个 Agent。
class AgentInfo {
  AgentInfo({
    required this.id,
    required this.name,
    required this.adapterType,
    required this.capabilities,
    required this.capabilityDescriptions,
    required this.enabled,
    required this.status,
    required this.maxConcurrency,
    required this.running,
    this.lastHealthAt,
    this.lastError,
  });

  final String id;
  final String name;
  final String adapterType;
  final List<String> capabilities;
  final Map<String, String> capabilityDescriptions;
  final bool enabled;
  final String status;
  final int maxConcurrency;
  final int running;
  final String? lastHealthAt;
  final String? lastError;

  factory AgentInfo.fromJson(Map<String, dynamic> json) {
    final load = (json['load'] as Map?) ?? const {};
    return AgentInfo(
      id: '${json['id']}',
      name: '${json['name'] ?? json['id']}',
      adapterType: '${json['adapter_type'] ?? ''}',
      capabilities: ((json['capabilities'] as List?) ?? const [])
          .map((e) => '$e')
          .toList(),
      capabilityDescriptions:
          ((json['capability_descriptions'] as Map?) ?? const {})
              .map((k, v) => MapEntry('$k', '$v')),
      enabled: json['enabled'] == true,
      status: '${json['status'] ?? ''}',
      maxConcurrency: (json['max_concurrency'] as num?)?.toInt() ?? 1,
      running: (load['running'] as num?)?.toInt() ?? 0,
      lastHealthAt: json['last_health_at'] as String?,
      lastError: json['last_error'] as String?,
    );
  }
}

/// 长期记忆的一条 key-value。
class MemoryItem {
  MemoryItem({required this.key, required this.value, required this.scope});

  final String key;
  final String value;
  final String scope;

  factory MemoryItem.fromJson(Map<String, dynamic> json) => MemoryItem(
        key: '${json['key']}',
        value: '${json['value'] ?? ''}',
        scope: '${json['scope'] ?? 'global'}',
      );
}

/// 提醒。
class ReminderItem {
  ReminderItem({
    required this.id,
    required this.text,
    required this.dueAt,
    required this.status,
  });

  final String id;
  final String text;
  final DateTime? dueAt;
  final String status;

  factory ReminderItem.fromJson(Map<String, dynamic> json) => ReminderItem(
        id: '${json['id']}',
        text: '${json['text'] ?? ''}',
        dueAt: parseTime(json['due_at']),
        status: '${json['status'] ?? ''}',
      );
}

/// 跨会话检索命中的一段。
class SearchHit {
  SearchHit({
    required this.conversationId,
    required this.title,
    required this.role,
    required this.snippet,
    required this.createdAt,
  });

  final String conversationId;
  final String title;
  final String role;
  final String snippet;
  final String createdAt;

  factory SearchHit.fromJson(Map<String, dynamic> json) => SearchHit(
        conversationId: '${json['conversation_id']}',
        title: '${json['conversation_title'] ?? ''}',
        role: '${json['role'] ?? ''}',
        snippet: '${json['snippet'] ?? ''}',
        createdAt: '${json['created_at'] ?? ''}',
      );
}

/// 一条历史消息。
class ChatMessage {
  ChatMessage({
    required this.role,
    required this.content,
    this.taskId,
    this.at,
  });

  final String role; // user / assistant
  final String content;
  final String? taskId;
  final DateTime? at;

  factory ChatMessage.fromJson(Map<String, dynamic> json) {
    final meta = (json['meta'] as Map?) ?? const {};
    return ChatMessage(
      role: '${json['role'] ?? ''}',
      content: '${json['content'] ?? ''}',
      taskId: meta['task_id'] as String?,
      at: parseTime(json['created_at']),
    );
  }
}

/// 服务端发布的最新一版安装包。
class AppReleaseInfo {
  AppReleaseInfo({
    required this.versionCode,
    required this.versionName,
    this.size = 0,
    this.sha256 = '',
    this.notes = '',
    this.url = '',
  });

  final int versionCode;
  final String versionName;
  final int size;
  final String sha256;
  final String notes;
  final String url;

  factory AppReleaseInfo.fromJson(Map<String, dynamic> json) => AppReleaseInfo(
        versionCode: (json['version_code'] as num?)?.toInt() ?? 0,
        versionName: '${json['version_name'] ?? ''}',
        size: (json['size'] as num?)?.toInt() ?? 0,
        sha256: '${json['sha256'] ?? ''}',
        notes: '${json['notes'] ?? ''}',
        url: '${json['url'] ?? ''}',
      );
}

/// 流式对话的一条事件（`event:` 名 + `data:` 内容）。
class ChatStreamEvent {
  ChatStreamEvent(this.event, this.data);

  final String event; // meta / delta / task / error / done
  final Map<String, dynamic> data;

  String get text => '${data['text'] ?? ''}';
}

/// 已上传的附件（服务端落盘后返回）。
class UploadedAttachment {
  UploadedAttachment({
    required this.id,
    required this.name,
    this.size = 0,
    this.contentType = '',
    this.path = '',
    this.url = '',
  });

  final String id;
  final String name;
  final int size;
  final String contentType;
  final String path;
  final String url;

  bool get isImage =>
      contentType.startsWith('image/') ||
      RegExp(r'\.(png|jpe?g|gif|webp|heic)$', caseSensitive: false).hasMatch(name);

  factory UploadedAttachment.fromJson(Map<String, dynamic> json) =>
      UploadedAttachment(
        id: '${json['id']}',
        name: '${json['name'] ?? ''}',
        size: (json['size'] as num?)?.toInt() ?? 0,
        contentType: '${json['content_type'] ?? ''}',
        path: '${json['path'] ?? ''}',
        url: '${json['url'] ?? ''}',
      );
}

/// 会话列表的一行（侧边栏用）。
class ConversationSummary {
  ConversationSummary({
    required this.id,
    required this.title,
    this.messageCount = 0,
    this.createdAt,
  });

  final String id;
  final String title;
  final int messageCount;
  final DateTime? createdAt;

  factory ConversationSummary.fromJson(Map<String, dynamic> json) =>
      ConversationSummary(
        id: '${json['id']}',
        title: '${json['title'] ?? ''}',
        messageCount: (json['message_count'] as num?)?.toInt() ?? 0,
        createdAt: parseTime(json['created_at']),
      );
}

/// 全局事件流里的一条事件（推送与进度共用同一个结构）。
class BusEvent {
  BusEvent({
    required this.kind,
    required this.message,
    this.taskId,
    this.subtaskId,
    this.agentId,
    this.at,
  });

  final String kind;
  final String message;
  final String? taskId;
  final String? subtaskId;
  final String? agentId;
  final DateTime? at;

  factory BusEvent.fromJson(Map<String, dynamic> json) => BusEvent(
        kind: '${json['kind'] ?? ''}',
        message: '${json['message'] ?? ''}',
        taskId: json['task_id'] as String?,
        subtaskId: json['subtask_id'] as String?,
        agentId: json['agent_id'] as String?,
        at: parseTime(json['at']),
      );
}

/// 健康检查结果。
class HealthInfo {
  HealthInfo({
    required this.ok,
    required this.devicesOnline,
    required this.model,
    required this.checkpointer,
  });

  final bool ok;
  final int devicesOnline;
  final String model;
  final String checkpointer;

  factory HealthInfo.fromJson(Map<String, dynamic> json) => HealthInfo(
        ok: json['ok'] == true,
        devicesOnline: (json['devices_online'] as num?)?.toInt() ?? 0,
        model: '${json['model'] ?? ''}',
        checkpointer: '${json['checkpointer'] ?? ''}',
      );
}

/// ISO8601 → DateTime（服务端有时带时区有时不带，解析失败就返回 null）。
DateTime? parseTime(Object? raw) {
  if (raw is! String || raw.isEmpty) return null;
  return DateTime.tryParse(raw)?.toLocal();
}

/// 状态的中文标签：界面上一律说人话，不把 `awaiting_approval` 抛给用户。
String statusLabel(String status) {
  switch (status) {
    case 'pending':
      return '待规划';
    case 'planning':
      return '规划中';
    case 'awaiting_approval':
      return '等审批';
    case 'approved':
      return '已批准';
    case 'running':
      return '执行中';
    case 'succeeded':
      return '完成';
    case 'partial':
      return '部分完成';
    case 'failed':
      return '失败';
    case 'rejected':
      return '已拒绝';
    case 'cancelled':
      return '已取消';
    case 'blocked':
      return '待审批';
    case 'timeout':
      return '超时';
    case 'skipped':
      return '跳过';
    default:
      return status.isEmpty ? '未知' : status;
  }
}
