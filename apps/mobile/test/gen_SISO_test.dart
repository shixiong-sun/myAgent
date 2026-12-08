/// 自动生成：ISO短时间shortIso 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/app/widgets.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('ISO短时间shortIso（50 用例）', () {
    test('SISO-01 invalid-1', () async {
      expect(shortIso(null), '');
    });

    test('SISO-02 invalid-2', () async {
      expect(shortIso(''), '');
    });

    test('SISO-03 invalid-3', () async {
      expect(shortIso(123), '');
    });

    test('SISO-04 invalid-4', () async {
      expect(shortIso(1.5), '');
    });

    test('SISO-05 invalid-5', () async {
      expect(shortIso(true), '');
    });

    test('SISO-06 invalid-6', () async {
      expect(shortIso([]), '');
    });

    test('SISO-07 invalid-7', () async {
      expect(shortIso({}), '');
    });

    test('SISO-08 invalid-8', () async {
      expect(shortIso('abc'), '');
    });

    test('SISO-09 invalid-9', () async {
      expect(shortIso('   '), '');
    });

    test('SISO-10 iso-10', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 9, 7);expect(shortIso(t.toIso8601String()), '09:07');
    });

    test('SISO-11 iso-11', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortIso(t.toIso8601String()), '昨天');
    });

    test('SISO-12 iso-12', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 11, 11);expect(shortIso(t.toIso8601String()), '11-11');
    });

    test('SISO-13 iso-13', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 12, 12);expect(shortIso(t.toIso8601String()), '12-12');
    });

    test('SISO-14 iso-14', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 1, 13);expect(shortIso(t.toIso8601String()), '01-13');
    });

    test('SISO-15 iso-15', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 2, 14);expect(shortIso(t.toIso8601String()), '02-14');
    });

    test('SISO-16 iso-16', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 3, 15);expect(shortIso(t.toIso8601String()), '03-15');
    });

    test('SISO-17 iso-17', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 4, 16);expect(shortIso(t.toIso8601String()), '04-16');
    });

    test('SISO-18 iso-18', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 5, 17);expect(shortIso(t.toIso8601String()), '05-17');
    });

    test('SISO-19 iso-19', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 6, 18);expect(shortIso(t.toIso8601String()), '06-18');
    });

    test('SISO-20 iso-20', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 9, 7);expect(shortIso(t.toIso8601String()), '09:07');
    });

    test('SISO-21 iso-21', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortIso(t.toIso8601String()), '昨天');
    });

    test('SISO-22 iso-22', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 9, 21);expect(shortIso(t.toIso8601String()), '09-21');
    });

    test('SISO-23 iso-23', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 10, 22);expect(shortIso(t.toIso8601String()), '10-22');
    });

    test('SISO-24 iso-24', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 11, 23);expect(shortIso(t.toIso8601String()), '11-23');
    });

    test('SISO-25 iso-25', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 12, 24);expect(shortIso(t.toIso8601String()), '12-24');
    });

    test('SISO-26 iso-26', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 1, 25);expect(shortIso(t.toIso8601String()), '01-25');
    });

    test('SISO-27 iso-27', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 2, 26);expect(shortIso(t.toIso8601String()), '02-26');
    });

    test('SISO-28 iso-28', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 3, 27);expect(shortIso(t.toIso8601String()), '03-27');
    });

    test('SISO-29 iso-29', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 4, 28);expect(shortIso(t.toIso8601String()), '04-28');
    });

    test('SISO-30 iso-30', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 9, 7);expect(shortIso(t.toIso8601String()), '09:07');
    });

    test('SISO-31 iso-31', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortIso(t.toIso8601String()), '昨天');
    });

    test('SISO-32 iso-32', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 7, 3);expect(shortIso(t.toIso8601String()), '07-03');
    });

    test('SISO-33 iso-33', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 8, 4);expect(shortIso(t.toIso8601String()), '08-04');
    });

    test('SISO-34 iso-34', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 9, 5);expect(shortIso(t.toIso8601String()), '09-05');
    });

    test('SISO-35 iso-35', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 10, 6);expect(shortIso(t.toIso8601String()), '10-06');
    });

    test('SISO-36 iso-36', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 11, 7);expect(shortIso(t.toIso8601String()), '11-07');
    });

    test('SISO-37 iso-37', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 12, 8);expect(shortIso(t.toIso8601String()), '12-08');
    });

    test('SISO-38 iso-38', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 1, 9);expect(shortIso(t.toIso8601String()), '01-09');
    });

    test('SISO-39 iso-39', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 2, 10);expect(shortIso(t.toIso8601String()), '02-10');
    });

    test('SISO-40 iso-40', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 9, 7);expect(shortIso(t.toIso8601String()), '09:07');
    });

    test('SISO-41 iso-41', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));expect(shortIso(t.toIso8601String()), '昨天');
    });

    test('SISO-42 iso-42', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 5, 13);expect(shortIso(t.toIso8601String()), '05-13');
    });

    test('SISO-43 iso-43', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 6, 14);expect(shortIso(t.toIso8601String()), '06-14');
    });

    test('SISO-44 iso-44', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 7, 15);expect(shortIso(t.toIso8601String()), '07-15');
    });

    test('SISO-45 iso-45', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 8, 16);expect(shortIso(t.toIso8601String()), '08-16');
    });

    test('SISO-46 iso-46', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 9, 17);expect(shortIso(t.toIso8601String()), '09-17');
    });

    test('SISO-47 iso-47', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 10, 18);expect(shortIso(t.toIso8601String()), '10-18');
    });

    test('SISO-48 iso-48', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 11, 19);expect(shortIso(t.toIso8601String()), '11-19');
    });

    test('SISO-49 iso-49', () async {
      final now = DateTime.now();final t = DateTime(now.year - 1, 12, 20);expect(shortIso(t.toIso8601String()), '12-20');
    });

    test('SISO-50 iso-50', () async {
      final now = DateTime.now();final t = DateTime(now.year, now.month, now.day, 9, 7);expect(shortIso(t.toIso8601String()), '09:07');
    });

  });
}
