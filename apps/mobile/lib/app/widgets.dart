/// 组件层：浅色磨砂玻璃。
///
/// 页面里不许自己写 BoxDecoration 造卡片/胶囊，只准用这里的零件：
///   `GlowBackground`（画布 + 三团光晕）、`GlassCard`（玻璃卡）、`IosPage`（整页）
///   `PageHeader`（居中标题 + 副标题 + 左右动作）
///   `ListGroup` + `ListRow`（卡内列表）、`Section`（区块标题）
///   `IconChip`（彩色圆角图标块）、`TintedPill`（浅底深字状态胶囊）
///   `FilterChips`（筛选）、`PrimaryButton` / `GhostButton`（蓝胶囊 / 白玻璃胶囊）
///   `StatusDot`、`TinyTag`、`EmptyState`、`ErrBox`、`Spinner`
///
/// 动效：
///   1. 按下在 pointer-down 就有反馈（压一层浅灰 + 轻微缩小）；
///   2. 只有「活着」的状态（running/planning/busy/aggregating）呼吸，终态定格；
///   3. 触觉只给「决定了什么」的动作。
library;

import 'dart:ui' show ImageFilter;

import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart' show HapticFeedback;

import 'theme.dart';

// ---------------------------------------------------------------- 画布

/// 画布：冷白底 + 三团低饱和光晕（粉、薄荷、蓝）。
///
/// 光晕只做气氛，不承载信息；卡片靠模糊吃掉它，才有「玻璃」感。
class GlowBackground extends StatelessWidget {
  const GlowBackground({super.key, required this.child});

  final Widget child;

  @override
  Widget build(BuildContext context) {
    return Stack(
      children: [
        const Positioned.fill(child: ColoredBox(color: Tone.bg)),
        const Positioned(top: -140, left: -90, child: _Glow(Tone.glowPink, 340)),
        const Positioned(
            bottom: -160, right: -110, child: _Glow(Tone.glowMint, 330)),
        const Positioned(
            top: 150, right: -130, child: _Glow(Tone.glowBlue, 300)),
        Positioned.fill(child: child),
      ],
    );
  }
}

class _Glow extends StatelessWidget {
  const _Glow(this.color, this.size);

  final Color color;
  final double size;

  @override
  Widget build(BuildContext context) {
    return Container(
      width: size,
      height: size,
      decoration: BoxDecoration(
        shape: BoxShape.circle,
        gradient: RadialGradient(
          colors: [
            color.withValues(alpha: 0.55),
            color.withValues(alpha: 0),
          ],
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------- 交互

/// 按压反馈：按下立刻压一层浅灰 + 缩到 0.985，抬起回弹。
class Pressable extends StatefulWidget {
  const Pressable({
    super.key,
    required this.child,
    this.onTap,
    this.onLongPress,
    this.flash = true,
    this.shrink = true,
    this.radius = 0,
  });

  final Widget child;
  final VoidCallback? onTap;
  final VoidCallback? onLongPress;
  final bool flash;
  final bool shrink;
  final double radius;

  @override
  State<Pressable> createState() => _PressableState();
}

class _PressableState extends State<Pressable> {
  bool _down = false;

  void _setDown(bool value) {
    if (widget.onTap == null && widget.onLongPress == null) return;
    if (_down == value) return;
    setState(() => _down = value);
  }

  @override
  Widget build(BuildContext context) {
    Widget child = widget.child;
    if (widget.flash) {
      child = Stack(
        children: [
          child,
          Positioned.fill(
            child: IgnorePointer(
              child: AnimatedOpacity(
                opacity: _down ? 1 : 0,
                duration: const Duration(milliseconds: 120),
                curve: Curves.easeOut,
                child: DecoratedBox(
                  decoration: BoxDecoration(
                    color: Tone.ink.withValues(alpha: 0.05),
                    borderRadius: BorderRadius.circular(widget.radius),
                  ),
                ),
              ),
            ),
          ),
        ],
      );
    }
    if (widget.shrink) {
      child = AnimatedScale(
        scale: _down ? 0.985 : 1.0,
        duration: const Duration(milliseconds: 110),
        curve: Curves.easeOut,
        child: child,
      );
    }
    return GestureDetector(
      behavior: HitTestBehavior.opaque,
      onTapDown: (_) => _setDown(true),
      onTapUp: (_) => _setDown(false),
      onTapCancel: () => _setDown(false),
      onTap: widget.onTap,
      onLongPress: widget.onLongPress,
      child: child,
    );
  }
}

/// 右箭头：浅灰细折线。
class Chevron extends StatelessWidget {
  const Chevron({super.key, this.color, this.size = 16});

  final Color? color;
  final double size;

  @override
  Widget build(BuildContext context) {
    return Icon(
      Icons.chevron_right,
      size: size,
      color: color ?? Tone.muted.withValues(alpha: 0.75),
    );
  }
}

// ---------------------------------------------------------------- 玻璃卡

/// 玻璃卡：半透明白 + 1px 白描边 + 背后模糊 + 极淡投影。
class GlassCard extends StatelessWidget {
  const GlassCard({
    super.key,
    required this.child,
    this.padding = const EdgeInsets.all(s14),
    this.radius = rCard,
    this.margin,
    this.tint,
    this.blur = glassBlur,
    this.shadow = true,
    this.onTap,
    this.onLongPress,
  });

  final Widget child;
  final EdgeInsets padding;
  final double radius;
  final EdgeInsets? margin;
  final Color? tint;
  final double blur;
  final bool shadow;
  final VoidCallback? onTap;
  final VoidCallback? onLongPress;

  @override
  Widget build(BuildContext context) {
    final r = BorderRadius.circular(radius);
    Widget card = Container(
      decoration: BoxDecoration(
        borderRadius: r,
        boxShadow: shadow ? Tone.cardShadow : null,
      ),
      child: ClipRRect(
        borderRadius: r,
        child: BackdropFilter(
          filter: ImageFilter.blur(sigmaX: blur, sigmaY: blur),
          child: DecoratedBox(
            decoration: BoxDecoration(
              color: tint ?? Colors.white.withValues(alpha: 0.62),
              borderRadius: r,
              border: Border.all(
                color: Colors.white.withValues(alpha: 0.9),
                width: 1,
              ),
            ),
            child: Padding(padding: padding, child: child),
          ),
        ),
      ),
    );
    if (onTap != null || onLongPress != null) {
      card = Pressable(
        onTap: onTap,
        onLongPress: onLongPress,
        radius: radius,
        shrink: false,
        child: card,
      );
    }
    if (margin != null) {
      return Padding(padding: margin!, child: card);
    }
    return card;
  }
}

// ---------------------------------------------------------------- 页面骨架

/// 头部右上角的小圆按钮（页面直接放进 `actions`）。
class HeaderAction extends StatelessWidget {
  const HeaderAction({super.key, required this.icon, this.onTap});

  final IconData icon;
  final VoidCallback? onTap;

  @override
  Widget build(BuildContext context) {
    return Pressable(
      onTap: onTap,
      radius: 999,
      child: Container(
        width: 34,
        height: 34,
        decoration: BoxDecoration(
          shape: BoxShape.circle,
          color: Colors.white.withValues(alpha: 0.6),
          border: Border.all(color: Colors.white.withValues(alpha: 0.9)),
        ),
        child: Icon(icon, size: 19, color: Tone.ink),
      ),
    );
  }
}

/// 页面头部：居中标题 + 副标题，左返回、右动作。
class PageHeader extends StatelessWidget {
  const PageHeader({
    super.key,
    required this.title,
    this.subtitle,
    this.onBack,
    this.action,
  });

  final String title;
  final String? subtitle;
  final VoidCallback? onBack;
  final Widget? action;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(s12, s2, s12, 6),
      child: SizedBox(
        height: 54,
        child: Stack(
          alignment: Alignment.center,
          children: [
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 52),
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Text(title, style: tTitle(), maxLines: 1),
                  const SizedBox(height: 1),
                  Text(
                    subtitle ?? '',
                    style: tMeta(),
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                  ),
                ],
              ),
            ),
            if (onBack != null)
              Align(
                alignment: Alignment.centerLeft,
                child: HeaderAction(
                    icon: Icons.chevron_left,
                    onTap: () => Navigator.of(context).maybePop()),
              ),
            if (action != null) Align(alignment: Alignment.centerRight, child: action!),
          ],
        ),
      ),
    );
  }
}

/// 一整页：光晕画布 + 头部 + 可下拉刷新的内容。
class IosPage extends StatelessWidget {
  const IosPage({
    super.key,
    required this.title,
    this.subtitle,
    this.actions = const [],
    this.children = const [],
    this.onRefresh,
    this.padding = const EdgeInsets.fromLTRB(pagePad, 0, pagePad, 120),
    this.showBack = true,
    this.appBar,
  });

  final String title;
  final String? subtitle;
  final List<Widget> actions;
  final List<Widget> children;
  final Future<void> Function()? onRefresh;
  final EdgeInsets padding;
  final bool showBack;
  final PreferredSizeWidget? appBar;

  @override
  Widget build(BuildContext context) {
    Widget list = ListView(padding: padding, children: children);
    if (onRefresh != null) {
      list = RefreshIndicator(
        onRefresh: onRefresh!,
        color: Tone.brass,
        child: list,
      );
    }
    return Scaffold(
      appBar: appBar,
      extendBodyBehindAppBar: appBar != null,
      body: GlowBackground(
        child: SafeArea(
          bottom: false,
          child: Column(
            children: [
              PageHeader(
                title: title,
                subtitle: subtitle,
                action: actions.isEmpty
                    ? null
                    : Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          for (var i = 0; i < actions.length; i++) ...[
                            if (i > 0) const SizedBox(width: 6),
                            actions[i],
                          ],
                        ],
                      ),
              ),
              Expanded(child: list),
            ],
          ),
        ),
      ),
    );
  }
}

/// 区块标题：小标题 + 右侧动作（「查看全部 ›」）。
class Section extends StatelessWidget {
  const Section(this.title, {super.key, this.trailing, this.footer, this.padding});

  final String title;
  final Widget? trailing;
  final String? footer;
  final EdgeInsets? padding;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: padding ?? const EdgeInsets.fromLTRB(4, s20, 4, s10),
      child: Row(
        children: [
          Expanded(child: Text(title, style: tTitle3())),
          if (trailing != null) trailing!,
        ],
      ),
    );
  }
}

/// 区块尾注。
class SectionFooter extends StatelessWidget {
  const SectionFooter(this.text, {super.key, this.color});

  final String text;
  final Color? color;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(4, s8, 4, 0),
      child: Text(text, style: tCaption().copyWith(color: color ?? Tone.muted)),
    );
  }
}

// ---------------------------------------------------------------- 列表

/// 卡内列表：一张玻璃卡把若干行包住，行之间是内缩的发丝线。
class ListGroup extends StatelessWidget {
  const ListGroup({
    super.key,
    required this.children,
    this.header,
    this.footer,
    this.dividerIndent = 14,
    this.padding = const EdgeInsets.symmetric(vertical: 4),
  });

  final List<Widget> children;
  final String? header;
  final String? footer;
  final double dividerIndent;
  final EdgeInsets padding;

  @override
  Widget build(BuildContext context) {
    final rows = <Widget>[];
    for (var i = 0; i < children.length; i++) {
      rows.add(children[i]);
      if (i != children.length - 1) {
        rows.add(
          Padding(
            padding: EdgeInsets.only(left: dividerIndent),
            child: const Divider(height: 1, thickness: 1, color: Tone.hairline),
          ),
        );
      }
    }
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (header != null) Section(header!),
        GlassCard(
          padding: padding,
          child: Column(children: rows),
        ),
        if (footer != null) SectionFooter(footer!),
      ],
    );
  }
}

/// 列表行：左图标块 + 标题/副标题 + 右侧值/胶囊/箭头。
class ListRow extends StatelessWidget {
  const ListRow({
    super.key,
    required this.title,
    this.subtitle,
    this.leading,
    this.trailing,
    this.onTap,
    this.showChevron = false,
    this.titleColor,
    this.dense = false,
  });

  final String title;
  final String? subtitle;
  final Widget? leading;
  final Widget? trailing;
  final VoidCallback? onTap;
  final bool showChevron;
  final Color? titleColor;
  final bool dense;

  @override
  Widget build(BuildContext context) {
    return Pressable(
      onTap: onTap,
      flash: onTap != null,
      shrink: false,
      radius: rControl,
      child: ConstrainedBox(
        constraints: BoxConstraints(minHeight: dense ? 40 : 46),
        child: Padding(
          padding: EdgeInsets.symmetric(
            horizontal: s14,
            vertical: dense ? 8 : 10,
          ),
          child: Row(
            children: [
              if (leading != null) ...[
                leading!,
                const SizedBox(width: s12),
              ],
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    Text(
                      title,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: tTitle3().copyWith(
                        fontSize: dense ? 13 : 14,
                        fontWeight: FontWeight.w600,
                        color: titleColor ?? Tone.ink,
                      ),
                    ),
                    if (subtitle != null && subtitle!.isNotEmpty) ...[
                      const SizedBox(height: 2),
                      Text(
                        subtitle!,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: tMeta(),
                      ),
                    ],
                  ],
                ),
              ),
              if (trailing != null) ...[
                const SizedBox(width: s8),
                trailing!,
              ],
              if (showChevron) ...[
                const SizedBox(width: 2),
                const Chevron(),
              ],
            ],
          ),
        ),
      ),
    );
  }
}

/// 卡片（老调用点用这个名）：就是玻璃卡。
class CardBox extends StatelessWidget {
  const CardBox({
    super.key,
    required this.child,
    this.onTap,
    this.onLongPress,
    this.padding,
    this.heroTag,
    this.flat = false,
  });

  final Widget child;
  final VoidCallback? onTap;
  final VoidCallback? onLongPress;
  final EdgeInsets? padding;
  final Object? heroTag;
  final bool flat;

  @override
  Widget build(BuildContext context) {
    Widget card = GlassCard(
      padding: padding ??
          (flat
              ? const EdgeInsets.symmetric(horizontal: s14, vertical: 10)
              : const EdgeInsets.all(s14)),
      onTap: onTap,
      onLongPress: onLongPress,
      child: child,
    );
    if (heroTag != null) {
      card = Hero(
        tag: heroTag!,
        flightShuttleBuilder: (context, animation, sec, toHero, fromHero) =>
            Material(
          color: Colors.transparent,
          child: FadeTransition(opacity: animation, child: card),
        ),
        child: card,
      );
    }
    return Padding(
      padding: EdgeInsets.only(bottom: flat ? 0 : s10),
      child: card,
    );
  }
}

// ---------------------------------------------------------------- 小零件

/// 彩色圆角图标块：浅底 + 同色图标。
class IconChip extends StatelessWidget {
  const IconChip(this.icon, {super.key, this.color, this.size = 32, this.iconSize});

  final IconData icon;
  final Color? color;
  final double size;
  final double? iconSize;

  @override
  Widget build(BuildContext context) {
    final tint = color ?? Tone.brass;
    return Container(
      width: size,
      height: size,
      decoration: BoxDecoration(
        color: Tone.tintBg(tint),
        borderRadius: BorderRadius.circular(size * 0.34),
      ),
      child: Icon(icon, size: iconSize ?? size * 0.5, color: tint),
    );
  }
}

/// 兼容旧名：设置页那种彩色方块，现在统一成 IconChip。
class SquircleIcon extends StatelessWidget {
  const SquircleIcon(this.icon, {super.key, this.color, this.size = 32});

  final IconData icon;
  final Color? color;
  final double size;

  static const blue = Tone.brass;
  static const green = Tone.good;
  static const orange = Tone.warn;
  static const red = Tone.danger;
  static const purple = Color(0xFF7C68C9);
  static const teal = Tone.teal;
  static const indigo = Color(0xFF5D6BC4);
  static const pink = Color(0xFFC4679B);
  static const gray = Tone.muted;
  static const yellow = Color(0xFFC9A227);

  @override
  Widget build(BuildContext context) =>
      IconChip(icon, color: color ?? blue, size: size);
}

/// 状态胶囊：浅底 + 深字。
class TintedPill extends StatelessWidget {
  const TintedPill(
    this.text, {
    super.key,
    this.color,
    this.icon,
    this.filled = true,
  });

  final String text;
  final Color? color;
  final IconData? icon;
  final bool filled;

  @override
  Widget build(BuildContext context) {
    final fg = color ?? Tone.ink2;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 3),
      decoration: BoxDecoration(
        color: filled ? Tone.tintBg(fg) : Colors.white.withValues(alpha: 0.7),
        borderRadius: BorderRadius.circular(6),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          if (icon != null) ...[
            Icon(icon, size: 10, color: fg),
            const SizedBox(width: 3),
          ],
          Text(
            text,
            style: tMeta().copyWith(
              color: fg,
              fontWeight: FontWeight.w500,
              height: 1.2,
            ),
          ),
        ],
      ),
    );
  }
}

/// 兼容旧名。
class TinyTag extends StatelessWidget {
  const TinyTag(this.text, {super.key, this.color, this.filled = true});

  final String text;
  final Color? color;
  final bool filled;

  @override
  Widget build(BuildContext context) =>
      TintedPill(text, color: color, filled: filled);
}

/// 两列信息行（左标签，右值）。
class KV extends StatelessWidget {
  const KV(this.label, this.value, {super.key, this.valueColor});

  final String label;
  final String value;
  final Color? valueColor;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(width: 76, child: Text(label, style: tMeta())),
          Expanded(
            child: Text(
              value,
              style: tLabel().copyWith(color: valueColor ?? Tone.ink2),
            ),
          ),
        ],
      ),
    );
  }
}

/// 状态点：活着的状态会呼吸，终态定格。
class StatusDot extends StatefulWidget {
  const StatusDot(this.status, {super.key, this.label, this.size = 7});

  final String status;
  final String? label;
  final double size;

  @override
  State<StatusDot> createState() => _StatusDotState();
}

class _StatusDotState extends State<StatusDot>
    with SingleTickerProviderStateMixin {
  static const _aliveStatuses = {'running', 'planning', 'busy', 'aggregating'};

  late final AnimationController _breath = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 1600),
  );

  bool get _alive => _aliveStatuses.contains(widget.status);

  @override
  void initState() {
    super.initState();
    if (_alive) _breath.repeat(reverse: true);
  }

  @override
  void didUpdateWidget(covariant StatusDot oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (_alive && !_breath.isAnimating) {
      _breath.repeat(reverse: true);
    } else if (!_alive && _breath.isAnimating) {
      _breath.stop();
      _breath.value = 1;
    }
  }

  @override
  void dispose() {
    _breath.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final color = statusColor(widget.status);
    final text = widget.label ?? '';
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        SizedBox(
          width: widget.size + 4,
          height: widget.size + 4,
          child: AnimatedBuilder(
            animation: _breath,
            builder: (context, _) {
              final t = _breath.value;
              final size = _alive ? widget.size - 1 + 2 * t : widget.size;
              return Stack(
                alignment: Alignment.center,
                children: [
                  if (_alive)
                    Container(
                      width: widget.size + 2 + 5 * t,
                      height: widget.size + 2 + 5 * t,
                      decoration: BoxDecoration(
                        shape: BoxShape.circle,
                        color: color.withValues(alpha: 0.16 * (1 - t)),
                      ),
                    ),
                  Container(
                    width: size,
                    height: size,
                    decoration: BoxDecoration(
                      color: color
                          .withValues(alpha: _alive ? 0.7 + 0.3 * t : 1),
                      shape: BoxShape.circle,
                    ),
                  ),
                ],
              );
            },
          ),
        ),
        if (text.isNotEmpty) ...[
          const SizedBox(width: 5),
          Text(
            text,
            style: tMeta().copyWith(color: color, fontWeight: FontWeight.w500),
          ),
        ],
      ],
    );
  }
}

/// 转圈。
class Spinner extends StatelessWidget {
  const Spinner({super.key, this.size = 18});

  final double size;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      width: size,
      height: size,
      child: const CircularProgressIndicator(strokeWidth: 2, color: Tone.brass),
    );
  }
}

/// 空状态。
class EmptyState extends StatelessWidget {
  const EmptyState(this.text, {super.key, this.hint, this.icon});

  final String text;
  final String? hint;
  final IconData? icon;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 40, horizontal: s16),
      child: Column(
        children: [
          if (icon != null) ...[
            IconChip(icon!, color: Tone.muted, size: 46),
            const SizedBox(height: s14),
          ],
          Text(
            text,
            style: tTitle3().copyWith(fontSize: 15),
            textAlign: TextAlign.center,
          ),
          if (hint != null) ...[
            const SizedBox(height: 6),
            Text(hint!, style: tLabel(), textAlign: TextAlign.center),
          ],
        ],
      ),
    );
  }
}

/// 错误块：把接口错误原文摆出来，方便照着修。
class ErrBox extends StatelessWidget {
  const ErrBox(this.message, {super.key, this.onRetry});

  final String message;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    return GlassCard(
      margin: const EdgeInsets.only(bottom: s12),
      tint: Tone.danger.withValues(alpha: 0.1),
      padding: const EdgeInsets.all(s12),
      radius: rControl + 2,
      shadow: false,
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Icon(Icons.error_outline, size: 16, color: Tone.danger),
          const SizedBox(width: s8),
          Expanded(
            child: Text(message, style: tLabel().copyWith(color: Tone.ink)),
          ),
          if (onRetry != null)
            TextButton(
              onPressed: onRetry,
              style: TextButton.styleFrom(
                minimumSize: Size.zero,
                padding: const EdgeInsets.symmetric(horizontal: s8),
                foregroundColor: Tone.danger,
                textStyle: const TextStyle(fontSize: 12),
              ),
              child: const Text('重试'),
            ),
        ],
      ),
    );
  }
}

// ---------------------------------------------------------------- 按钮

/// 主按钮：蓝色胶囊，白字。一屏最多一个。
class PrimaryButton extends StatelessWidget {
  const PrimaryButton(
    this.label, {
    super.key,
    this.onPressed,
    this.busy = false,
    this.icon,
  });

  final String label;
  final VoidCallback? onPressed;
  final bool busy;
  final IconData? icon;

  @override
  Widget build(BuildContext context) {
    final enabled = !busy && onPressed != null;
    return SizedBox(
      height: 48,
      child: FilledButton(
        onPressed: enabled
            ? () {
                HapticFeedback.selectionClick();
                onPressed!();
              }
            : null,
        child: busy
            ? const SizedBox(
                width: 18,
                height: 18,
                child: CircularProgressIndicator(
                  strokeWidth: 2,
                  color: Colors.white,
                ),
              )
            : Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  if (icon != null) ...[
                    Icon(icon, size: 17),
                    const SizedBox(width: 6),
                  ],
                  Text(label),
                ],
              ),
      ),
    );
  }
}

/// 次按钮：白玻璃胶囊 + 深色字（危险红字）。
class GhostButton extends StatelessWidget {
  const GhostButton(this.label, {super.key, this.onPressed, this.danger = false});

  final String label;
  final VoidCallback? onPressed;
  final bool danger;

  @override
  Widget build(BuildContext context) {
    final color = danger ? Tone.danger : Tone.ink;
    return SizedBox(
      height: 46,
      child: Pressable(
        onTap: onPressed == null
            ? null
            : () {
                HapticFeedback.selectionClick();
                onPressed!();
              },
        radius: 999,
        child: Container(
          alignment: Alignment.center,
          padding: const EdgeInsets.symmetric(horizontal: s16),
          decoration: BoxDecoration(
            color:
                Colors.white.withValues(alpha: onPressed == null ? 0.4 : 0.72),
            borderRadius: BorderRadius.circular(999),
            border: Border.all(color: Colors.white, width: 1),
          ),
          child: Text(
            label,
            style: tLabel().copyWith(
              fontSize: 14,
              fontWeight: FontWeight.w500,
              color: onPressed == null ? Tone.muted : color,
            ),
          ),
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------- 筛选

/// 筛选胶囊行：`全部 / 待审批 / 执行中 / 完成`。
class FilterChips extends StatelessWidget {
  const FilterChips({
    super.key,
    required this.labels,
    required this.index,
    required this.onChanged,
  });

  final List<String> labels;
  final int index;
  final ValueChanged<int> onChanged;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      height: 34,
      child: ListView.separated(
        scrollDirection: Axis.horizontal,
        itemCount: labels.length,
        separatorBuilder: (_, __) => const SizedBox(width: 6),
        itemBuilder: (context, i) {
          final active = i == index;
          return Pressable(
            onTap: () {
              if (active) return;
              HapticFeedback.selectionClick();
              onChanged(i);
            },
            flash: false,
            child: AnimatedContainer(
              duration: const Duration(milliseconds: 180),
              alignment: Alignment.center,
              padding: const EdgeInsets.symmetric(horizontal: 13),
              decoration: BoxDecoration(
                color: active ? Colors.white : Colors.white.withValues(alpha: 0.45),
                borderRadius: BorderRadius.circular(999),
                border: Border.all(
                  color:
                      active ? Colors.white : Colors.white.withValues(alpha: 0.7),
                  width: 1,
                ),
              ),
              child: Text(
                labels[i],
                style: tMeta().copyWith(
                  fontSize: 12,
                  fontWeight: active ? FontWeight.w600 : FontWeight.w500,
                  color: active ? Tone.brass : Tone.ink2,
                ),
              ),
            ),
          );
        },
      ),
    );
  }
}

/// 兼容旧名（原来是 iOS 分段控件，现在是筛选胶囊）。
class Segmented extends StatelessWidget {
  const Segmented({
    super.key,
    required this.labels,
    required this.index,
    required this.onChanged,
  });

  final List<String> labels;
  final int index;
  final ValueChanged<int> onChanged;

  @override
  Widget build(BuildContext context) =>
      FilterChips(labels: labels, index: index, onChanged: onChanged);
}

// ---------------------------------------------------------------- 动效/工具

/// 列表入场：首次加载时错峰淡入上移。
class StaggeredFadeIn extends StatelessWidget {
  const StaggeredFadeIn({super.key, required this.index, required this.child});

  final int index;
  final Widget child;

  @override
  Widget build(BuildContext context) {
    final delay = Duration(milliseconds: 140 + (index.clamp(0, 8) * 24));
    return TweenAnimationBuilder<double>(
      tween: Tween<double>(begin: 0, end: 1),
      duration: delay,
      curve: Curves.easeOutCubic,
      builder: (context, value, inner) => Opacity(
        opacity: value,
        child: Transform.translate(
          offset: Offset(0, (1 - value) * 8),
          child: inner,
        ),
      ),
      child: child,
    );
  }
}

/// 底部弹层：圆角 28、顶部小把手、底部安全区。
Future<T?> showIosSheet<T>(
  BuildContext context, {
  required WidgetBuilder builder,
}) {
  return showModalBottomSheet<T>(
    context: context,
    backgroundColor: const Color(0xFFFDFDFF),
    barrierColor: const Color(0xFF1B1D22).withValues(alpha: 0.24),
    isScrollControlled: true,
    shape: const RoundedRectangleBorder(
      borderRadius: BorderRadius.vertical(top: Radius.circular(rPanel)),
    ),
    builder: (sheetContext) => SafeArea(
      top: false,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          const SizedBox(height: 8),
          Container(
            width: 36,
            height: 5,
            decoration: BoxDecoration(
              color: Tone.muted.withValues(alpha: 0.3),
              borderRadius: BorderRadius.circular(3),
            ),
          ),
          const SizedBox(height: 6),
          builder(sheetContext),
        ],
      ),
    ),
  );
}

/// 弹层里的一行。
class SheetAction extends StatelessWidget {
  const SheetAction(
    this.icon,
    this.label, {
    super.key,
    required this.value,
    required this.sheetContext,
    this.danger = false,
  });

  final IconData icon;
  final String label;
  final String value;
  final BuildContext sheetContext;
  final bool danger;

  @override
  Widget build(BuildContext context) {
    return Pressable(
      onTap: () => Navigator.of(sheetContext).pop(value),
      flash: true,
      shrink: false,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: s20, vertical: 15),
        child: Row(
          children: [
            Icon(icon, size: 20, color: danger ? Tone.danger : Tone.ink2),
            const SizedBox(width: s12),
            Text(
              label,
              style: tCallout().copyWith(
                color: danger ? Tone.danger : Tone.ink,
              ),
            ),
          ],
        ),
      ),
    );
  }
}

/// 时间显示：今天 `21:04`、昨天 `昨天`、更早 `12-01`。
String shortTime(DateTime? time) {
  if (time == null) return '';
  final now = DateTime.now();
  final today = DateTime(now.year, now.month, now.day);
  final day = DateTime(time.year, time.month, time.day);
  final diff = today.difference(day).inDays;
  String two(int value) => value.toString().padLeft(2, '0');
  if (diff == 0) return '${two(time.hour)}:${two(time.minute)}';
  if (diff == 1) return '昨天';
  return '${two(time.month)}-${two(time.day)}';
}

/// 把服务端的 ISO 时间格式化成上面那种短格式。
String shortIso(Object? raw) {
  if (raw is! String || raw.isEmpty) return '';
  return shortTime(DateTime.tryParse(raw)?.toLocal());
}

/// 千分位。
String thousands(int value) {
  final text = value.abs().toString();
  final buffer = StringBuffer(value < 0 ? '-' : '');
  for (var i = 0; i < text.length; i++) {
    if (i > 0 && (text.length - i) % 3 == 0) buffer.write(',');
    buffer.write(text[i]);
  }
  return buffer.toString();
}
