/// 明文 HTTP 的收口判定。
///
/// AndroidManifest 里 `usesCleartextTraffic="true"` 关不掉（局域网直连就靠它），
/// 风险只能在 App 侧收口：内网/回环地址放行，公网 http 明确提示。
/// 这个测试钉住两个方向 —— 别把公网地址放过去（令牌会裸奔），
/// 也别把正常的局域网用法误报成风险（用户会以为坏了）。
library;

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/config.dart';

void main() {
  test('内网与回环地址不提示', () {
    for (final url in <String>[
      'http://127.0.0.1:8765',
      'http://localhost:8765',
      'http://192.168.1.8:8765',
      'http://192.168.31.1',
      'http://10.0.0.7:8765',
      'http://172.16.3.9:8765',
      'http://172.31.255.254:8765',
      'http://169.254.1.2:8765',
      'http://mac-mini.local:8765',
      '192.168.1.8:8765', // 没写协议：normalizeBaseUrl 补成 http 后仍是内网
    ]) {
      expect(cleartextWarning(url), isNull, reason: '$url 属于内网，不该提示');
    }
  });

  test('公网明文地址必须提示', () {
    for (final url in <String>[
      'http://8.8.8.8:8765',
      'http://example.com:8765',
      'http://172.32.0.1:8765', // 172.32 已出 172.16/12 网段
      'http://11.0.0.1:8765',
      'myagent.example.com:8765', // 自动补 http://
    ]) {
      final warning = cleartextWarning(url);
      expect(warning, isNotNull, reason: '$url 是公网明文，必须提示');
      expect(warning, contains('HTTPS'));
    }
  });

  test('HTTPS 一律不提示；空地址不提示', () {
    expect(cleartextWarning('https://example.com'), isNull);
    expect(cleartextWarning('https://192.168.1.8:8765'), isNull);
    expect(cleartextWarning(''), isNull);
    expect(cleartextWarning('   '), isNull);
  });
}
