/// 视觉：墨底 + 纸白字 + 一个黄铜色强调。
///
/// 规矩（改界面前先读）：
///   1. 一屏只允许一处强调色：一个主按钮，或一个「活着」的状态点；
///   2. 不用渐变、发光、彩色阴影；层次靠色阶 + 一条发丝线；
///   3. 字号只有四档（11/13/15/17），字重只有 400/500；
///   4. 数字等宽，右对齐。
library;

import 'package:material_ui/material_ui.dart';

/// 右进右出的页面转场：新页从右侧滑入，返回时从原路退回。
///
/// 为什么自己写：Flutter 3.50 把 cupertino 拆成了独立包（cupertino_ui），
/// 为了一个转场引入整个包不划算；Slide + Fade 组合能达到同样的空间感，
/// 而且「从哪进就从哪出」是空间一致性的硬要求，Material 默认的淡入淡出做不到。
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

class Tone {
  static const bg = Color(0xFF0B0D10);
  static const surface = Color(0xFF14181D);
  static const surfaceHigh = Color(0xFF1B2027);
  static const hairline = Color(0x14EDE9E0); // 纸白 8%
  static const ink = Color(0xFFEAE7E0);
  static const ink2 = Color(0xFFA8AEA8);
  static const muted = Color(0xFF7C837E);
  static const brass = Color(0xFFC8A961); // 唯一强调色
  static const good = Color(0xFF7FBF9B);
  static const warn = Color(0xFFD3A05C);
  static const danger = Color(0xFFC9706B);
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
/// 写出来是为了「不依赖平台默认兜底」——Web/HarmonyOS 上没有这一层就会显示方块。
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
  color: Tone.ink,
  letterSpacing: -0.2,
);

TextStyle tMeta() =>
    const TextStyle(fontSize: 11, color: Tone.muted, height: 1.4, fontFamilyFallback: cjkFallback);
TextStyle tLabel() =>
    const TextStyle(fontSize: 13, color: Tone.ink2, height: 1.45, fontFamilyFallback: cjkFallback);
TextStyle tBody() =>
    const TextStyle(fontSize: 15, color: Tone.ink, height: 1.5, fontFamilyFallback: cjkFallback);
TextStyle tTitle() => const TextStyle(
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
    case 'cancelling':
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

ThemeData buildTheme() {
  final base = ThemeData.dark(useMaterial3: true);
  return base.copyWith(
    scaffoldBackgroundColor: Tone.bg,
    canvasColor: Tone.bg,
    colorScheme: base.colorScheme.copyWith(
      primary: Tone.brass,
      secondary: Tone.brass,
      surface: Tone.surface,
      error: Tone.danger,
    ),
    dividerColor: Tone.hairline,
    // 页面转场统一「右进右出」：从哪来就回哪去，符合空间一致性。
    // Material 默认的 fade-through 在深色底上看起来像页面闪了一下。
    pageTransitionsTheme: const PageTransitionsTheme(
      builders: {
        TargetPlatform.android: SlideRightTransitionsBuilder(),
        TargetPlatform.iOS: SlideRightTransitionsBuilder(),
      },
    ),
    textTheme: base.textTheme
        .apply(bodyColor: Tone.ink, displayColor: Tone.ink)
        .apply(fontFamilyFallback: cjkFallback),
    appBarTheme: const AppBarTheme(
      backgroundColor: Tone.bg,
      surfaceTintColor: Colors.transparent,
      elevation: 0,
      centerTitle: false,
      titleTextStyle: TextStyle(
        fontSize: 17,
        color: Tone.ink,
        fontWeight: FontWeight.w500,
        fontFamilyFallback: cjkFallback,
      ),
      iconTheme: IconThemeData(color: Tone.ink2, size: 20),
    ),
    inputDecorationTheme: InputDecorationTheme(
      filled: true,
      fillColor: Tone.surfaceHigh,
      hintStyle: const TextStyle(fontSize: 15, color: Tone.muted),
      contentPadding: const EdgeInsets.symmetric(horizontal: s12, vertical: s12),
      border: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: BorderSide.none,
      ),
      enabledBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: const BorderSide(color: Tone.hairline),
      ),
      focusedBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: const BorderSide(color: Tone.muted),
      ),
    ),
    snackBarTheme: const SnackBarThemeData(
      backgroundColor: Tone.surfaceHigh,
      contentTextStyle: TextStyle(color: Tone.ink, fontSize: 13),
      behavior: SnackBarBehavior.floating,
    ),
    bottomNavigationBarTheme: const BottomNavigationBarThemeData(
      backgroundColor: Tone.bg,
      selectedItemColor: Tone.ink,
      unselectedItemColor: Tone.muted,
      type: BottomNavigationBarType.fixed,
      showUnselectedLabels: true,
      selectedLabelStyle: TextStyle(fontSize: 11),
      unselectedLabelStyle: TextStyle(fontSize: 11),
      elevation: 0,
    ),
  );
}
