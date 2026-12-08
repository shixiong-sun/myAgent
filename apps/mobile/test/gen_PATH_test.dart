/// 自动生成：API路径契约 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/api.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('API路径契约（50 用例）', () {
    test('PATH-01 health', () async {
      expect(Paths.health, '/health');
    });

    test('PATH-02 chat', () async {
      expect(Paths.chat, '/api/chat');
    });

    test('PATH-03 chatStream', () async {
      expect(Paths.chatStream, '/api/chat/stream');
    });

    test('PATH-04 attachments', () async {
      expect(Paths.attachments, '/api/attachments');
    });

    test('PATH-05 asr', () async {
      expect(Paths.asr, '/api/asr');
    });

    test('PATH-06 appLatest', () async {
      expect(Paths.appLatest, '/api/app/latest');
    });

    test('PATH-07 conversations', () async {
      expect(Paths.conversations, '/api/conversations');
    });

    test('PATH-08 tasks', () async {
      expect(Paths.tasks, '/api/tasks');
    });

    test('PATH-09 agents', () async {
      expect(Paths.agents, '/api/agents');
    });

    test('PATH-10 devices', () async {
      expect(Paths.devices, '/api/devices');
    });

    test('PATH-11 memories', () async {
      expect(Paths.memories, '/api/memories');
    });

    test('PATH-12 reminders', () async {
      expect(Paths.reminders, '/api/reminders');
    });

    test('PATH-13 search', () async {
      expect(Paths.search, '/api/search');
    });

    test('PATH-14 events', () async {
      expect(Paths.events, '/api/events');
    });

    test('PATH-15 会话消息', () async {
      expect(Paths.conversationMessages('c1'), '/api/conversations/c1/messages');
    });

    test('PATH-16 任务详情', () async {
      expect(Paths.task('t1'), '/api/tasks/t1');
    });

    test('PATH-17 子任务', () async {
      expect(Paths.taskSubtasks('t1'), '/api/tasks/t1/subtasks');
    });

    test('PATH-18 运行记录', () async {
      expect(Paths.taskRuns('t1'), '/api/tasks/t1/runs');
    });

    test('PATH-19 报告', () async {
      expect(Paths.taskReport('t1'), '/api/tasks/t1/report');
    });

    test('PATH-20 日志', () async {
      expect(Paths.taskLogs('t1'), '/api/tasks/t1/logs');
    });

    test('PATH-21 任务事件', () async {
      expect(Paths.taskEvents('t1'), '/api/tasks/t1/events');
    });

    test('PATH-22 取消任务', () async {
      expect(Paths.taskCancel('t1'), '/api/tasks/t1/cancel');
    });

    test('PATH-23 批准任务', () async {
      expect(Paths.taskApprove('t1'), '/api/tasks/t1/approve');
    });

    test('PATH-24 拒绝任务', () async {
      expect(Paths.taskReject('t1'), '/api/tasks/t1/reject');
    });

    test('PATH-25 批准子任务', () async {
      expect(Paths.subtaskApprove('t1','s1'), '/api/tasks/t1/subtasks/s1/approve');
    });

    test('PATH-26 Agent详情', () async {
      expect(Paths.agent('a1'), '/api/agents/a1');
    });

    test('PATH-27 Agent健康', () async {
      expect(Paths.agentHealth('a1'), '/api/agents/a1/health');
    });

    test('PATH-28 启用Agent', () async {
      expect(Paths.agentEnable('a1'), '/api/agents/a1/enable');
    });

    test('PATH-29 禁用Agent', () async {
      expect(Paths.agentDisable('a1'), '/api/agents/a1/disable');
    });

    test('PATH-30 记忆键编码', () async {
      expect(Paths.memory('k1'), '/api/memories/k1');
    });

    test('PATH-31 记忆键空格', () async {
      expect(Paths.memory('a b'), '/api/memories/a%20b');
    });

    test('PATH-32 记忆键中文', () async {
      expect(Paths.memory('中文'), '/api/memories/%E4%B8%AD%E6%96%87');
    });

    test('PATH-33 记忆键斜杠', () async {
      expect(Paths.memory('a/b'), '/api/memories/a%2Fb');
    });

    test('PATH-34 记忆键问号', () async {
      expect(Paths.memory('a?b'), '/api/memories/a%3Fb');
    });

    test('PATH-35 记忆键井号', () async {
      expect(Paths.memory('a#b'), '/api/memories/a%23b');
    });

    test('PATH-36 记忆键等号', () async {
      expect(Paths.memory('a=b'), '/api/memories/a%3Db');
    });

    test('PATH-37 记忆键百分号', () async {
      expect(Paths.memory('a%b'), '/api/memories/a%25b');
    });

    test('PATH-38 记忆键加号', () async {
      expect(Paths.memory('a+b'), '/api/memories/a%2Bb');
    });

    test('PATH-39 记忆键&', () async {
      expect(Paths.memory('a&b'), '/api/memories/a%26b');
    });

    test('PATH-40 提醒详情', () async {
      expect(Paths.reminder('r1'), '/api/reminders/r1');
    });

    test('PATH-41 任务ID中文', () async {
      expect(Paths.task('中文'), '/api/tasks/中文');
    });

    test('PATH-42 AgentID数字', () async {
      expect(Paths.agent('123'), '/api/agents/123');
    });

    test('PATH-43 会话ID特殊', () async {
      expect(Paths.conversationMessages('c-1'), '/api/conversations/c-1/messages');
    });

    test('PATH-44 空任务ID', () async {
      expect(Paths.task(''), '/api/tasks/');
    });

    test('PATH-45 空记忆键', () async {
      expect(Paths.memory(''), '/api/memories/');
    });

    test('PATH-46 嵌套子任务', () async {
      expect(Paths.subtaskApprove('t/1','s 2'), '/api/tasks/t/1/subtasks/s 2/approve');
    });

    test('PATH-47 超长ID', () async {
      expect(Paths.task('x'*20), '/api/tasks/xxxxxxxxxxxxxxxxxxxx');
    });

    test('PATH-48 chat无尾斜杠', () async {
      expect(Paths.chat, '/api/chat');
    });

    test('PATH-49 events路径', () async {
      expect(Paths.events, '/api/events');
    });

    test('PATH-50 tasks路径', () async {
      expect(Paths.tasks, '/api/tasks');
    });

  });
}
