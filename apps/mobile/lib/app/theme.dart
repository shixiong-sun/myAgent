/// 视觉：ChatGPT 那套黑白灰，跟随系统深浅色。
///
/// 规矩（改界面前先读）：
///   1. 一屏只允许一处强调色：一个主按钮，或一个「活着」的状态点；
///   2. 不用渐变、发光、彩色阴影；层次靠色阶 + 一条发丝线；
///   3. 字号只有四档（11/13/15/17）；标题/问候另用 24；
///   4. 数字等宽，右对齐。
///
/// 深浅色怎么来的：`Tone` 的每个 getter 都读当前 platformBrightness，
/// `MaterialApp` 用 themeMode: system 监听系统亮度变化并重建整棵树，
/// 于是所有 `Tone.xxx` 自动换色，页面不用各自判断。
library;

import 'package:material_ui/material_ui.dart';

/// 一套色板。深浅各一份，Tone 按系统亮度挑。
class _Palette {
  const _Palette({
    required this.bg,
    required this.surface,
    required this.surfaceHigh,
    required this.hairline,
    required this.ink,
    required this.ink2,
    required this.muted,
    required this.accent,
    required this.onAccent,
    required this.good,
    required this.warn,
    required this.danger,
  });

  final Color bg;
  final Color surface;
  final Color surfaceHigh;
  final Color hairline;
  final Color ink;
  final Color ink2;
  final Color muted;

  /// 唯一强调色：深色是白，浅色是黑（ChatGPT 的主按钮/发送键就是这个逻辑）。
  final Color accent;

  /// 强调色上的文字：跟 accent 反相。
  final Color onAccent;

  final Color good;
  final Color warn;
  final Color danger;
}

const _darkPalette = _Palette(
  bg: Color(0xFF212121),
  surface: Color(0xFF2F2F2F),
  surfaceHigh: Color(0xFF383838),
  hairline: Color(0x1AFFFFFF),
  ink: Color(0xFFECECEC),
  ink2: Color(0xFFB0B0B0),
  muted: Color(0xFF8C8C8C),
  accent: Color(0xFFECECEC),
  onAccent: Color(0xFF171717),
  good: Color(0xFF5FB88A),
  warn: Color(0xFFD9A657),
  danger: Color(0xFFE06C6C),
);

const _lightPalette = _Palette(
  bg: Color(0xFFFFFFFF),
  surface: Color(0xFFF4F4F4),
  surfaceHigh: Color(0xFFEAEAEA),
  hairline: Color(0x1A000000),
  ink: Color(0xFF0D0D0D),
  ink2: Color(0xFF4D4D4D),
  muted: Color(0xFF8A8A8A),
  accent: Color(0xFF0D0D0D),
  onAccent: Color(0xFFFFFFFF),
  good: Color(0xFF188038),
  warn: Color(0xFFB06000),
  danger: Color(0xFFC5221F),
);

/// 右进右出的页面转场：新页从右侧滑入，返回时从原路退回。
class SlideRightTransitionsBuilder extends PageTransitionsBuilder {
  const SlideRightTransitionsBuilder();

  @override
  Widget buildTransitions<T>(
    PageRoute<T> route,
    BuildContext context,
    Animation<double> animation,
    Animation<double> secondaryAnimation,
    Widget child,
  ) {
    final curved = CurvedAnimation(
      parent: animation,
      curve: Curves.easeOutCubic,
      reverseCurve: Curves.easeInCubic,
    );
    return SlideTransition(
      position: Tween<Offset>(
        begin: const Offset(1, 0),
        end: Offset.zero,
      ).animate(curved),
      child: FadeTransition(opacity: curved, child: child),
    );
  }
}

/// 色阶入口。保持原来的成员名，调用点一行都不用改。
class Tone {
  static _Palette get _p => WidgetsBinding.instance.platformDispatcher.platformBrightness ==
          Brightness.dark
      ? _darkPalette
      : _lightPalette;

  static Color get bg => _p.bg;
  static Color get surface => _p.surface;
  static Color get surfaceHigh => _p.surfaceHigh;
  static Color get hairline => _p.hairline;
  static Color get ink => _p.ink;
  static Color get ink2 => _p.ink2;
  static Color get muted => _p.muted;

  /// 老代码里叫 brass（黄铜），现在语义是「唯一强调色」，名字留着少改调用点。
  static Color get brass => _p.accent;
  static Color get onAccent => _p.onAccent;

  static Color get good => _p.good;
  static Color get warn => _p.warn;
  static Color get danger => _p.danger;
}

const s4 = 4.0;
const s8 = 8.0;
const s12 = 12.0;
const s16 = 16.0;
const s20 = 20.0;
const s24 = 24.0;
const s32 = 32.0;

const rControl = 10.0;
const rCard = 14.0;
const rPanel = 18.0;

/// 中文兜底字体：Android 系统字体是 Noto Sans CJK，macOS 是 PingFang。
const cjkFallback = <String>[
  'Noto Sans CJK SC',
  'Noto Sans SC',
  'Source Han Sans SC',
  'PingFang SC',
  'Microsoft YaHei',
  'sans-serif',
];

/// 数字样式：等宽，避免数字跳动。
const numStyle = TextStyle(
  fontFamily: 'monospace',
  fontFamilyFallback: ['Menlo', 'Courier', 'Noto Sans Mono', 'sans-serif'],
  fontSize: 13,
  color: Color(0xFFECECEC),
  letterSpacing: -0.2,
);

TextStyle tMeta() => TextStyle(
    fontSize: 11, color: Tone.muted, height: 1.4, fontFamilyFallback: cjkFallback);
TextStyle tLabel() => TextStyle(
    fontSize: 13, color: Tone.ink2, height: 1.45, fontFamilyFallback: cjkFallback);
TextStyle tBody() =>
    TextStyle(fontSize: 15, color: Tone.ink, height: 1.5, fontFamilyFallback: cjkFallback);
TextStyle tTitle() => TextStyle(
      fontSize: 17,
      color: Tone.ink,
      fontWeight: FontWeight.w500,
      height: 1.3,
      fontFamilyFallback: cjkFallback,
    );

/// 状态色：只表示意思（好/警告/坏），不表示分类。
Color statusColor(String status) {
  switch (status) {
    case 'succeeded':
    case 'approved':
    case 'enabled':
    case 'idle':
      return Tone.good;
    case 'running':
    case 'planning':
    case 'busy':
      return Tone.brass;
    case 'awaiting_approval':
    case 'blocked':
    case 'partial':
    case 'pending':
      return Tone.warn;
    case 'failed':
    case 'error':
    case 'timeout':
    case 'rejected':
    case 'cancelled':
    case 'offline':
    case 'disabled':
      return Tone.danger;
    default:
      return Tone.muted;
  }
}

/// 按亮度构建整套 ThemeData。main() 里 light/dark 各调一次。
ThemeData buildTheme(Brightness brightness) {
  final dark = brightness == Brightness.dark;
  final p = dark ? _darkPalette : _lightPalette;
  final base = dark
      ? ThemeData.dark(useMaterial3: true)
      : ThemeData.light(useMaterial3: true);
  return base.copyWith(
    scaffoldBackgroundColor: p.bg,
    canvasColor: p.bg,
    colorScheme: base.colorScheme.copyWith(
      primary: p.accent,
      secondary: p.accent,
      surface: p.surface,
      error: p.danger,
    ),
    dividerColor: p.hairline,
    pageTransitionsTheme: const PageTransitionsTheme(
      builders: {
        TargetPlatform.android: SlideRightTransitionsBuilder(),
        TargetPlatform.iOS: SlideRightTransitionsBuilder(),
      },
    ),
    textTheme: base.textTheme
        .apply(bodyColor: p.ink, displayColor: p.ink)
        .apply(fontFamilyFallback: cjkFallback),
    appBarTheme: AppBarTheme(
      backgroundColor: p.bg,
      surfaceTintColor: Colors.transparent,
      elevation: 0,
      centerTitle: false,
      titleTextStyle: TextStyle(
        fontSize: 17,
        color: p.ink,
        fontWeight: FontWeight.w500,
        fontFamilyFallback: cjkFallback,
      ),
      iconTheme: IconThemeData(color: p.ink2, size: 20),
    ),
    inputDecorationTheme: InputDecorationTheme(
      filled: true,
      fillColor: p.surfaceHigh,
      hintStyle: TextStyle(fontSize: 15, color: p.muted),
      contentPadding: const EdgeInsets.symmetric(horizontal: s12, vertical: s12),
      border: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: BorderSide.none,
      ),
      enabledBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: BorderSide(color: p.hairline),
      ),
      focusedBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: BorderSide(color: p.muted),
      ),
    ),
    snackBarTheme: SnackBarThemeData(
      backgroundColor: p.surfaceHigh,
      contentTextStyle: TextStyle(color: p.ink, fontSize: 13),
      behavior: SnackBarBehavior.floating,
    ),
    bottomNavigationBarTheme: BottomNavigationBarThemeData(
      backgroundColor: p.bg,
      selectedItemColor: p.ink,
      unselectedItemColor: p.muted,
      type: BottomNavigationBarType.fixed,
      showUnselectedLabels: true,
      selectedLabelStyle: const TextStyle(fontSize: 11),
      unselectedLabelStyle: const TextStyle(fontSize: 11),
      elevation: 0,
    ),
  );
}
