/// 自动生成：API错误处理 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/api.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('API错误处理（50 用例）', () {
    test('ERR-01 unauthorized-0', () async {
      expect(ApiException(0, 'x').unauthorized, false);
    });

    test('ERR-02 unauthorized-200', () async {
      expect(ApiException(200, 'x').unauthorized, false);
    });

    test('ERR-03 unauthorized-201', () async {
      expect(ApiException(201, 'x').unauthorized, false);
    });

    test('ERR-04 unauthorized-204', () async {
      expect(ApiException(204, 'x').unauthorized, false);
    });

    test('ERR-05 unauthorized-400', () async {
      expect(ApiException(400, 'x').unauthorized, false);
    });

    test('ERR-06 unauthorized-401', () async {
      expect(ApiException(401, 'x').unauthorized, true);
    });

    test('ERR-07 unauthorized-403', () async {
      expect(ApiException(403, 'x').unauthorized, false);
    });

    test('ERR-08 unauthorized-404', () async {
      expect(ApiException(404, 'x').unauthorized, false);
    });

    test('ERR-09 unauthorized-409', () async {
      expect(ApiException(409, 'x').unauthorized, false);
    });

    test('ERR-10 unauthorized-422', () async {
      expect(ApiException(422, 'x').unauthorized, false);
    });

    test('ERR-11 unauthorized-429', () async {
      expect(ApiException(429, 'x').unauthorized, false);
    });

    test('ERR-12 unauthorized-500', () async {
      expect(ApiException(500, 'x').unauthorized, false);
    });

    test('ERR-13 unauthorized-502', () async {
      expect(ApiException(502, 'x').unauthorized, false);
    });

    test('ERR-14 unauthorized-503', () async {
      expect(ApiException(503, 'x').unauthorized, false);
    });

    test('ERR-15 unauthorized-504', () async {
      expect(ApiException(504, 'x').unauthorized, false);
    });

    test('ERR-16 toString-英文', () async {
      expect(ApiException(500, 'Not found').toString(), 'Not found');
    });

    test('ERR-17 toString-中文', () async {
      expect(ApiException(500, '令牌不对').toString(), '令牌不对');
    });

    test('ERR-18 toString-空串', () async {
      expect(ApiException(500, '').toString(), '');
    });

    test('ERR-19 toString-带换行', () async {
      expect(ApiException(500, 'a\nb').toString(), 'a\nb');
    });

    test('ERR-20 toString-很长', () async {
      expect(ApiException(500, 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx').toString(), 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx');
    });

    test('ERR-21 toString-数字', () async {
      expect(ApiException(500, '123').toString(), '123');
    });

    test('ERR-22 toString-emoji', () async {
      expect(ApiException(500, '😀').toString(), '😀');
    });

    test('ERR-23 toString-斜杠', () async {
      expect(ApiException(500, 'a/b').toString(), 'a/b');
    });

    test('ERR-24 toString-引号', () async {
      expect(ApiException(500, "a'b").toString(), "a'b");
    });

    test('ERR-25 toString-双引号', () async {
      expect(ApiException(500, 'a"b').toString(), 'a"b');
    });

    test('ERR-26 toString-冒号', () async {
      expect(ApiException(500, 'a:b').toString(), 'a:b');
    });

    test('ERR-27 toString-空格', () async {
      expect(ApiException(500, '  ').toString(), '  ');
    });

    test('ERR-28 toString-问号', () async {
      expect(ApiException(500, '?').toString(), '?');
    });

    test('ERR-29 toString-等号', () async {
      expect(ApiException(500, 'a=b').toString(), 'a=b');
    });

    test('ERR-30 statusCode-0', () async {
      expect(ApiException(0, 'e').statusCode, 0);
    });

    test('ERR-31 statusCode--1', () async {
      expect(ApiException(-1, 'e').statusCode, -1);
    });

    test('ERR-32 statusCode-999', () async {
      expect(ApiException(999, 'e').statusCode, 999);
    });

    test('ERR-33 statusCode-100', () async {
      expect(ApiException(100, 'e').statusCode, 100);
    });

    test('ERR-34 statusCode-301', () async {
      expect(ApiException(301, 'e').statusCode, 301);
    });

    test('ERR-35 statusCode-418', () async {
      expect(ApiException(418, 'e').statusCode, 418);
    });

    test('ERR-36 statusCode-1000', () async {
      expect(ApiException(1000, 'e').statusCode, 1000);
    });

    test('ERR-37 detail保留-37', () async {
      expect(ApiException(500, 'plain').detail, 'plain');
    });

    test('ERR-38 detail保留-38', () async {
      expect(ApiException(500, '中文详情').detail, '中文详情');
    });

    test('ERR-39 detail保留-39', () async {
      expect(ApiException(500, 'a,b').detail, 'a,b');
    });

    test('ERR-40 detail保留-40', () async {
      expect(ApiException(500, '[1,2]').detail, '[1,2]');
    });

    test('ERR-41 detail保留-41', () async {
      expect(ApiException(500, 'null').detail, 'null');
    });

    test('ERR-42 detail保留-42', () async {
      expect(ApiException(500, '0.5').detail, '0.5');
    });

    test('ERR-43 isException-43', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-44 isException-44', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-45 isException-45', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-46 isException-46', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-47 isException-47', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-48 isException-48', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-49 isException-49', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

    test('ERR-50 isException-50', () async {
      expect(ApiException(500, 'e'), isA<Exception>());
    });

  });
}
