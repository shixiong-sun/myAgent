/// 自动生成：数字千分位 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/app/widgets.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('数字千分位（50 用例）', () {
    test('THO-01 value-0', () async {
      expect(thousands(0), '0');
    });

    test('THO-02 value-1', () async {
      expect(thousands(1), '1');
    });

    test('THO-03 value-9', () async {
      expect(thousands(9), '9');
    });

    test('THO-04 value-10', () async {
      expect(thousands(10), '10');
    });

    test('THO-05 value-99', () async {
      expect(thousands(99), '99');
    });

    test('THO-06 value-100', () async {
      expect(thousands(100), '100');
    });

    test('THO-07 value-999', () async {
      expect(thousands(999), '999');
    });

    test('THO-08 value-1000', () async {
      expect(thousands(1000), '1,000');
    });

    test('THO-09 value-1001', () async {
      expect(thousands(1001), '1,001');
    });

    test('THO-10 value-1234', () async {
      expect(thousands(1234), '1,234');
    });

    test('THO-11 value-9999', () async {
      expect(thousands(9999), '9,999');
    });

    test('THO-12 value-10000', () async {
      expect(thousands(10000), '10,000');
    });

    test('THO-13 value-12345', () async {
      expect(thousands(12345), '12,345');
    });

    test('THO-14 value-100000', () async {
      expect(thousands(100000), '100,000');
    });

    test('THO-15 value-999999', () async {
      expect(thousands(999999), '999,999');
    });

    test('THO-16 value-1000000', () async {
      expect(thousands(1000000), '1,000,000');
    });

    test('THO-17 value-1832058', () async {
      expect(thousands(1832058), '1,832,058');
    });

    test('THO-18 value--1', () async {
      expect(thousands(-1), '-1');
    });

    test('THO-19 value--9', () async {
      expect(thousands(-9), '-9');
    });

    test('THO-20 value--10', () async {
      expect(thousands(-10), '-10');
    });

    test('THO-21 value--999', () async {
      expect(thousands(-999), '-999');
    });

    test('THO-22 value--1000', () async {
      expect(thousands(-1000), '-1,000');
    });

    test('THO-23 value--1234', () async {
      expect(thousands(-1234), '-1,234');
    });

    test('THO-24 value--1000000', () async {
      expect(thousands(-1000000), '-1,000,000');
    });

    test('THO-25 value--1832058', () async {
      expect(thousands(-1832058), '-1,832,058');
    });

    test('THO-26 value-1000000000', () async {
      expect(thousands(1000000000), '1,000,000,000');
    });

    test('THO-27 value-123456789', () async {
      expect(thousands(123456789), '123,456,789');
    });

    test('THO-28 value-999999999', () async {
      expect(thousands(999999999), '999,999,999');
    });

    test('THO-29 value-2147483647', () async {
      expect(thousands(2147483647), '2,147,483,647');
    });

    test('THO-30 value--2147483648', () async {
      expect(thousands(-2147483648), '-2,147,483,648');
    });

    test('THO-31 value-2000000031', () async {
      expect(thousands(2000000031), '2,000,000,031');
    });

    test('THO-32 value-2000000032', () async {
      expect(thousands(2000000032), '2,000,000,032');
    });

    test('THO-33 value-2000000033', () async {
      expect(thousands(2000000033), '2,000,000,033');
    });

    test('THO-34 value-2000000034', () async {
      expect(thousands(2000000034), '2,000,000,034');
    });

    test('THO-35 value-2000000035', () async {
      expect(thousands(2000000035), '2,000,000,035');
    });

    test('THO-36 value-2000000036', () async {
      expect(thousands(2000000036), '2,000,000,036');
    });

    test('THO-37 value-2000000037', () async {
      expect(thousands(2000000037), '2,000,000,037');
    });

    test('THO-38 value-2000000038', () async {
      expect(thousands(2000000038), '2,000,000,038');
    });

    test('THO-39 value-2000000039', () async {
      expect(thousands(2000000039), '2,000,000,039');
    });

    test('THO-40 value-2000000040', () async {
      expect(thousands(2000000040), '2,000,000,040');
    });

    test('THO-41 value-2000000041', () async {
      expect(thousands(2000000041), '2,000,000,041');
    });

    test('THO-42 value-2000000042', () async {
      expect(thousands(2000000042), '2,000,000,042');
    });

    test('THO-43 value-2000000043', () async {
      expect(thousands(2000000043), '2,000,000,043');
    });

    test('THO-44 value-2000000044', () async {
      expect(thousands(2000000044), '2,000,000,044');
    });

    test('THO-45 value-2000000045', () async {
      expect(thousands(2000000045), '2,000,000,045');
    });

    test('THO-46 value-2000000046', () async {
      expect(thousands(2000000046), '2,000,000,046');
    });

    test('THO-47 value-2000000047', () async {
      expect(thousands(2000000047), '2,000,000,047');
    });

    test('THO-48 value-2000000048', () async {
      expect(thousands(2000000048), '2,000,000,048');
    });

    test('THO-49 value-2000000049', () async {
      expect(thousands(2000000049), '2,000,000,049');
    });

    test('THO-50 value-2000000050', () async {
      expect(thousands(2000000050), '2,000,000,050');
    });

  });
}
