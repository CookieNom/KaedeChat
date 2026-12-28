enum ShoppingMode { disabled, privacy, extended }

final _domain =
    RegExp(r'^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$');
final _privateHost = RegExp(
    r'(?:^|\.)(?:localhost|local|internal|lan|home|arpa|onion|invalid)$');
final _tracker = RegExp(
    r'(?:^|\.)(?:awin1\.com|anrdoezrs\.net|dpbolvw\.net|jdoqocy\.com|kqzyfj\.com|tkqlhce\.com|linksynergy\.com|viglink\.com|skimresources\.com|adtraction\.com|af\.gog\.com|pxf\.io|sjv\.io|prf\.hn|admitad\.com|a8\.net|amzn\.to|a\.co|rover\.ebay\.com|ebay\.us)$');
final _privatePath = RegExp(
    r'(?:^|/)(?:accounts?|my-account|your-account|auth|oauth2?|sso|token|signed|secret|sign-?in|login|logout|reset|password|checkout|cart|orders?|payment|profile|private|invite|session|wishlist|redirect|out|go|ref|referral|affiliate)(?:[/.;=_-]|$)',
    caseSensitive: false);
final _attributed = RegExp(
    r'^(?:tag|tagid|ref|refid|referrer|referral|partner|partnerid|rfsn|as|aff|affiliate|affid|affiliateid|affiliatetag|campid|mkevt|mkcid|mkrid|toolid|awinmid|awinaffid|awc|clickid|irclickid|irgwc|cjevent|ranmid|ransiteid|raneaid|srsltid|subid\d*|utm(?:source|medium))$');
final _userTracking = RegExp(
    r'customid|clickref|clickid|cuid|subid|subtag|affsub|afftrack|memberid|userid|useragent|username|deviceid|session|accountid|messageid|channelid|communityid|guildid|conversation|chatid|threadid|deviceuuid|email|publisherref|sharedid|^(?:uid|user|account|sid|u1|awc|irgwc|cjevent|epi\d*|xcust|sourceid|pubref|refid\d+|s[1-5]|ip|idfa|gaid|fbclid|gclid|msclkid|externalid|trackingid|fingerprint)$');
final _sensitive = RegExp(
    r'(?:token|auth|password|passwd|secret|signature|credential|shared?key|xamz|xgoog|keypairid|awsaccesskeyid)|^(?:jwt|key|apikey|sig|code|expires?|exp|nonce|hash|state|ticket|policy|hmac|pwd|sso|otp|url|u|link|next|continue|return.*|callback|target|dest|destination|redirect.*|goto|murl|ued)$');

bool _privateKey(String name) =>
    _sensitive.hasMatch(name) || _userTracking.hasMatch(name);

bool _publicHost(String host) =>
    host.length <= 253 &&
    _domain.hasMatch(host) &&
    !_privateHost.hasMatch(host);

String _keyName(String key) =>
    key.toLowerCase().replaceAll(RegExp(r'[_.-]'), '');

bool _publicDestination(Uri uri, Set<String> keys) {
  final path = Uri.decodeComponent(uri.path);
  final fragment = Uri.decodeComponent(uri.fragment);
  if (_privatePath.hasMatch(path) ||
      _privatePath.hasMatch(fragment) ||
      RegExp(r'[?=#]').hasMatch(fragment) ||
      RegExp(r'[@\\\x00-\x1f\x7f-\x9f]|%[\da-f]{2}|//', caseSensitive: false)
          .hasMatch(
              [path, fragment, Uri.decodeComponent(uri.query)].join(' '))) {
    return false;
  }
  for (final key in uri.queryParametersAll.keys) {
    final name = _keyName(key);
    if (!RegExp(r'^[\w.-]+$').hasMatch(key) ||
        _privateKey(name) ||
        _attributed.hasMatch(name) ||
        keys.contains(name)) {
      return false;
    }
  }
  return true;
}

bool _validTemplate(String template) {
  if (!RegExp(r'^https://[a-z0-9.-]+[/?][\w.~/?=&*:-]+$')
      .hasMatch(template.replaceFirst('{url}', 'url'))) {
    return false;
  }
  final uri = Uri.parse(template);
  if (!_publicHost(uri.host) ||
      uri.path.contains('//') ||
      template.contains('..')) {
    return false;
  }
  if (uri.path.contains(':')) {
    return RegExp(
            r'^https://[a-z0-9.-]+/click/camref:[\w.~-]+/destination:\{url\}$')
        .hasMatch(template);
  }
  if (!RegExp(r'(?:[?&][\w-]+=\{url\}(?:&|$)|/\{url\}$)').hasMatch(template)) {
    return false;
  }
  if (uri.pathSegments
      .any((part) => _userTracking.hasMatch(_keyName(part.split('=').first)))) {
    return false;
  }
  final names = <String>{};
  for (final entry in uri.queryParametersAll.entries) {
    final key = entry.key;
    final name = _keyName(key);
    if (!RegExp(r'^[\w-]{1,64}$').hasMatch(key) ||
        !names.add(name) ||
        entry.value.length != 1) {
      return false;
    }
    final value = entry.value.single;
    if (value == '{url}') {
      if (!RegExp(r'^(?:url|murl|u|ued|ul|dest|destination|a8redirect)$')
          .hasMatch(name)) {
        return false;
      }
    } else if (!RegExp(r'^[\w.~*-]{1,256}$').hasMatch(value) ||
        (_privateKey(name) &&
            !(key == 'key' && uri.host == 'redirect.viglink.com'))) {
      return false;
    }
  }
  return true;
}

bool _matchesPath(String path, List<String> prefixes) =>
    prefixes.isEmpty ||
    prefixes.any((prefix) =>
        RegExp(r'^/[\w./~-]{0,255}$').hasMatch(prefix) &&
        (path == prefix ||
            path.startsWith(prefix.endsWith('/') ? prefix : '$prefix/')));

/// Only called for a tapped URL using rules from the reader's home instance.
/// Keep query spelling, repeated keys and the fragment intact.
String shoppingDestination(
  String raw,
  List<Map<String, Object?>> rules,
  ShoppingMode mode,
) {
  if (mode == ShoppingMode.disabled ||
      rules.isEmpty ||
      !RegExp(r'^https://[a-z0-9.-]+(?::443)?(?:[/?#]|$)', caseSensitive: false)
          .hasMatch(raw) ||
      RegExp(r'/(?:\.|%2e){1,2}(?:[/?#]|$)|%2f', caseSensitive: false)
          .hasMatch(raw.split(RegExp(r'[?#]')).first) ||
      RegExp(r'[\s\\;]|%(?![a-fA-F0-9]{2})').hasMatch(raw)) {
    return raw;
  }
  try {
    final uri = Uri.parse(raw);
    if (!_publicHost(uri.host) || _tracker.hasMatch(uri.host)) return raw;
    final keys = <String>{};
    Map<String, Object?>? rule;
    var bestRank = -1;
    for (final item in rules) {
      if (item['host'] != uri.host) continue;
      final attribution = (item['attribution'] as List<Object?>).cast<String>();
      final parameters = item['parameters'] as Map<String, Object?>;
      keys.addAll([...attribution, ...parameters.keys].map(_keyName));
      final kind = item['kind'];
      if ((kind != 'direct' &&
              (kind != 'redirect' || mode != ShoppingMode.extended)) ||
          !_matchesPath(uri.path.isEmpty ? '/' : uri.path,
              (item['paths'] as List<Object?>).cast<String>()) ||
          item['priority'] is! int) {
        continue;
      }
      final rank = item['payout_rank'] ?? 0;
      if (rank is! int || rank < 0) continue;
      if (rule == null ||
          rank > bestRank ||
          (rank == bestRank &&
              (kind == rule['kind']
                  ? (item['priority'] as int) < (rule['priority'] as int)
                  : kind == 'direct'))) {
        rule = item;
        bestRank = rank;
      }
    }
    if (rule == null || !_publicDestination(uri, keys)) return raw;
    final host = rule['replacement_host'] as String?;
    final template = rule['redirect_template'] as String?;
    final params = rule['parameters'] as Map<String, Object?>;
    if (template != null) {
      if (rule['kind'] != 'redirect' ||
          host != null ||
          params.isNotEmpty ||
          !_validTemplate(template)) {
        return raw;
      }
      return template.replaceFirst('{url}', Uri.encodeComponent(raw));
    }
    if (host != null && (rule['kind'] != 'redirect' || !_publicHost(host))) {
      return raw;
    }
    if (params.isEmpty) return raw;
    final fields = <String>[];
    for (final MapEntry(:key, :value) in params.entries) {
      if (!RegExp(r'^[\w-]{1,64}$').hasMatch(key) ||
          value is! String ||
          !RegExp(r'^[\w.~-]{1,128}$').hasMatch(value) ||
          _privateKey(_keyName(key))) {
        return raw;
      }
      fields.add('$key=$value');
    }
    final hash = raw.indexOf('#');
    final base = hash < 0 ? raw : raw.substring(0, hash);
    final fragment = hash < 0 ? '' : raw.substring(hash);
    final target = host == null
        ? base
        : base.replaceFirst(
            RegExp(r'^https://[a-z0-9.-]+', caseSensitive: false),
            'https://$host');
    final separator = !base.contains('?')
        ? '?'
        : base.indexOf('?') == base.length - 1 || base.endsWith('&')
            ? ''
            : '&';
    return '$target$separator${fields.join('&')}$fragment';
  } on Object {
    // A malformed escape, URL or rule must not interrupt normal navigation.
    return raw;
  }
}
