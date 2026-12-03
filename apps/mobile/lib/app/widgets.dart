/// 页面共用的小组件。页面里不许自己写 BoxDecoration 造卡片。
///
/// 动效规矩（改之前先读，都是刻意的）：
///   1. 按下的反馈在 pointer-down 就发生，不等抬起 —— 墨底上延迟一点就像卡了；
///   2. 只有「活着」的状态（running/planning/busy/aggregating）才呼吸，终态立刻定格：
///      「界面一直在动 = 还在等，停下来了 = 事情结束了」，这是状态本身的语言；
///   3. 回弹只给有动量的场景（列表入场、进度补齐），普通切换用 easeOut；
///   4. 触觉只给「决定了什么」的动作（批准、拒绝、提交），不是每个点击都给，
///      否则用户会把触觉当噪音屏蔽掉。
library;

import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart' show HapticFeedback;

import 'theme.dart';

/// 按压反馈：按下立刻缩到 0.97，抬起回弹。
///
/// 为什么不用 InkWell 的水波纹：墨底上那层灰涟漪会把「一条发丝线 + 一个色阶」
/// 的克制感弄脏，而且水波纹是「点完才扩散」，按下去的瞬间没有任何反馈。
class Pressable extends StatefulWidget {
  const Pressable({
    super.key,
    required this.child,
    this.onTap,
    this.onLongPress,
  });

  final Widget child;
  final VoidCallback? onTap;
  final VoidCallback? onLongPress;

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
    return GestureDetector(
      behavior: HitTestBehavior.opaque,
      onTapDown: (_) => _setDown(true),
      onTapUp: (_) => _setDown(false),
      onTapCancel: () => _setDown(false),
      onTap: widget.onTap,
      onLongPress: widget.onLongPress,
      child: AnimatedScale(
        scale: _down ? 0.97 : 1.0,
        duration: const Duration(milliseconds: 90),
        curve: Curves.easeOut,
        child: widget.child,
      ),
    );
  }
}

/// 分组标签：小号大写感 + 一条发丝线，用来切段落。
class Section extends StatelessWidget {
  const Section(this.title, {super.key, this.trailing});

  final String title;
  final Widget? trailing;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(bottom: s8, top: s20),
      child: Row(
        children: [
          Text(title, style: tMeta().copyWith(letterSpacing: 0.6)),
          const SizedBox(width: s8),
          const Expanded(child: Divider(height: 1, color: Tone.hairline)),
          if (trailing != null) ...[
            const SizedBox(width: s8),
            trailing!,
          ],
        ],
      ),
    );
  }
}

/// 卡片：只有一个色阶 + 发丝线，没有阴影。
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

  /// 给了就套一层 Hero：任务卡片点开时从原位展开，而不是整页硬跳。
  final Object? heroTag;

  /// 列表行形态：不铺底色、不圆角，只用一条底部发丝线分隔。
  /// 聊天类界面的列表都该这样（卡片一多就变成表格，层级反而丢了）。
  final bool flat;

  @override
  Widget build(BuildContext context) {
    final content = Padding(
      padding: padding ??
          (flat
              ? const EdgeInsets.symmetric(vertical: 12)
              : const EdgeInsets.all(s16)),
      child: child,
    );
    Widget card = Container(
      decoration: flat
          ? const BoxDecoration(
              border: Border(bottom: BorderSide(color: Tone.hairline)),
            )
          : BoxDecoration(
              color: Tone.surface,
              borderRadius: BorderRadius.circular(rCard),
              border: Border.all(color: Tone.hairline),
            ),
      child: content,
    );
    if (heroTag != null) {
      card = Hero(
        tag: heroTag!,
        // 两端尺寸差很大，飞行中用 Material 包住，避免文字中途丢样式
        flightShuttleBuilder: (context, animation, sec, toHero, fromHero) => Material(
          color: Tone.surface,
          child: FadeTransition(opacity: animation, child: card),
        ),
        child: card,
      );
    }
    if (flat) {
      // 平铺行之间不再额外留白：间距交给发丝线和行内 padding
      return Pressable(onTap: onTap, onLongPress: onLongPress, child: card);
    }
    return Padding(
      padding: const EdgeInsets.only(bottom: s8),
      child: Pressable(onTap: onTap, onLongPress: onLongPress, child: card),
    );
  }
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
          SizedBox(width: 88, child: Text(label, style: tMeta())),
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

/// 状态点：唯一允许出现的「活的」标记。
///
/// 活着的状态（running / planning / busy / aggregating）会呼吸：点从 6px 长到
/// 9px 并带一圈扩散光晕；进终态立刻定格成实心小点。这样「界面在动」本身就是信息，
/// 不用读文字也知道事情还在跑，停下来就是有结果了。
class StatusDot extends StatefulWidget {
  const StatusDot(this.status, {super.key, this.label});

  final String status;
  final String? label;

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
      // 定格在最亮那一帧：停在半透明上会像「还没加载完」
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
    final text = widget.label ?? widget.status;
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        SizedBox(
          width: 12,
          height: 12,
          child: AnimatedBuilder(
            animation: _breath,
            builder: (context, _) {
              final t = _breath.value;
              final size = _alive ? 6 + 3 * t : 6.0;
              final alpha = _alive ? 0.55 + 0.45 * t : 1.0;
              return Stack(
                alignment: Alignment.center,
                children: [
                  if (_alive)
                    // 光晕：随呼吸扩散并淡出，读起来是「有东西在往外走」
                    Container(
                      width: 6 + 6 * t,
                      height: 6 + 6 * t,
                      decoration: BoxDecoration(
                        shape: BoxShape.circle,
                        border: Border.all(
                          color: color.withValues(alpha: 0.32 * (1 - t)),
                        ),
                      ),
                    ),
                  Container(
                    width: size,
                    height: size,
                    decoration: BoxDecoration(
                      color: color.withValues(alpha: alpha),
                      shape: BoxShape.circle,
                    ),
                  ),
                ],
              );
            },
          ),
        ),
        const SizedBox(width: 6),
        AnimatedSwitcher(
          duration: const Duration(milliseconds: 200),
          transitionBuilder: (child, animation) => FadeTransition(
            opacity: animation,
            child: SlideTransition(
              position: Tween<Offset>(
                begin: const Offset(0, 0.25),
                end: Offset.zero,
              ).animate(animation),
              child: child,
            ),
          ),
          child: Text(
            text,
            key: ValueKey(text),
            style: tMeta().copyWith(color: color),
          ),
        ),
      ],
    );
  }
}

/// 小标签：安静，不加底色胶囊。
class TinyTag extends StatelessWidget {
  const TinyTag(this.text, {super.key, this.color});

  final String text;
  final Color? color;

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
      decoration: BoxDecoration(
        border: Border.all(color: Tone.hairline),
        borderRadius: BorderRadius.circular(4),
      ),
      child: Text(text, style: tMeta().copyWith(color: color ?? Tone.muted)),
    );
  }
}

/// 空状态：说清楚「为什么是空的」，不是一句「暂无数据」。
class EmptyState extends StatelessWidget {
  const EmptyState(this.text, {super.key, this.hint});

  final String text;
  final String? hint;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: s32, horizontal: s8),
      child: Column(
        children: [
          Text(text, style: tLabel(), textAlign: TextAlign.center),
          if (hint != null) ...[
            const SizedBox(height: s4),
            Text(hint!, style: tMeta(), textAlign: TextAlign.center),
          ],
        ],
      ),
    );
  }
}

/// 错误块：把接口错误原文摆出来，方便照着修（不吞成「加载失败」）。
class ErrBox extends StatelessWidget {
  const ErrBox(this.message, {super.key, this.onRetry});

  final String message;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) {
    return Container(
      margin: const EdgeInsets.only(bottom: s8),
      padding: const EdgeInsets.all(s12),
      decoration: BoxDecoration(
        color: Tone.surface,
        borderRadius: BorderRadius.circular(rControl),
        border: Border.all(color: Tone.danger.withValues(alpha: 0.5)),
      ),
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
                foregroundColor: Tone.brass,
                textStyle: const TextStyle(fontSize: 13),
              ),
              child: const Text('重试'),
            ),
        ],
      ),
    );
  }
}

/// 主按钮：一屏最多一个。
///
/// 按下给一次触觉（selectionClick）：批准/提交这类「决定了什么」的动作，
/// 手上得有回应；小操作不该有，否则触觉会变成噪音。
class PrimaryButton extends StatelessWidget {
  const PrimaryButton(this.label, {super.key, this.onPressed, this.busy = false});

  final String label;
  final VoidCallback? onPressed;
  final bool busy;

  @override
  Widget build(BuildContext context) {
    final enabled = !busy && onPressed != null;
    return SizedBox(
      height: 44,
      child: FilledButton(
        onPressed: enabled
            ? () {
                HapticFeedback.selectionClick();
                onPressed!();
              }
            : null,
        style: FilledButton.styleFrom(
          backgroundColor: Tone.brass,
          foregroundColor: const Color(0xFF141414),
          disabledBackgroundColor: Tone.surfaceHigh,
          disabledForegroundColor: Tone.muted,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(rControl),
          ),
          textStyle: const TextStyle(fontSize: 15, fontWeight: FontWeight.w500),
        ),
        child: busy
            ? const SizedBox(
                width: 16,
                height: 16,
                child: CircularProgressIndicator(
                  strokeWidth: 2,
                  color: Tone.muted,
                ),
              )
            : Text(label),
      ),
    );
  }
}

/// 次按钮：描边，不抢颜色。
class GhostButton extends StatelessWidget {
  const GhostButton(this.label, {super.key, this.onPressed, this.danger = false});

  final String label;
  final VoidCallback? onPressed;
  final bool danger;

  @override
  Widget build(BuildContext context) {
    final color = danger ? Tone.danger : Tone.ink2;
    return SizedBox(
      height: 40,
      child: OutlinedButton(
        onPressed: onPressed == null
            ? null
            : () {
                HapticFeedback.selectionClick();
                onPressed!();
              },
        style: OutlinedButton.styleFrom(
          foregroundColor: color,
          side: BorderSide(color: color.withValues(alpha: 0.4)),
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(rControl),
          ),
          textStyle: const TextStyle(fontSize: 14),
          padding: const EdgeInsets.symmetric(horizontal: s16),
        ),
        child: Text(label),
      ),
    );
  }
}

/// 列表入场：首次加载时错峰淡入上移。
///
/// 每个 item 的 key 绑在内容 id 上，滚动回来不重播 —— 否则每次滑到都闪一下。
class StaggeredFadeIn extends StatelessWidget {
  const StaggeredFadeIn({super.key, required this.index, required this.child});

  final int index;
  final Widget child;

  @override
  Widget build(BuildContext context) {
    // 错峰上限 8 项：第 20 项还要等 0.5 秒才出现，读起来就是卡
    final delay = Duration(milliseconds: 160 + (index.clamp(0, 8) * 26));
    return TweenAnimationBuilder<double>(
      tween: Tween<double>(begin: 0, end: 1),
      duration: delay,
      curve: Curves.easeOutCubic,
      builder: (context, value, inner) => Opacity(
        opacity: value,
        child: Transform.translate(
          offset: Offset(0, (1 - value) * 10),
          child: inner,
        ),
      ),
      child: child,
    );
  }
}

/// 时间显示：今天 `21:04`、昨天 `昨天`、更早 `12-01`。
/// 只给钟点会让「连续三天同一时刻」看起来像没排序 —— 这是真被误读过一次。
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

/// 千分位：数字给单位、带分隔符，比 1832058 好读。
String thousands(int value) {
  final text = value.abs().toString();
  final buffer = StringBuffer(value < 0 ? '-' : '');
  for (var i = 0; i < text.length; i++) {
    if (i > 0 && (text.length - i) % 3 == 0) buffer.write(',');
    buffer.write(text[i]);
  }
  return buffer.toString();
}
