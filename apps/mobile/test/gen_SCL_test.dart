/// 自动生成：状态颜色映射 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/app/theme.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('状态颜色映射（50 用例）', () {
    test('SCL-01 good-succeeded', () async {
      expect(statusColor('succeeded'), Tone.good);
    });

    test('SCL-02 good-approved', () async {
      expect(statusColor('approved'), Tone.good);
    });

    test('SCL-03 good-enabled', () async {
      expect(statusColor('enabled'), Tone.good);
    });

    test('SCL-04 good-idle', () async {
      expect(statusColor('idle'), Tone.good);
    });

    test('SCL-05 warn-awaiting_approval', () async {
      expect(statusColor('awaiting_approval'), Tone.warn);
    });

    test('SCL-06 warn-blocked', () async {
      expect(statusColor('blocked'), Tone.warn);
    });

    test('SCL-07 warn-partial', () async {
      expect(statusColor('partial'), Tone.warn);
    });

    test('SCL-08 warn-pending', () async {
      expect(statusColor('pending'), Tone.warn);
    });

    test('SCL-09 danger-failed', () async {
      expect(statusColor('failed'), Tone.danger);
    });

    test('SCL-10 danger-error', () async {
      expect(statusColor('error'), Tone.danger);
    });

    test('SCL-11 danger-timeout', () async {
      expect(statusColor('timeout'), Tone.danger);
    });

    test('SCL-12 danger-rejected', () async {
      expect(statusColor('rejected'), Tone.danger);
    });

    test('SCL-13 danger-cancelled', () async {
      expect(statusColor('cancelled'), Tone.danger);
    });

    test('SCL-14 danger-offline', () async {
      expect(statusColor('offline'), Tone.danger);
    });

    test('SCL-15 danger-disabled', () async {
      expect(statusColor('disabled'), Tone.danger);
    });

    test('SCL-16 brass-running', () async {
      expect(statusColor('running'), Tone.brass);
    });

    test('SCL-17 brass-planning', () async {
      expect(statusColor('planning'), Tone.brass);
    });

    test('SCL-18 brass-busy', () async {
      expect(statusColor('busy'), Tone.brass);
    });

    test('SCL-19 muted-＇unknown＇', () async {
      expect(statusColor('unknown'), Tone.muted);
    });

    test('SCL-20 muted-＇＇', () async {
      expect(statusColor(''), Tone.muted);
    });

    test('SCL-21 muted-＇something＇', () async {
      expect(statusColor('something'), Tone.muted);
    });

    test('SCL-22 muted-＇new＇', () async {
      expect(statusColor('new'), Tone.muted);
    });

    test('SCL-23 muted-＇queued＇', () async {
      expect(statusColor('queued'), Tone.muted);
    });

    test('SCL-24 muted-＇skipped＇', () async {
      expect(statusColor('skipped'), Tone.muted);
    });

    test('SCL-25 muted-＇A＇', () async {
      expect(statusColor('A'), Tone.muted);
    });

    test('SCL-26 muted-＇1＇', () async {
      expect(statusColor('1'), Tone.muted);
    });

    test('SCL-27 muted-＇-＇', () async {
      expect(statusColor('-'), Tone.muted);
    });

    test('SCL-28 muted-＇_＇', () async {
      expect(statusColor('_'), Tone.muted);
    });

    test('SCL-29 muted-29', () async {
      expect(statusColor('z29'), Tone.muted);
    });

    test('SCL-30 muted-30', () async {
      expect(statusColor('z30'), Tone.muted);
    });

    test('SCL-31 muted-31', () async {
      expect(statusColor('z31'), Tone.muted);
    });

    test('SCL-32 muted-32', () async {
      expect(statusColor('z32'), Tone.muted);
    });

    test('SCL-33 muted-33', () async {
      expect(statusColor('z33'), Tone.muted);
    });

    test('SCL-34 muted-34', () async {
      expect(statusColor('z34'), Tone.muted);
    });

    test('SCL-35 muted-35', () async {
      expect(statusColor('z35'), Tone.muted);
    });

    test('SCL-36 muted-36', () async {
      expect(statusColor('z36'), Tone.muted);
    });

    test('SCL-37 muted-37', () async {
      expect(statusColor('z37'), Tone.muted);
    });

    test('SCL-38 muted-38', () async {
      expect(statusColor('z38'), Tone.muted);
    });

    test('SCL-39 muted-39', () async {
      expect(statusColor('z39'), Tone.muted);
    });

    test('SCL-40 muted-40', () async {
      expect(statusColor('z40'), Tone.muted);
    });

    test('SCL-41 muted-41', () async {
      expect(statusColor('z41'), Tone.muted);
    });

    test('SCL-42 muted-42', () async {
      expect(statusColor('z42'), Tone.muted);
    });

    test('SCL-43 muted-43', () async {
      expect(statusColor('z43'), Tone.muted);
    });

    test('SCL-44 muted-44', () async {
      expect(statusColor('z44'), Tone.muted);
    });

    test('SCL-45 muted-45', () async {
      expect(statusColor('z45'), Tone.muted);
    });

    test('SCL-46 muted-46', () async {
      expect(statusColor('z46'), Tone.muted);
    });

    test('SCL-47 muted-47', () async {
      expect(statusColor('z47'), Tone.muted);
    });

    test('SCL-48 muted-48', () async {
      expect(statusColor('z48'), Tone.muted);
    });

    test('SCL-49 muted-49', () async {
      expect(statusColor('z49'), Tone.muted);
    });

    test('SCL-50 muted-50', () async {
      expect(statusColor('z50'), Tone.muted);
    });

  });
}
