/// 自动生成：短时间shortTime 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/app/widgets.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('短时间shortTime（50 用例）', () {
    test('STI-01 今天-00:07', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 0, 7);expect(shortTime(t), '00:07');
    });

    test('STI-02 今天-01:14', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 1, 14);expect(shortTime(t), '01:14');
    });

    test('STI-03 今天-02:21', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 2, 21);expect(shortTime(t), '02:21');
    });

    test('STI-04 今天-03:28', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 3, 28);expect(shortTime(t), '03:28');
    });

    test('STI-05 今天-04:35', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 4, 35);expect(shortTime(t), '04:35');
    });

    test('STI-06 今天-05:42', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 5, 42);expect(shortTime(t), '05:42');
    });

    test('STI-07 今天-06:49', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 6, 49);expect(shortTime(t), '06:49');
    });

    test('STI-08 今天-07:56', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 7, 56);expect(shortTime(t), '07:56');
    });

    test('STI-09 今天-08:03', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 8, 3);expect(shortTime(t), '08:03');
    });

    test('STI-10 今天-09:10', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 9, 10);expect(shortTime(t), '09:10');
    });

    test('STI-11 昨天-1', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-12 昨天-2', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-13 昨天-3', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-14 昨天-4', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-15 昨天-5', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-16 昨天-6', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-17 昨天-7', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-18 昨天-8', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-19 昨天-9', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-20 昨天-10', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortTime(t), '昨天');
    });

    test('STI-21 更早-01-01', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 1, 1);expect(shortTime(t), '01-01');
    });

    test('STI-22 更早-02-02', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 2, 2);expect(shortTime(t), '02-02');
    });

    test('STI-23 更早-03-03', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 3, 3);expect(shortTime(t), '03-03');
    });

    test('STI-24 更早-04-04', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 4, 4);expect(shortTime(t), '04-04');
    });

    test('STI-25 更早-05-05', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 5, 5);expect(shortTime(t), '05-05');
    });

    test('STI-26 更早-06-06', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 6, 6);expect(shortTime(t), '06-06');
    });

    test('STI-27 更早-07-07', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 7, 7);expect(shortTime(t), '07-07');
    });

    test('STI-28 更早-08-08', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 8, 8);expect(shortTime(t), '08-08');
    });

    test('STI-29 更早-09-09', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 9, 9);expect(shortTime(t), '09-09');
    });

    test('STI-30 更早-10-10', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 10, 10);expect(shortTime(t), '10-10');
    });

    test('STI-31 更早-11-11', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 11, 11);expect(shortTime(t), '11-11');
    });

    test('STI-32 更早-12-12', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 12, 12);expect(shortTime(t), '12-12');
    });

    test('STI-33 更早-01-13', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 1, 13);expect(shortTime(t), '01-13');
    });

    test('STI-34 更早-02-14', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 2, 14);expect(shortTime(t), '02-14');
    });

    test('STI-35 更早-03-15', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 3, 15);expect(shortTime(t), '03-15');
    });

    test('STI-36 更早-04-16', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 4, 16);expect(shortTime(t), '04-16');
    });

    test('STI-37 更早-05-17', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 5, 17);expect(shortTime(t), '05-17');
    });

    test('STI-38 更早-06-18', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 6, 18);expect(shortTime(t), '06-18');
    });

    test('STI-39 更早-07-19', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 7, 19);expect(shortTime(t), '07-19');
    });

    test('STI-40 更早-08-20', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 8, 20);expect(shortTime(t), '08-20');
    });

    test('STI-41 null', () async {
      expect(shortTime(null), '');
    });

    test('STI-42 格式-07-16', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 7, 16, 7, 3);expect(shortTime(t), '07-16');
    });

    test('STI-43 格式-08-17', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 8, 17, 7, 3);expect(shortTime(t), '08-17');
    });

    test('STI-44 格式-09-18', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 9, 18, 7, 3);expect(shortTime(t), '09-18');
    });

    test('STI-45 格式-10-19', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 10, 19, 7, 3);expect(shortTime(t), '10-19');
    });

    test('STI-46 格式-11-20', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 11, 20, 7, 3);expect(shortTime(t), '11-20');
    });

    test('STI-47 格式-12-21', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 12, 21, 7, 3);expect(shortTime(t), '12-21');
    });

    test('STI-48 格式-01-22', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 1, 22, 7, 3);expect(shortTime(t), '01-22');
    });

    test('STI-49 格式-02-23', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 2, 23, 7, 3);expect(shortTime(t), '02-23');
    });

    test('STI-50 格式-03-24', () async {
      final now = DateTime.now();final t = DateTime(now.year - 2, 3, 24, 7, 3);expect(shortTime(t), '03-24');
    });

  });
}
