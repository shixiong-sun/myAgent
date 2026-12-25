/// 纯逻辑单测：不起界面、不打网络。
///
/// 只钉两类东西：
///   1. 地址/时间/状态这些「一错就到处错」的转换；
///   2. 请求路径与服务端契约一致（路径写错了 App 会 404，现场极难查）。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/api.dart';
import 'package:xiaoxiao/core/config.dart';
import 'package:xiaoxiao/core/models.dart';
import 'package:xiaoxiao/features/chat_page.dart';

void main() {
  group('地址规整', () {
    test('裸 IP 补协议', () {
      expect(AppSettings.normalizeBaseUrl('192.168.1.8:8765'), 'http://192.168.1.8:8765');
    });

    test('去掉结尾斜杠', () {
      expect(AppSettings.normalizeBaseUrl('https://example.com/'), 'https://example.com');
      expect(AppSettings.normalizeBaseUrl('https://example.com///'), 'https://example.com');
    });

    test('空串保持空', () {
      expect(AppSettings.normalizeBaseUrl('   '), '');
    });
  });

  group('状态中文', () {
    test('常见任务状态', () {
      expect(statusLabel('awaiting_approval'), '等审批');
      expect(statusLabel('running'), '执行中');
      expect(statusLabel('succeeded'), '完成');
      expect(statusLabel('partial'), '部分完成');
    });

    test('未知状态原样返回，不显示空白', () {
      expect(statusLabel('weird_state'), 'weird_state');
      expect(statusLabel(''), '未知');
    });
  });

  group('请求路径', () {
    test('任务相关路径与§9契约一致', () {
      expect(Paths.task('t1'), '/api/tasks/t1');
      expect(Paths.taskSubtasks('t1'), '/api/tasks/t1/subtasks');
      expect(Paths.taskRuns('t1'), '/api/tasks/t1/runs');
      expect(Paths.taskReport('t1'), '/api/tasks/t1/report');
      expect(Paths.taskEvents('t1'), '/api/tasks/t1/events');
      expect(Paths.subtaskApprove('t1', 's1'), '/api/tasks/t1/subtasks/s1/approve');
    });

    test('记忆键要 URL 编码（键里可能有空格/中文）', () {
      expect(Paths.memory('repo path'), '/api/memories/repo%20path');
    });
  });

  group('响应解析', () {
    test('闲聊：只有 reply', () {
      final result = ChatResult.fromJson({
        'intent': 'chat',
        'reply': '你好',
      });
      expect(result.hasTask, isFalse);
      expect(result.reply, '你好');
      expect(result.awaitingApproval, isFalse);
    });

    test('agents 模式：子任务 + 待审批', () {
      final result = ChatResult.fromJson({
        'intent': 'execute_task',
        'reply': '方案已就绪',
        'task_id': 'task_1',
        'status': 'awaiting_approval',
        'subtasks': [
          {'id': 's1', 'title': '分析', 'capability': 'code_analysis', 'depends_on': []},
          {
            'id': 's2',
            'title': '改码',
            'capability': 'code_edit',
            'depends_on': ['s1'],
            'requires_approval': true,
          },
        ],
      });
      expect(result.hasTask, isTrue);
      expect(result.awaitingApproval, isTrue);
      expect(result.subtasks.length, 2);
      expect(result.subtasks[1].dependsOn, ['s1']);
      expect(result.subtasks[1].requiresApproval, isTrue);
    });

    test('子任务：只有可执行状态且未批准才显示待审批', () {
      final pending = Subtask.fromJson({
        'id': 's1',
        'seq': 1,
        'title': '改码',
        'capability': 'code_edit',
        'status': 'pending',
        'requires_approval': true,
        'approved_at': null,
      });
      expect(pending.pendingApproval, isTrue);

      final approved = Subtask.fromJson({
        'id': 's1',
        'seq': 1,
        'title': '改码',
        'capability': 'code_edit',
        'status': 'running',
        'requires_approval': true,
        'approved_at': '2026-12-01T10:00:00Z',
      });
      expect(approved.pendingApproval, isFalse);
    });

    test('事件流字段', () {
      final event = BusEvent.fromJson({
        'at': '2026-12-01T10:00:00Z',
        'task_id': 't1',
        'subtask_id': 's1',
        'agent_id': 'claude_code',
        'kind': 'subtask_completed',
        'message': '完成',
      });
      expect(event.kind, 'subtask_completed');
      expect(event.taskId, 't1');
      expect(event.at, isNotNull);
    });
  });

  group('会话分组（抽屉 Today/Yesterday 分段）', () {
    final now = DateTime(2026, 12, 5, 15);

    ConversationSummary conv(String id, DateTime? at) =>
        ConversationSummary(id: id, title: id, createdAt: at);

    test('按天分到今天/昨天/过去7天/更早', () {
      final groups = groupConversations([
        conv('today', DateTime(2026, 12, 5, 8)),
        conv('yesterday', DateTime(2026, 12, 4, 22)),
        conv('week', DateTime(2026, 12, 1, 10)),
        conv('old', DateTime(2026, 11, 1, 10)),
      ], now: now);
      expect(groups.map((g) => g.label).toList(),
          ['今天', '昨天', '过去 7 天', '更早']);
      expect(groups[0].items.single.id, 'today');
      expect(groups[1].items.single.id, 'yesterday');
      expect(groups[2].items.single.id, 'week');
      expect(groups[3].items.single.id, 'old');
    });

    test('空组不输出', () {
      final groups = groupConversations([
        conv('a', DateTime(2026, 12, 5, 9)),
      ], now: now);
      expect(groups.length, 1);
      expect(groups.single.label, '今天');
    });

    test('不变量：无时间与未来的会话都归「更早」，一条不漏', () {
      final rows = [
        conv('no-time', null),
        conv('future', DateTime(2026, 12, 6, 9)),
        conv('today', DateTime(2026, 12, 5, 9)),
      ];
      final groups = groupConversations(rows, now: now);
      final allIds = groups.expand((g) => g.items).map((c) => c.id).toSet();
      expect(allIds, {'no-time', 'future', 'today'});
      final older = groups.firstWhere((g) => g.label == '更早');
      expect(older.items.map((c) => c.id).toList(), ['no-time', 'future']);
    });

    test('边界：整 7 天归过去7天，第 8 天归更早', () {
      final groups = groupConversations([
        conv('d7', DateTime(2026, 11, 28, 10)),
        conv('d8', DateTime(2026, 11, 27, 10)),
      ], now: now);
      expect(groups.firstWhere((g) => g.label == '过去 7 天').items.single.id, 'd7');
      expect(groups.firstWhere((g) => g.label == '更早').items.single.id, 'd8');
    });
  });
}
