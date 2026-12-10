/// 版本号一致性。
///
/// `core/config.dart` 里的 `appVersionName` / `appVersionCode` 是手抄 pubspec.yaml 的，
/// 抄漏了不会有任何报错 —— 只会让 `app_latest` 的版本比较默默失效、更新提示不再出现。
/// 这个测试把两边钉死：改一边不改另一边，测试就红。
library;

import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:xiaoxiao/core/config.dart';

void main() {
  test('config.dart 的版本常量与 pubspec.yaml 一致', () {
    // flutter test 的工作目录就是包根目录（apps/mobile）
    final pubspec = File('pubspec.yaml').readAsStringSync();
    final match =
        RegExp(r'^version:\s*([0-9]+\.[0-9]+\.[0-9]+)\+([0-9]+)\s*$',
                multiLine: true)
            .firstMatch(pubspec);

    expect(match, isNotNull,
        reason: 'pubspec.yaml 里没有形如 `version: 1.0.0+3` 的版本行');

    final name = match!.group(1)!;
    final code = int.parse(match.group(2)!);

    expect(appVersionName, name,
        reason: 'config.dart 的 appVersionName 与 pubspec.yaml 不一致（改版本号漏了一处）');
    expect(appVersionCode, code,
        reason: 'config.dart 的 appVersionCode 与 pubspec.yaml 不一致（改版本号漏了一处）');
  });
}
