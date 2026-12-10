/// 视觉：浅色磨砂玻璃（Frosted Glass）。
///
/// 令牌来源：Figma Make「小小 AI 控制台」的 App.tsx + 三张界面截图。
/// 规矩（改界面前先读）：
///   1. 底不是纯白，是 #F6F6F9 + 三团低饱和光晕（粉 / 薄荷 / 蓝），光晕只做气氛；
///   2. 一切容器是「半透明白 + 1px 白描边 + 极淡投影」，靠模糊吃背景，不用深色分层；
///   3. 强调色只有一个：蓝 #3E6FDD（选中态、主按钮、链接）；
///   4. 状态色只做「浅底 + 深字」的胶囊，不当主色用；
///   5. 圆角三档：胶囊 999、卡片 22、卡内块 16，图标块 12。
library;

import 'package:material_ui/material_ui.dart';

/// 色板（浅色磨砂玻璃，单套）。
class Tone {
  /// 画布底：偏冷的白，带一点点灰。
  static const bg = Color(0xFFF6F6F9);

  /// 卡片：半透明白（玻璃本体）。
  static const surface = Color(0x9EFFFFFF);

  /// 控件填充：更淡的一层白（chip / 输入框）。
  static const surfaceHigh = Color(0x80FFFFFF);

  /// 卡内分隔线。
  static const hairline = Color(0x143C3C43);

  /// 主文字。
  static const ink = Color(0xFF1B1D22);

  /// 次要文字。
  static const ink2 = Color(0xFF6E737C);

  /// 三级文字 / 占位。
  static const muted = Color(0xFF9AA0A8);

  /// 唯一强调色（老代码里叫 brass，名字保留）。
  static const brass = Color(0xFF3E6FDD);

  /// 强调色上的文字。
  static const onAccent = Color(0xFFFFFFFF);

  static const good = Color(0xFF3E9B62);
  static const warn = Color(0xFFC98A2E);
  static const danger = Color(0xFFDE5C52);

  /// 执行中用的青绿（状态胶囊专用）。
  static const teal = Color(0xFF2C6A76);

  /// 光晕三色。
  static const glowPink = Color(0xFFF4C7DB);
  static const glowMint = Color(0xFFCBEBDA);
  static const glowBlue = Color(0xFFCBDDF7);

  /// 状态色 → 浅底。
  static Color tintBg(Color fg) => fg.withValues(alpha: 0.14);

  /// 强调色的选中底。
  static Color get accentSoft => brass.withValues(alpha: 0.14);

  /// 顶栏/底栏那层半透明底（老代码里的名字）。
  static Color get barVeil => const Color(0xCCF6F6F9);

  /// 弹层/抽屉的底：玻璃上再垫一层实色，文字才不会糊。
  static Color get deepBg => const Color(0xFFFBFBFD);

  /// 卡片投影：极淡、大范围，只把卡从背景里「抬」起来一点点。
  static List<BoxShadow> get cardShadow => [
        BoxShadow(
          color: const Color(0xFF1B1D22).withValues(alpha: 0.05),
          blurRadius: 26,
          offset: const Offset(0, 10),
        ),
      ];
}

const s2 = 2.0;
const s4 = 4.0;
const s8 = 8.0;
const s12 = 12.0;
const s14 = 14.0;
const s10 = 10.0;
const s16 = 16.0;
const s20 = 20.0;
const s24 = 24.0;
const s32 = 32.0;

/// 圆角：控件 14、卡片 22、弹层 28。
const rControl = 14.0;
const rCard = 22.0;
const rPanel = 28.0;

/// 列表行最小高度。
const rowMin = 44.0;

/// 页面左右边距。
const pagePad = 16.0;

/// 玻璃模糊强度。
const glassBlur = 18.0;

/// 中文兜底字体：主字体留空 = 用系统字体（iOS/macOS 是 SF，Android 是 Roboto）。
const cjkFallback = <String>[
  'SF Pro Text',
  'PingFang SC',
  'Noto Sans CJK SC',
  'Noto Sans SC',
  'Source Han Sans SC',
  'Microsoft YaHei',
  'sans-serif',
];

/// 数字样式：等宽，避免跳动。
TextStyle get numStyle => TextStyle(
      fontFamily: 'monospace',
      fontFamilyFallback: const ['SF Mono', 'Menlo', 'Roboto Mono', 'sans-serif'],
      fontSize: 12,
      color: Tone.muted,
      letterSpacing: -0.2,
    );

// ---------------------------------------------------------------- 字阶

/// 28/600：留白处的大标题。
TextStyle tLargeTitle() => TextStyle(
      fontSize: 28,
      color: Tone.ink,
      fontWeight: FontWeight.w600,
      letterSpacing: -0.6,
      height: 1.2,
      fontFamilyFallback: cjkFallback,
    );

/// 20/600：区块大标题。
TextStyle tTitle2() => TextStyle(
      fontSize: 20,
      color: Tone.ink,
      fontWeight: FontWeight.w600,
      letterSpacing: -0.4,
      height: 1.25,
      fontFamilyFallback: cjkFallback,
    );

/// 17/600：页面标题。
TextStyle tTitle() => TextStyle(
      fontSize: 17,
      color: Tone.ink,
      fontWeight: FontWeight.w600,
      letterSpacing: -0.3,
      height: 1.3,
      fontFamilyFallback: cjkFallback,
    );

/// 14/600：卡片里的小标题。
TextStyle tTitle3() => TextStyle(
      fontSize: 14,
      color: Tone.ink,
      fontWeight: FontWeight.w600,
      letterSpacing: -0.2,
      height: 1.35,
      fontFamilyFallback: cjkFallback,
    );

/// 14/400：正文。
TextStyle tBody() => TextStyle(
      fontSize: 14,
      color: Tone.ink,
      height: 1.5,
      letterSpacing: -0.1,
      fontFamilyFallback: cjkFallback,
    );

/// 15/400：稍大的正文（对话）。
TextStyle tCallout() => TextStyle(
      fontSize: 15,
      color: Tone.ink,
      height: 1.55,
      letterSpacing: -0.15,
      fontFamilyFallback: cjkFallback,
    );

/// 12/400：次要信息。
TextStyle tLabel() => TextStyle(
      fontSize: 12,
      color: Tone.ink2,
      height: 1.4,
      fontFamilyFallback: cjkFallback,
    );

/// 11/400：最小字（时间、编号、徽章）。
TextStyle tMeta() => TextStyle(
      fontSize: 11,
      color: Tone.muted,
      height: 1.35,
      fontFamilyFallback: cjkFallback,
    );

/// 12/400：分组标题。
TextStyle tCaption() => TextStyle(
      fontSize: 12,
      color: Tone.muted,
      height: 1.35,
      fontFamilyFallback: cjkFallback,
    );

/// 状态色：只表示意思（好/警告/坏），不表示分类。
Color statusColor(String status) {
  switch (status) {
    case 'succeeded':
    case 'approved':
    case 'enabled':
    case 'idle':
    case 'completed':
    case '完成':
      return Tone.good;
    case 'running':
    case 'planning':
    case 'busy':
    case 'aggregating':
    case '执行中':
      return Tone.teal;
    case 'awaiting_approval':
    case 'blocked':
    case 'partial':
    case 'pending':
    case '等审批':
    case '待审批':
      return Tone.warn;
    case 'failed':
    case 'error':
    case 'timeout':
    case 'rejected':
    case 'cancelled':
    case 'offline':
    case 'disabled':
    case '失败':
      return Tone.danger;
    default:
      return Tone.muted;
  }
}

/// 整套 ThemeData。这是浅色单主题设计。
ThemeData buildTheme([Brightness brightness = Brightness.light]) {
  final base = ThemeData.light(useMaterial3: true);

  return base.copyWith(
    scaffoldBackgroundColor: Tone.bg,
    canvasColor: Tone.bg,
    splashFactory: NoSplash.splashFactory,
    highlightColor: Colors.transparent,
    hoverColor: Colors.transparent,
    colorScheme: base.colorScheme.copyWith(
      primary: Tone.brass,
      secondary: Tone.brass,
      surface: Colors.white,
      error: Tone.danger,
      onPrimary: Colors.white,
      onSurface: Tone.ink,
    ),
    dividerColor: Tone.hairline,
    pageTransitionsTheme: const PageTransitionsTheme(
      builders: {
        TargetPlatform.android: IosPageTransitionsBuilder(),
        TargetPlatform.iOS: IosPageTransitionsBuilder(),
        TargetPlatform.macOS: IosPageTransitionsBuilder(),
      },
    ),
    textTheme: base.textTheme
        .apply(bodyColor: Tone.ink, displayColor: Tone.ink)
        .apply(fontFamilyFallback: cjkFallback),
    appBarTheme: AppBarTheme(
      backgroundColor: Colors.transparent,
      surfaceTintColor: Colors.transparent,
      foregroundColor: Tone.ink,
      elevation: 0,
      scrolledUnderElevation: 0,
      centerTitle: true,
      titleTextStyle: TextStyle(
        fontSize: 17,
        color: Tone.ink,
        fontWeight: FontWeight.w600,
        letterSpacing: -0.3,
        fontFamilyFallback: cjkFallback,
      ),
      iconTheme: const IconThemeData(color: Tone.ink, size: 21),
      actionsIconTheme: const IconThemeData(color: Tone.ink, size: 21),
    ),
    tabBarTheme: TabBarThemeData(
      labelColor: Tone.ink,
      unselectedLabelColor: Tone.muted,
      indicatorColor: Tone.brass,
      indicatorSize: TabBarIndicatorSize.label,
      dividerColor: Colors.transparent,
      labelStyle: TextStyle(
        fontSize: 13,
        fontWeight: FontWeight.w600,
        fontFamilyFallback: cjkFallback,
      ),
      unselectedLabelStyle: TextStyle(
        fontSize: 13,
        fontFamilyFallback: cjkFallback,
      ),
    ),
    inputDecorationTheme: InputDecorationTheme(
      filled: true,
      fillColor: Colors.white.withValues(alpha: 0.6),
      hintStyle: TextStyle(fontSize: 14, color: Tone.muted),
      contentPadding: const EdgeInsets.symmetric(horizontal: s14, vertical: 13),
      border: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: BorderSide.none,
      ),
      enabledBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide: BorderSide(color: Colors.white.withValues(alpha: 0.9)),
      ),
      focusedBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(rControl),
        borderSide:
            BorderSide(color: Tone.brass.withValues(alpha: 0.6), width: 1.4),
      ),
    ),
    switchTheme: SwitchThemeData(
      thumbColor: WidgetStateProperty.all(Colors.white),
      trackColor: WidgetStateProperty.resolveWith(
        (states) => states.contains(WidgetState.selected)
            ? Tone.brass
            : const Color(0x33FFFFFF),
      ),
      trackOutlineColor: WidgetStateProperty.all(Colors.transparent),
      materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
    ),
    filledButtonTheme: FilledButtonThemeData(
      style: FilledButton.styleFrom(
        backgroundColor: Tone.brass,
        foregroundColor: Colors.white,
        disabledBackgroundColor: Colors.white.withValues(alpha: 0.5),
        disabledForegroundColor: Tone.muted,
        minimumSize: const Size.fromHeight(48),
        elevation: 0,
        shape: const StadiumBorder(),
        textStyle: TextStyle(
          fontSize: 15,
          fontWeight: FontWeight.w600,
          fontFamilyFallback: cjkFallback,
        ),
      ),
    ),
    textButtonTheme: TextButtonThemeData(
      style: TextButton.styleFrom(
        foregroundColor: Tone.brass,
        textStyle: TextStyle(fontSize: 14, fontFamilyFallback: cjkFallback),
      ),
    ),
    chipTheme: base.chipTheme.copyWith(
      backgroundColor: Colors.white.withValues(alpha: 0.55),
      selectedColor: Colors.white,
      side: BorderSide.none,
      shape: const StadiumBorder(),
      labelStyle: TextStyle(fontSize: 12, color: Tone.ink2),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
    ),
    dialogTheme: DialogThemeData(
      backgroundColor: const Color(0xFFFDFDFF),
      surfaceTintColor: Colors.transparent,
      elevation: 0,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(rPanel)),
      titleTextStyle: TextStyle(
        fontSize: 17,
        color: Tone.ink,
        fontWeight: FontWeight.w600,
        fontFamilyFallback: cjkFallback,
      ),
      contentTextStyle: TextStyle(
        fontSize: 13,
        color: Tone.ink2,
        height: 1.45,
        fontFamilyFallback: cjkFallback,
      ),
    ),
    bottomSheetTheme: BottomSheetThemeData(
      backgroundColor: const Color(0xFFFDFDFF),
      surfaceTintColor: Colors.transparent,
      modalBackgroundColor: const Color(0xFFFDFDFF),
      elevation: 0,
      showDragHandle: true,
      dragHandleColor: Tone.muted.withValues(alpha: 0.35),
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(rPanel)),
      ),
    ),
    snackBarTheme: SnackBarThemeData(
      backgroundColor: const Color(0xFF1B1D22),
      contentTextStyle: TextStyle(
        color: Colors.white,
        fontSize: 13,
        fontFamilyFallback: cjkFallback,
      ),
      behavior: SnackBarBehavior.floating,
      elevation: 0,
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14)),
    ),
    progressIndicatorTheme: const ProgressIndicatorThemeData(color: Tone.brass),
  );
}

/// 页面转场：淡入 + 轻微右滑（玻璃风格的压栈不需要整页横移）。
class IosPageTransitionsBuilder extends PageTransitionsBuilder {
  const IosPageTransitionsBuilder();

  @override
  Widget buildTransitions<T>(
    PageRoute<T> route,
    BuildContext context,
    Animation<double> animation,
    Animation<double> secondaryAnimation,
    Widget child,
  ) {
    final incoming = CurvedAnimation(
      parent: animation,
      curve: Curves.easeOutCubic,
      reverseCurve: Curves.easeInCubic,
    );
    return FadeTransition(
      opacity: incoming,
      child: SlideTransition(
        position: Tween<Offset>(
          begin: const Offset(0.06, 0),
          end: Offset.zero,
        ).animate(incoming),
        child: child,
      ),
    );
  }
}

/// 兼容旧名（原来指向右滑转场）。
class SlideRightTransitionsBuilder extends IosPageTransitionsBuilder {
  const SlideRightTransitionsBuilder();
}
