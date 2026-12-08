/// 自动生成：配置管理 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/config.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  group('配置管理（50 用例）', () {
    test('CFG-01 裸 IP 补协议', () async {
      expect(AppSettings.normalizeBaseUrl('192.168.1.8:8765'), 'http://192.168.1.8:8765');
    });

    test('CFG-02 域名补协议', () async {
      expect(AppSettings.normalizeBaseUrl('example.com'), 'http://example.com');
    });

    test('CFG-03 https 保留', () async {
      expect(AppSettings.normalizeBaseUrl('https://example.com'), 'https://example.com');
    });

    test('CFG-04 http 保留', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com'), 'http://example.com');
    });

    test('CFG-05 去一个斜杠', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com/'), 'http://example.com');
    });

    test('CFG-06 去多个斜杠', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com///'), 'http://example.com');
    });

    test('CFG-07 前导空格', () async {
      expect(AppSettings.normalizeBaseUrl('  http://example.com'), 'http://example.com');
    });

    test('CFG-08 尾随空格', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com  '), 'http://example.com');
    });

    test('CFG-09 前后空格', () async {
      expect(AppSettings.normalizeBaseUrl('  http://example.com  '), 'http://example.com');
    });

    test('CFG-10 空串', () async {
      expect(AppSettings.normalizeBaseUrl(''), '');
    });

    test('CFG-11 纯空格', () async {
      expect(AppSettings.normalizeBaseUrl('   '), '');
    });

    test('CFG-12 带路径', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com/api'), 'http://example.com/api');
    });

    test('CFG-13 带路径带斜杠', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com/api/'), 'http://example.com/api');
    });

    test('CFG-14 带端口', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com:8080'), 'http://example.com:8080');
    });

    test('CFG-15 大写协议', () async {
      expect(AppSettings.normalizeBaseUrl('HTTP://example.com'), 'http://HTTP://example.com');
    });

    test('CFG-16 localhost', () async {
      expect(AppSettings.normalizeBaseUrl('localhost:8765'), 'http://localhost:8765');
    });

    test('CFG-17 IP 带路径', () async {
      expect(AppSettings.normalizeBaseUrl('10.0.0.1:8765/x'), 'http://10.0.0.1:8765/x');
    });

    test('CFG-18 中文域名', () async {
      expect(AppSettings.normalizeBaseUrl('-example.com'), 'http://-example.com');
    });

    test('CFG-19 单斜杠', () async {
      expect(AppSettings.normalizeBaseUrl('/'), 'http:');
    });

    test('CFG-20 双斜杠开头', () async {
      expect(AppSettings.normalizeBaseUrl('//example.com'), 'http:////example.com');
    });

    test('CFG-21 带查询串', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com?a=1'), 'http://example.com?a=1');
    });

    test('CFG-22 带片段', () async {
      expect(AppSettings.normalizeBaseUrl('http://example.com#x'), 'http://example.com#x');
    });

    test('CFG-23 IPv6', () async {
      expect(AppSettings.normalizeBaseUrl('[::1]:8765'), 'http://[::1]:8765');
    });

    test('CFG-24 IPv6 带协议', () async {
      expect(AppSettings.normalizeBaseUrl('http://[::1]:8765'), 'http://[::1]:8765');
    });

    test('CFG-25 数字域名', () async {
      expect(AppSettings.normalizeBaseUrl('123.456'), 'http://123.456');
    });

    test('CFG-26 只有协议', () async {
      expect(AppSettings.normalizeBaseUrl('http://'), 'http:');
    });

    test('CFG-27 协议加斜杠', () async {
      expect(AppSettings.normalizeBaseUrl('https://'), 'https:');
    });

    test('CFG-28 多级路径', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com/b/c/d'), 'http://a.com/b/c/d');
    });

    test('CFG-29 尾随多个空格斜杠', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com/  '), 'http://a.com');
    });

    test('CFG-30 空格夹杂', () async {
      expect(AppSettings.normalizeBaseUrl(' http://a.com/path/ '), 'http://a.com/path');
    });

    test('CFG-31 tab 前缀', () async {
      expect(AppSettings.normalizeBaseUrl('\thttp://a.com'), 'http://a.com');
    });

    test('CFG-32 换行前缀', () async {
      expect(AppSettings.normalizeBaseUrl('\nhttp://a.com'), 'http://a.com');
    });

    test('CFG-33 回车', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com\r'), 'http://a.com');
    });

    test('CFG-34 emoji', () async {
      expect(AppSettings.normalizeBaseUrl('😀'), 'http://😀');
    });

    test('CFG-35 中文', () async {
      expect(AppSettings.normalizeBaseUrl('中文地址'), 'http://中文地址');
    });

    test('CFG-36 冒号结尾', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com:'), 'http://a.com:');
    });

    test('CFG-37 问号结尾', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com?'), 'http://a.com?');
    });

    test('CFG-38 井号结尾', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com#'), 'http://a.com#');
    });

    test('CFG-39 双协议', () async {
      expect(AppSettings.normalizeBaseUrl('http://https://a.com'), 'http://https://a.com');
    });

    test('CFG-40 大写域名', () async {
      expect(AppSettings.normalizeBaseUrl('http://EXAMPLE.COM'), 'http://EXAMPLE.COM');
    });

    test('CFG-41 端口0', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com:0'), 'http://a.com:0');
    });

    test('CFG-42 超长', () async {
      expect(AppSettings.normalizeBaseUrl('http://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.com'), 'http://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.com');
    });

    test('CFG-43 下划线域名', () async {
      expect(AppSettings.normalizeBaseUrl('http://a_b.com'), 'http://a_b.com');
    });

    test('CFG-44 点开头', () async {
      expect(AppSettings.normalizeBaseUrl('.example.com'), 'http://.example.com');
    });

    test('CFG-45 点结尾', () async {
      expect(AppSettings.normalizeBaseUrl('example.com.'), 'http://example.com.');
    });

    test('CFG-46 带用户', () async {
      expect(AppSettings.normalizeBaseUrl('http://user@a.com'), 'http://user@a.com');
    });

    test('CFG-47 短横线', () async {
      expect(AppSettings.normalizeBaseUrl('-h'), 'http://-h');
    });

    test('CFG-48 只有冒号', () async {
      expect(AppSettings.normalizeBaseUrl(':'), 'http://:');
    });

    test('CFG-49 at符号', () async {
      expect(AppSettings.normalizeBaseUrl('http://a.com@b.com'), 'http://a.com@b.com');
    });

    test('CFG-50 波浪号', () async {
      expect(AppSettings.normalizeBaseUrl('~user'), 'http://~user');
    });

  });
}
