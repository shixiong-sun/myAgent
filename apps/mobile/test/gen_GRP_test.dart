/// 自动生成：会话时间分组 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/models.dart';
import 'package:xiaoxiao/features/chat_page.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('会话时间分组（50 用例）', () {
    test('GRP-01 距今0天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 12, 5))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '今天');
    });

    test('GRP-02 距今1天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 12, 4))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '昨天');
    });

    test('GRP-03 距今2天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 12, 3))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '过去 7 天');
    });

    test('GRP-04 距今3天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 12, 2))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '过去 7 天');
    });

    test('GRP-05 距今4天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 12, 1))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '过去 7 天');
    });

    test('GRP-06 距今5天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 30))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '过去 7 天');
    });

    test('GRP-07 距今6天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 29))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '过去 7 天');
    });

    test('GRP-08 距今7天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 28))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '过去 7 天');
    });

    test('GRP-09 距今8天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 27))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '更早');
    });

    test('GRP-10 距今9天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 26))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '更早');
    });

    test('GRP-11 距今10天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 25))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '更早');
    });

    test('GRP-12 距今11天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 11, 24))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '更早');
    });

    test('GRP-13 未来1天', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: DateTime(2026, 12, 6))];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '更早');
    });

    test('GRP-14 无时间', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: null)];final g = groupConversations(rows, now: now);expect(g.length, 1);expect(g.single.label, '更早');
    });

    test('GRP-15 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-16 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-17 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-18 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-19 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-20 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-21 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-22 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-23 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-24 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-25 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-26 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-27 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-28 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-29 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-30 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-31 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-32 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-33 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-34 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-35 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-36 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-37 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-38 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-39 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-40 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-41 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-42 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-43 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-44 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-45 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

    test('GRP-46 多条-3', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(3, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 3);
    });

    test('GRP-47 多条-4', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(4, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 4);
    });

    test('GRP-48 多条-5', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(5, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 5);
    });

    test('GRP-49 多条-6', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(6, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 6);
    });

    test('GRP-50 多条-2', () async {
      final now = DateTime(2026, 12, 5, 15);final rows = List.generate(2, (i) => ConversationSummary(id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));final g = groupConversations(rows, now: now);expect(g.single.items.length, 2);
    });

  });
}
