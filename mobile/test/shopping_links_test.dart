import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:kaede_mobile/src/core/network_json.dart';
import 'package:kaede_mobile/src/vendor/shopping_links.dart';

void main() {
  final cases = jsonDecode(File('../frontend/src/lib/vendor/links.cases.json')
      .readAsStringSync()) as Map<String, Object?>;
  final rules = strictNetworkObjectList(cases['rules']);
  test('shopping links match web and desktop for all consent modes', () {
    for (final item in strictNetworkObjectList(cases['changes'])) {
      final original = item['original'] as String;
      final expected = item['expected'] as String;
      final mode = ShoppingMode.values.byName(item['mode'] as String);
      expect(shoppingDestination(original, rules, mode), expected);
      expect(shoppingDestination(original, rules, ShoppingMode.disabled),
          original);
      expect(shoppingDestination(expected, rules, ShoppingMode.extended),
          expected);
      if (Uri.parse(original).host != Uri.parse(expected).host) {
        expect(shoppingDestination(original, rules, ShoppingMode.privacy),
            item['privacyExpected'] ?? original);
      }
    }
  });
  test('ineligible, private and already attributed links stay unchanged', () {
    for (final original
        in (cases['unchanged'] as List<Object?>).cast<String>()) {
      expect(shoppingDestination(original, rules, ShoppingMode.extended),
          original);
    }
  });
}
