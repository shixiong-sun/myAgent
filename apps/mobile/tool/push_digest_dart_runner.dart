/// 跨语言摘要校验的 Dart 侧执行器：读取 TSV（`label\tbase64(url)\tbase64(token)`），
/// 调用真实的 `pushConfigDigest()` 并输出 `label\tdigest`。
///
/// 由 `scripts/verify_push_digest.sh` 调用；只输出摘要，不打印 Token 原文。
library;

import 'dart:convert';
import 'dart:io';

import 'package:xiaoxiao/core/push_digest.dart';

void main(List<String> args) {
  if (args.length != 1) {
    stderr.writeln(
        'usage: dart run tool/push_digest_dart_runner.dart <vectors.tsv>');
    exit(64);
  }
  final lines = File(args.single).readAsLinesSync();
  final output = StringBuffer();
  for (final line in lines) {
    if (line.isEmpty) continue;
    final parts = line.split('\t');
    if (parts.length != 3) {
      stderr.writeln('bad vector line');
      exit(65);
    }
    final url = _decodeUtf8KeepingBom(base64.decode(parts[1]));
    final token = _decodeUtf8KeepingBom(base64.decode(parts[2]));
    output.writeln('${parts[0]}\t${pushConfigDigest(url, token)}');
  }
  stdout.write(output);
}

/// Dart 的 `utf8.decode` 会吞掉开头的 UTF-8 BOM（EF BB BF），而 Kotlin 的
/// `String(bytes, UTF_8)` 会保留 U+FEFF。前置一个哨兵字节再解码，保证两侧拿到
/// 完全相同的字符串（否则 BOM 向量无法验证真实行为）。
String _decodeUtf8KeepingBom(List<int> bytes) =>
    utf8.decode(<int>[0x41, ...bytes]).substring(1);
