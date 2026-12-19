import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/features/chat/swipe_to_reply.dart';
import 'package:kaede_mobile/src/features/home/conversation_pane.dart';

void main() {
  for (final width in [360.0, 1024.0]) {
    testWidgets('diagonal swipes overlay and reveal the list at width $width',
        (tester) async {
      await tester.binding.setSurfaceSize(Size(width, 700));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      final progress = AnimationController(vsync: tester);
      addTearDown(progress.dispose);
      var replies = 0;
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: ConversationPane(
            progress: progress,
            browser: ListView(
              children: const [SizedBox(height: 1600, child: Text('list'))],
            ),
            conversation: ListView(
              children: [
                SwipeToReply(
                  enabled: true,
                  onReply: () => replies++,
                  child: const SizedBox(height: 1600, child: Text('chat')),
                ),
              ],
            ),
          ),
        ),
      ));

      final open = await tester.startGesture(Offset(width * .8, 400));
      await open.moveBy(const Offset(-20, -26));
      await open.moveBy(Offset(20 - width * .4, -60));
      await tester.pump();
      expect(tester.getTopLeft(find.text('list')), Offset.zero);
      expect(tester.getTopLeft(find.text('chat')).dx, closeTo(width * .6, .01));
      await open.up();
      await tester.pumpAndSettle();
      expect(progress.value, 1);

      final scroll = await tester.startGesture(const Offset(120, 400));
      await scroll.moveBy(const Offset(10, -35));
      await scroll.moveBy(const Offset(20, -100));
      await scroll.up();
      await tester.pumpAndSettle();
      expect(tester.getTopLeft(find.text('chat')).dy, lessThan(0));
      expect(progress.value, 1);

      final reply = await tester.startGesture(const Offset(180, 300));
      await reply.moveBy(const Offset(-70, 0));
      await reply.moveBy(const Offset(10, 0));
      await reply.up();
      await tester.pumpAndSettle();
      expect(replies, 1);
      expect(progress.value, 1);

      final close = await tester.startGesture(const Offset(40, 200));
      await close.moveBy(const Offset(20, 26));
      await close.moveBy(Offset(width * .4, 80));
      await close.up();
      await tester.pumpAndSettle();
      expect(progress.value, 0);
      expect(tester.getTopLeft(find.text('list')), Offset.zero);
      expect(replies, 1);
    });
  }
}
