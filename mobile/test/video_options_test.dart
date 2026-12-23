import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/features/chat/video_options.dart';

void main() {
  for (final size in [const Size(320, 568), const Size(1280, 800)]) {
    testWidgets('video menu routes quality and save choices at $size',
        (tester) async {
      await tester.binding.setSurfaceSize(size);
      addTearDown(() => tester.binding.setSurfaceSize(null));
      final actions = <String>[];
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: Align(
            alignment: Alignment.topRight,
            child: VideoOptions(
              busy: false,
              standard: true,
              onQuality: (standard) =>
                  actions.add(standard ? 'standard' : 'source'),
              onPhotos: () => actions.add('photos'),
              onDownload: () => actions.add('files'),
              onSwitchPlayer: () => actions.add('player'),
            ),
          ),
        ),
      ));

      for (final label in [
        'Source quality',
        'Save to Photos',
        'Save to Files'
      ]) {
        expect(find.text(label), findsNothing);
        await tester.tap(find.byTooltip('Video options'));
        await tester.pumpAndSettle();
        expect(find.text('Standard quality'), findsOneWidget);
        expect(find.text('Try another video player'), findsOneWidget);
        await tester.tap(find.text(label));
        await tester.pumpAndSettle();
      }
      expect(actions, ['source', 'photos', 'files']);
    });
  }
}
