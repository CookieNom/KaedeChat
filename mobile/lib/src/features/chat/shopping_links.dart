import 'dart:io';

import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/api/api_client.dart';
import 'package:kaede_mobile/src/core/network_json.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/features/settings/shopping_options.dart';
import 'package:kaede_mobile/src/vendor/shopping_links.dart';
import 'package:url_launcher/url_launcher.dart';

final shoppingLinks = ShoppingLinks();

class ShoppingLinks extends ChangeNotifier {
  EntityRef? _account;
  List<Map<String, Object?>> _rules = [];
  Map<String, Object?> get _query => {
        'format': 2,
        'platform': Platform.isIOS ? 'ios' : 'android',
      };
  bool available = false;
  ShoppingMode mode = ShoppingMode.disabled;
  bool get enabled => mode != ShoppingMode.disabled;
  bool busy = false;
  int _generation = 0;

  void reset(EntityRef? account) {
    _generation++;
    _account = account;
    _savingChoice = false;
    _rules = [];
    available = false;
    mode = ShoppingMode.disabled;
    busy = false;
    notifyListeners();
  }

  Future<void> openLink(String? value, EntityRef? account) async {
    if (value == null) return;
    final original = Uri.tryParse(value);
    if (original == null ||
        !const {'https', 'http'}.contains(original.scheme)) {
      return;
    }
    final target = !busy && account != null && account == _account
        ? shoppingDestination(value, _rules, mode)
        : value;
    await launchUrl(
      target == value ? original : Uri.tryParse(target) ?? original,
      mode: LaunchMode.externalApplication,
    );
  }

  void _apply(Map<String, Object?> state) {
    final rules = strictNetworkObjectList(state['rules']);
    available = state['available'] == true;
    mode = ShoppingMode.values
            .where((value) => value.name == state['mode'])
            .firstOrNull ??
        ShoppingMode.disabled;
    _rules = enabled ? rules : [];
    notifyListeners();
  }

  Future<void> open(
    BuildContext context,
    KaedeApiClient api,
    EntityRef account,
  ) async {
    if (busy || account != _account) return;
    final generation = _generation;
    busy = true;
    try {
      final state = await api.sendJson(
        'POST',
        '/api/v1/users/@me/shopping-links/open',
        query: _query,
      );
      if (!context.mounted || generation != _generation) return;
      _apply(state);
      if (state['prompt'] != true) return;
      var draft = ShoppingMode.disabled;
      final choice = await showDialog<ShoppingMode>(
        context: context,
        builder: (dialog) => StatefulBuilder(
          builder: (dialog, setState) => AlertDialog(
            scrollable: true,
            semanticLabel: 'Support Kaede through shopping links',
            insetPadding: const EdgeInsets.all(16),
            contentPadding: const EdgeInsets.fromLTRB(16, 20, 16, 8),
            content: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              mainAxisSize: MainAxisSize.min,
              children: [
                ShoppingOptions(
                  mode: draft,
                  onChanged: (value) => setState(() => draft = value),
                ),
                TextButton(
                  onPressed: () => launchUrl(
                    Uri.https(account.domain.value, '/privacy')
                        .replace(fragment: 'shopping-links'),
                    mode: LaunchMode.externalApplication,
                  ),
                  child: const Text('Read the privacy policy'),
                ),
              ],
            ),
            actions: [
              OutlinedButton(
                onPressed: () => Navigator.pop(dialog),
                child: const Text('Not now'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(dialog, draft),
                child: const Text('Save choice'),
              ),
            ],
          ),
        ),
      );
      if (choice != null && context.mounted && generation == _generation) {
        await _save(api, choice, generation);
      }
    } catch (_) {
      if (generation == _generation) {
        if (!_savingChoice) _apply({});
        if (context.mounted && _savingChoice) {
          ScaffoldMessenger.maybeOf(context)?.showSnackBar(
            const SnackBar(
              content: Text(
                'Could not save your choice. Try again in Settings.',
              ),
            ),
          );
        }
      }
    } finally {
      if (generation == _generation) {
        busy = false;
        _savingChoice = false;
        notifyListeners();
      }
    }
  }

  bool _savingChoice = false;
  Future<void> _save(
      KaedeApiClient api, ShoppingMode value, int generation) async {
    _savingChoice = true;
    final state = await api.sendJson(
      'PUT',
      '/api/v1/users/@me/shopping-links',
      query: _query,
      data: {'mode': value.name},
    );
    if (state['mode'] != value.name) {
      throw const FormatException('Preference not saved.');
    }
    if (generation == _generation) _apply(state);
  }

  Future<void> choose(
    BuildContext context,
    KaedeApiClient api,
    ShoppingMode value,
  ) async {
    if (busy || value == mode || _account == null) return;
    final generation = _generation;
    busy = true;
    notifyListeners();
    try {
      await _save(api, value, generation);
    } catch (_) {
      if (context.mounted && generation == _generation) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(
            content: Text('Could not save your choice. Please try again.'),
          ),
        );
      }
    } finally {
      if (generation == _generation) {
        busy = false;
        _savingChoice = false;
        notifyListeners();
      }
    }
  }
}
