import 'package:flutter/material.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:kaede_mobile/src/vendor/shopping_links.dart';

class ShoppingOptions extends StatelessWidget {
  const ShoppingOptions({
    required this.mode,
    required this.onChanged,
    this.busy = false,
    super.key,
  });

  final ShoppingMode mode;
  final ValueChanged<ShoppingMode> onChanged;
  final bool busy;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = context.kaede;
    final descriptionStyle = theme.textTheme.bodySmall?.copyWith(
      color: colors.textSoft,
      height: 1.45,
    );
    Widget option(ShoppingMode value, String title, String description) =>
        RadioListTile<ShoppingMode>(
          value: value,
          enabled: !busy,
          selected: mode == value,
          selectedTileColor: colors.sidebar,
          shape: RoundedRectangleBorder(
            borderRadius: BorderRadius.circular(KaedeRadius.small),
          ),
          titleAlignment: ListTileTitleAlignment.top,
          contentPadding: const EdgeInsets.only(right: KaedeSpacing.xs),
          title: Wrap(
            spacing: KaedeSpacing.xs,
            runSpacing: KaedeSpacing.xxs,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [
              Text(title, style: theme.textTheme.titleSmall),
              if (value == ShoppingMode.privacy)
                Container(
                  decoration: BoxDecoration(
                    color: colors.mintSoft,
                    borderRadius: BorderRadius.circular(KaedeRadius.pill),
                  ),
                  padding:
                      const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                  child: Text(
                    'Recommended',
                    style: theme.textTheme.labelSmall
                        ?.copyWith(color: colors.mint),
                  ),
                ),
            ],
          ),
          subtitle: Padding(
            padding: const EdgeInsets.only(top: KaedeSpacing.xxs),
            child: Text(description, style: descriptionStyle),
          ),
        );

    return RadioGroup<ShoppingMode>(
      groupValue: mode,
      onChanged: (value) {
        if (!busy && value != null && value != mode) onChanged(value);
      },
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          Semantics(
            header: true,
            child: Text('Support Kaede through shopping links',
                style: theme.textTheme.titleMedium),
          ),
          const SizedBox(height: KaedeSpacing.xs),
          if (busy)
            const LinearProgressIndicator(
                semanticsLabel: 'Updating shopping links'),
          option(
            ShoppingMode.disabled,
            'Disabled',
            'Shopping links remain unchanged and generate no affiliate revenue for Kaede through this feature.',
          ),
          option(
            ShoppingMode.privacy,
            'Privacy-first',
            'Support Kaede through eligible direct retailer links, without intermediary tracking redirects. Fewer retailers are supported.',
          ),
          option(
            ShoppingMode.extended,
            'Extended support',
            'Support Kaede across a wider range of retailers, potentially generating more revenue. External affiliate networks may use cookies and device tracking after you click.',
          ),
          const Divider(height: KaedeSpacing.lg),
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(Icons.shield_outlined, color: colors.mint, size: 18),
              const SizedBox(width: KaedeSpacing.xs),
              Expanded(
                child: Text(
                  'Kaede never attaches your account identity or conversation information to affiliate links. Supporting Kaede is entirely optional and does not affect your access to features.',
                  style: descriptionStyle,
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}
