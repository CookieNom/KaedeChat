import 'dart:async';

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';

/// The browser stays mounted under the conversation so its scroll position
/// and the selected channel survive a partial swipe in either direction.
final class ConversationPane extends StatefulWidget {
  const ConversationPane({
    required this.progress,
    required this.browser,
    required this.conversation,
    super.key,
  });

  final AnimationController progress;
  final Widget browser;
  final Widget conversation;

  static void settle(AnimationController progress, bool open) {
    final target = open ? 1.0 : 0.0;
    final distance = (progress.value - target).abs();
    unawaited(
      progress.animateTo(
        target,
        duration: Duration(milliseconds: (120 + 140 * distance).round()),
        curve: Curves.easeOutCubic,
      ),
    );
  }

  @override
  State<ConversationPane> createState() => _ConversationPaneState();
}

final class _ConversationPaneState extends State<ConversationPane> {
  late final _drag = _PaneDrag()
    ..dragStartBehavior = DragStartBehavior.down
    ..onlyAcceptDragOnThreshold = true
    ..onStart = (_) {
      widget.progress.stop();
      _start = widget.progress.value;
      _travel = 0;
    }
    ..onUpdate = (details) {
      // Keep overshoot so a small rebound after a reply cannot move the pane.
      _travel += details.delta.dx;
      widget.progress.value = _start - _travel / context.size!.width;
    }
    ..onEnd = (details) {
      final speed = details.velocity.pixelsPerSecond.dx;
      final progress = widget.progress;
      final open = progress.value == _start
          ? _start >= .5
          : speed.abs() >= 400
              ? speed < 0
              : progress.value >= (_start >= .5 ? .65 : .35);
      ConversationPane.settle(progress, open);
    };
  double _start = 0;
  double _travel = 0;

  @override
  void dispose() {
    _drag.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    _drag.gestureSettings = MediaQuery.gestureSettingsOf(context);
    return Listener(
      behavior: HitTestBehavior.opaque,
      onPointerDown: _drag.addPointer,
      onPointerMove: _drag.checkDiagonal,
      child: AnimatedBuilder(
        animation: widget.progress,
        child: Material(
          color: Theme.of(context).scaffoldBackgroundColor,
          elevation: 12,
          child: RepaintBoundary(child: widget.conversation),
        ),
        builder: (context, conversation) {
          final t = widget.progress.value;
          return Stack(
            fit: StackFit.expand,
            children: [
              ExcludeFocus(
                excluding: t >= .5,
                child: Offstage(
                  offstage: t == 1,
                  child: RepaintBoundary(child: widget.browser),
                ),
              ),
              if (t > 0 && t < 1)
                IgnorePointer(
                  child: ColoredBox(
                    color: Colors.black.withValues(alpha: .22 * t),
                  ),
                ),
              FractionalTranslation(
                key: const ValueKey('conversation'),
                translation: Offset(1 - t, 0),
                child: ExcludeFocus(
                  excluding: t < .5,
                  child: Offstage(offstage: t == 0, child: conversation),
                ),
              ),
            ],
          );
        },
      ),
    );
  }
}

/// A vertical list normally wins as soon as vertical travel reaches touch
/// slop. Check the angle before Flutter routes that move to the list. Leave
/// flatter drags to normal arbitration so nested horizontal controls can win.
final class _PaneDrag extends HorizontalDragGestureRecognizer {
  PointerDownEvent? _down;

  @override
  void addAllowedPointer(PointerDownEvent event) {
    _down ??= event;
    super.addAllowedPointer(event);
  }

  void checkDiagonal(PointerMoveEvent event) {
    final down = _down;
    if (down == null || down.pointer != event.pointer) return;
    final delta = event.position - down.position;
    if (delta.dy.abs() <= computeHitSlop(event.kind, gestureSettings)) return;
    _down = null;
    resolvePointer(
      event.pointer,
      delta.dx.abs() >= delta.dy.abs() * .65
          ? GestureDisposition.accepted
          : GestureDisposition.rejected,
    );
  }

  @override
  void didStopTrackingLastPointer(int pointer) {
    _down = null;
    super.didStopTrackingLastPointer(pointer);
  }
}
