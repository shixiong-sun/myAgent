/// 底部标签栏：悬浮玻璃胶囊（离开屏幕底边，浮在内容上）。
///
/// 为什么自绘：这套设计里底栏是浮起来的玻璃条 —— 中间留白、圆角 999、
/// 选中项有一枚浅蓝药丸，还有一角的红色数字徽章。原生组件给不了这些。
library;

import 'dart:ui' show ImageFilter;

import 'package:material_ui/material_ui.dart';
import 'package:flutter/services.dart' show HapticFeedback;

import 'theme.dart';
import 'widgets.dart';

/// 一个标签：（未选中图标、选中图标、文字）。
class IosTab {
  const IosTab(this.icon, this.activeIcon, this.label);

  final IconData icon;
  final IconData activeIcon;
  final String label;
}

class IosTabBar extends StatelessWidget {
  const IosTabBar({
    super.key,
    required this.tabs,
    required this.index,
    required this.onChanged,
    this.badge = 0,
    this.badgeIndex = 2,
  });

  final List<IosTab> tabs;
  final int index;
  final ValueChanged<int> onChanged;

  /// 徽章数字（0 = 不显示）。
  final int badge;

  /// 徽章挂在第几个标签上。
  final int badgeIndex;

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.fromLTRB(s16, 0, s16, 10),
      decoration: const BoxDecoration(color: Colors.transparent),
      child: Container(
        height: 62,
        decoration: BoxDecoration(
          borderRadius: BorderRadius.circular(999),
          boxShadow: [
            BoxShadow(
              color: const Color(0xFF1B1D22).withValues(alpha: 0.08),
              blurRadius: 24,
              offset: const Offset(0, 8),
            ),
          ],
        ),
        child: ClipRRect(
          borderRadius: BorderRadius.circular(999),
          child: BackdropFilter(
            filter: ImageFilter.blur(sigmaX: 22, sigmaY: 22),
            child: Container(
              decoration: BoxDecoration(
                color: Colors.white.withValues(alpha: 0.72),
                borderRadius: BorderRadius.circular(999),
                border: Border.all(color: Colors.white, width: 1),
              ),
              padding: const EdgeInsets.symmetric(horizontal: 6),
              child: Row(
                children: [
                  for (var i = 0; i < tabs.length; i++)
                    Expanded(child: _item(i)),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _item(int i) {
    final active = i == index;
    final tab = tabs[i];
    return Pressable(
      onTap: () {
        if (active) return;
        HapticFeedback.selectionClick();
        onChanged(i);
      },
      flash: false,
      child: Center(
        child: AnimatedContainer(
          duration: const Duration(milliseconds: 200),
          curve: Curves.easeOut,
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
          decoration: BoxDecoration(
            color: active ? Tone.accentSoft : Colors.transparent,
            borderRadius: BorderRadius.circular(999),
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Stack(
                clipBehavior: Clip.none,
                children: [
                  Icon(
                    active ? tab.activeIcon : tab.icon,
                    size: 21,
                    color: active ? Tone.brass : Tone.muted,
                  ),
                  if (badge > 0 && i == badgeIndex)
                    Positioned(
                      right: -8,
                      top: -5,
                      child: Container(
                        constraints: const BoxConstraints(minWidth: 15),
                        height: 15,
                        padding: const EdgeInsets.symmetric(horizontal: 4),
                        decoration: BoxDecoration(
                          color: Tone.danger,
                          borderRadius: BorderRadius.circular(999),
                          border: Border.all(color: Colors.white, width: 1.2),
                        ),
                        alignment: Alignment.center,
                        child: Text(
                          badge > 99 ? '99+' : '$badge',
                          style: const TextStyle(
                            fontSize: 9,
                            height: 1,
                            fontWeight: FontWeight.w600,
                            color: Colors.white,
                          ),
                        ),
                      ),
                    ),
                ],
              ),
              const SizedBox(height: 2),
              Text(
                tab.label,
                style: tMeta().copyWith(
                  fontSize: 10,
                  height: 1.1,
                  fontWeight: active ? FontWeight.w600 : FontWeight.w500,
                  color: active ? Tone.brass : Tone.muted,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
