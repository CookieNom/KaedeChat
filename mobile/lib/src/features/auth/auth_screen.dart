import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:kaede_mobile/src/api/kaede_repository.dart';
import 'package:kaede_mobile/src/app/mobile_controller.dart';
import 'package:kaede_mobile/src/app/providers.dart';
import 'package:kaede_mobile/src/auth/turnstile_actions.dart';
import 'package:kaede_mobile/src/core/errors.dart';
import 'package:kaede_mobile/src/core/refs.dart';
import 'package:kaede_mobile/src/e2ee/store.dart';
import 'package:kaede_mobile/src/features/auth/turnstile_challenge.dart';
import 'package:kaede_mobile/src/features/shared/action_feedback.dart';
import 'package:kaede_mobile/src/l10n/language_controller.dart';
import 'package:kaede_mobile/src/theme/kaede_theme.dart';
import 'package:url_launcher/url_launcher.dart';

final class AuthScreen extends ConsumerStatefulWidget {
  const AuthScreen({super.key, this.initialInstance, this.notice});

  final String? initialInstance;
  final String? notice;

  @override
  ConsumerState<AuthScreen> createState() => _AuthScreenState();
}

final class _AuthScreenState extends ConsumerState<AuthScreen> {
  late final instance = TextEditingController(
      text: widget.initialInstance?.trim().isNotEmpty == true
          ? widget.initialInstance!.trim()
          : 'kaede.chat');
  final _scroll = ScrollController();
  final identifier = TextEditingController();
  final password = TextEditingController();
  final username = TextEditingController();
  final email = TextEditingController();
  final confirmation = TextEditingController();
  var register = false;
  var acceptedTerms = false;
  var obscure = true;
  final Map<Domain, Map<String, Object?>> _configs = {};
  var _submitting = false;

  @override
  void initState() {
    super.initState();
    instance.addListener(() {
      if (acceptedTerms) setState(() => acceptedTerms = false);
    });
  }

  @override
  void dispose() {
    _scroll.dispose();
    instance.dispose();
    identifier.dispose();
    password.dispose();
    username.dispose();
    email.dispose();
    confirmation.dispose();
    super.dispose();
  }

  /// Unknown servers fail closed until their auth configuration is loaded.
  bool get _legalAgreementRequired {
    final Domain domain;
    try {
      domain = Domain(instance.text);
    } on FormatException {
      return true;
    }
    return _configs[domain]?['legal_agreement_required'] != false;
  }

  Future<void> _prefetchConfig() async {
    try {
      await _config(_domain());
    } on Object {/* Submit retries and reports configuration errors. */}
  }

  bool get _canSubmit =>
      instance.text.trim().isNotEmpty &&
      password.text.isNotEmpty &&
      (register
          ? (!_legalAgreementRequired || acceptedTerms) &&
              username.text.trim().isNotEmpty &&
              password.text == confirmation.text
          : identifier.text.trim().isNotEmpty);

  Future<void> submit() async {
    if (_submitting || !_canSubmit) return;
    setState(() => _submitting = true);
    FocusScope.of(context).unfocus();
    try {
      final domain = _domain();
      if (password.text.isEmpty) {
        throw UserInputException('Enter your password.');
      }
      if (register) {
        if (password.text != confirmation.text) {
          throw UserInputException('Passwords do not match.');
        }
        if (username.text.trim().isEmpty) {
          throw UserInputException('Choose a username.');
        }
      } else if (identifier.text.trim().isEmpty) {
        throw UserInputException(
          'Enter your username or email address.',
        );
      }
      final serverConfig = await _config(domain);
      if (!mounted) return;
      if (register) {
        if (serverConfig['email_required'] == true &&
            email.text.trim().isEmpty) {
          throw UserInputException(
            'This server requires an email address.',
          );
        }
        String? challenge;
        final turnstile = serverConfig['turnstile'];
        if (turnstile is Map<Object?, Object?> &&
            turnstile['enabled'] == true) {
          challenge = await TurnstileChallenge.show(
            context,
            instance: domain,
            action: TurnstileActions.register,
          );
          if (challenge == null) return;
        }
        final legalRequired = serverConfig['legal_agreement_required'] != false;
        if (legalRequired && !acceptedTerms) {
          throw UserInputException(L10n.current
              .ui_agree_to_the_terms_of_service_and_privacy_pol_b2e2a2e4);
        }
        final created = await ref.read(repositoryProvider).register(
              acceptedTerms: legalRequired && acceptedTerms,
              instance: domain,
              username: username.text.trim(),
              email: email.text.trim(),
              password: password.text,
              turnstileToken: challenge,
            );
        if (!mounted) return;
        if (created['email_verification_required'] == true) {
          await _verificationDialog(domain);
        } else {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
                content: Text(L10n.of(context)
                    .ui_account_created_you_can_sign_in_now_dd70b063)),
          );
        }
        if (mounted) setState(() => register = false);
      } else {
        try {
          await ref.read(mobileControllerProvider.notifier).login(
                instance: domain,
                identifier: identifier.text.trim(),
                password: password.text,
              );
        } on KaedeException catch (error) {
          if (error.code != 'TURNSTILE_REQUIRED' || !mounted) rethrow;
          final challenge = await TurnstileChallenge.show(
            context,
            instance: domain,
            action: TurnstileActions.login,
          );
          if (challenge == null) return;
          await ref.read(mobileControllerProvider.notifier).login(
                instance: domain,
                identifier: identifier.text.trim(),
                password: password.text,
                turnstileToken: challenge,
              );
        }
      }
    } on MfaRequired catch (mfa) {
      final repository = ref.read(repositoryProvider);
      if (!mounted) {
        repository.discardPendingPasswordKey();
        return;
      }
      try {
        final code = await showDialog<String>(
            context: context, builder: (_) => const _MfaDialog());
        if (code != null) {
          await ref
              .read(mobileControllerProvider.notifier)
              .finishMfa(_domain(), mfa.ticket, code);
        }
      } on Object catch (error) {
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(SnackBar(
            content: Text(userFacingError(
              error,
              summary: L10n.of(context)
                  .ui_could_not_verify_the_authentication_code_eeb4b672,
            )),
          ));
        }
      } finally {
        repository.discardPendingPasswordKey();
      }
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(userFacingError(
            error,
            summary: register
                ? L10n.of(context).ui_could_not_create_the_account_c1e984f9
                : L10n.of(context).ui_could_not_sign_in_273e35a3,
          )),
        ));
      }
    } finally {
      if (mounted) setState(() => _submitting = false);
    }
  }

  Future<Map<String, Object?>> _config(Domain domain) async {
    if (_configs[domain] case final cached?) return cached;
    final loaded = await ref.read(repositoryProvider).authConfig(domain);
    if (mounted) setState(() => _configs[domain] = loaded);
    return loaded;
  }

  Future<void> _openLegal(String page) async {
    try {
      final url = Uri.https(_domain().value, '/$page');
      if (!await launchUrl(url, mode: LaunchMode.externalApplication)) {
        throw UserInputException(
            L10n.current.ui_could_not_open_this_server_s_policy_1ed3947d);
      }
    } catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text(error.toString())));
      }
    }
  }

  Domain _domain() {
    try {
      return Domain(instance.text);
    } on FormatException {
      throw UserInputException(
        'Enter a valid server hostname, such as kaede.chat.',
      );
    }
  }

  Future<void> _verificationDialog(Domain domain) async {
    final token = TextEditingController();
    try {
      await showDialog<void>(
        context: context,
        barrierDismissible: false,
        builder: (dialogContext) => _EmailVerificationDialog(
          token: token,
          email: email.text.trim(),
          repository: ref.read(repositoryProvider),
        ),
      );
    } finally {
      token.dispose();
    }
  }

  Future<void> _forgotPassword() async {
    try {
      final domain = _domain();
      final serverConfig = await _config(domain);
      if (serverConfig['password_recovery_enabled'] != true) {
        throw UserInputException(
            'Password recovery is not enabled on this server.');
      }
      if (!mounted) return;
      final emailAddress = await _prompt('Reset password', 'Account email');
      if (emailAddress == null) return;
      await ref.read(repositoryProvider).forgotPassword(emailAddress);
      if (!mounted) return;
      final token = await _prompt('Enter reset token', 'Token from your email');
      if (token == null) return;
      final replacement = await _prompt(
          'Choose a new password', 'At least 10 characters',
          secret: true);
      if (replacement == null) return;
      if (!mounted) return;
      final confirmed = await showDialog<bool>(
        context: context,
        builder: (dialogContext) => AlertDialog(
          title: Text(
              L10n.of(context).ui_reset_password_and_encryption_vault_c5f58a22),
          content: Text(
            L10n.of(context)
                .ui_resetting_your_password_rotates_the_account_v_58928b2a,
          ),
          actions: [
            ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(dialogContext, false),
              child: Text(L10n.of(context).ui_cancel_35afca3b),
            ),
            ActionButton(
              onPressed: () => Navigator.pop(dialogContext, true),
              child: Text(L10n.of(context).ui_reset_password_679a51e9),
            ),
          ],
        ),
      );
      if (confirmed != true) return;
      final accountRef = await ref
          .read(repositoryProvider)
          .resetPassword(domain, token, replacement);
      final localStateRebased =
          await MobileE2EEStore().rebaseAfterPasswordReset(accountRef);
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          SnackBar(
            content: Text(
              localStateRebased
                  ? L10n.of(context)
                      .ui_password_updated_and_the_remote_encryption_va_b50282d3
                  : L10n.of(context)
                      .ui_password_updated_and_the_remote_encryption_va_c1e3c1cd,
            ),
          ),
        );
      }
    } on Object catch (error) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(
          content: Text(userFacingError(
            error,
            summary: L10n.of(context).ui_could_not_reset_the_password_120654bc,
          )),
        ));
      }
    }
  }

  Future<String?> _prompt(String title, String hint,
      {bool secret = false}) async {
    final controller = TextEditingController();
    final result = await showDialog<String>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(title),
        content: TextField(
          controller: controller,
          autofocus: true,
          obscureText: secret,
          decoration: InputDecoration(hintText: hint),
        ),
        actions: [
          ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(context),
              child: Text(L10n.of(context).ui_cancel_35afca3b)),
          SaveButton(
              controllers: [controller],
              hasChanges: () => true,
              isValid: () => (secret ? controller.text : controller.text.trim())
                  .isNotEmpty,
              onPressed: () {
                final value = secret ? controller.text : controller.text.trim();
                if (value.isEmpty) {
                  ScaffoldMessenger.of(context).showSnackBar(
                    SnackBar(
                        content: Text(L10n.of(context)
                            .ui_enter_value0_49bbb7b0((hint).toString()))),
                  );
                  return;
                }
                Navigator.pop(context, value);
              },
              child: Text(L10n.of(context).ui_continue_ab43d664)),
        ],
      ),
    );
    controller.dispose();
    return result?.isEmpty == true ? null : result;
  }

  @override
  Widget build(BuildContext context) {
    final state = ref.watch(mobileControllerProvider);
    ref.listen(mobileControllerProvider.select((state) => state.error),
        (_, error) {
      if (error != null && _scroll.hasClients) _scroll.jumpTo(0);
    });
    return Scaffold(
      body: SafeArea(
        child: CustomScrollView(
          controller: _scroll,
          slivers: [
            SliverPadding(
              padding: EdgeInsets.fromLTRB(
                24,
                28,
                24,
                40 + MediaQuery.viewInsetsOf(context).bottom,
              ),
              sliver: SliverList.list(
                children: [
                  Row(
                    children: [
                      Container(
                        width: 42,
                        height: 42,
                        decoration: BoxDecoration(
                          color: context.kaede.coral,
                          borderRadius:
                              BorderRadius.circular(KaedeRadius.medium),
                        ),
                        child: Icon(Icons.forum_rounded,
                            color: context.kaede.onCoral, size: 21),
                      ),
                      SizedBox(width: 12),
                      Text(
                        L10n.of(context).ui_kaede_chat_9c0fb33b,
                        style: TextStyle(
                          fontSize: 19,
                          fontWeight: FontWeight.w700,
                          letterSpacing: -.3,
                        ),
                      ),
                    ],
                  ),
                  SizedBox(height: 34),
                  if (state.error case final error?) ...[
                    Semantics(
                      liveRegion: true,
                      child: Container(
                        padding: EdgeInsets.all(13),
                        decoration: BoxDecoration(
                          color: context.kaede.dangerSoft,
                          borderRadius:
                              BorderRadius.circular(KaedeRadius.medium),
                        ),
                        child: Row(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Icon(Icons.error_outline_rounded,
                                size: 17, color: context.kaede.danger),
                            SizedBox(width: 10),
                            Expanded(
                              child: Text(
                                error,
                                style: TextStyle(
                                  color: context.kaede.danger,
                                  fontSize: 13,
                                  height: 1.35,
                                ),
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                    if (state.canRetryRestore)
                      Align(
                        alignment: Alignment.centerLeft,
                        child: OutlinedButton.icon(
                          onPressed: _submitting
                              ? null
                              : ref
                                  .read(mobileControllerProvider.notifier)
                                  .retryRestore,
                          icon: const Icon(Icons.refresh_rounded),
                          label: Text(L10n.of(context).ui_retry_8036af59),
                        ),
                      ),
                    SizedBox(height: 18),
                  ],
                  if (widget.notice case final notice?) ...[
                    Container(
                      padding: EdgeInsets.all(12),
                      decoration: BoxDecoration(
                        color: context.kaede.coralSoft,
                        borderRadius: BorderRadius.circular(KaedeRadius.medium),
                      ),
                      child: Text(notice,
                          style: TextStyle(color: context.kaede.coralText)),
                    ),
                    SizedBox(height: 18),
                  ],
                  SegmentedButton<bool>(
                    segments: [
                      ButtonSegment(
                          value: false,
                          label: Text(L10n.of(context).ui_sign_in_744be623)),
                      ButtonSegment(
                          value: true,
                          label: Text(
                              L10n.of(context).ui_create_account_50dc6622)),
                    ],
                    selected: {register},
                    showSelectedIcon: false,
                    onSelectionChanged: _submitting
                        ? null
                        : (selection) {
                            setState(() => register = selection.first);
                            if (register) _prefetchConfig();
                          },
                  ),
                  SizedBox(height: 26),
                  Text(
                    register
                        ? L10n.of(context).ui_create_your_account_660a9fe7
                        : L10n.of(context).ui_welcome_back_c27e9c98,
                    style: Theme.of(context).textTheme.displaySmall,
                  ),
                  SizedBox(height: 10),
                  Text(
                    register
                        ? L10n.of(context)
                            .ui_choose_the_server_that_will_own_your_identity_425cf24d
                        : L10n.of(context)
                            .ui_sign_in_through_your_home_server_the_server_w_91ad7397,
                    style: TextStyle(
                      color: context.kaede.muted,
                      fontSize: 15,
                      height: 1.45,
                    ),
                  ),
                  SizedBox(height: 28),
                  const _Label('Home server'),
                  Focus(
                    onFocusChange: (focused) {
                      if (!focused && register) _prefetchConfig();
                    },
                    child: TextField(
                      controller: instance,
                      keyboardType: TextInputType.url,
                      textInputAction: TextInputAction.next,
                      decoration: InputDecoration(
                        hintText: 'kaede.chat',
                        helperText: L10n.of(context)
                            .ui_not_sure_kaede_chat_is_the_recommended_public_347c0eb6,
                        prefixIcon: Icon(Icons.language_rounded),
                      ),
                    ),
                  ),
                  SizedBox(height: 18),
                  if (register) ...[
                    const _Label('Username'),
                    TextField(
                        controller: username,
                        textInputAction: TextInputAction.next),
                    SizedBox(height: 18),
                    const _Label('Email'),
                    TextField(
                        controller: email,
                        keyboardType: TextInputType.emailAddress,
                        textInputAction: TextInputAction.next),
                  ] else ...[
                    const _Label('Username or email'),
                    TextField(
                        controller: identifier,
                        textInputAction: TextInputAction.next),
                  ],
                  SizedBox(height: 18),
                  const _Label('Password'),
                  TextField(
                    controller: password,
                    obscureText: obscure,
                    textInputAction:
                        register ? TextInputAction.next : TextInputAction.done,
                    onSubmitted: (_) => register ? null : submit(),
                    decoration: InputDecoration(
                      suffixIcon: ActionButton(
                        kind: ActionButtonKind.icon,
                        onPressed: () => setState(() => obscure = !obscure),
                        icon: Icon(obscure
                            ? Icons.visibility_rounded
                            : Icons.visibility_off_rounded),
                      ),
                    ),
                  ),
                  if (register) ...[
                    SizedBox(height: 18),
                    const _Label('Confirm password'),
                    TextField(
                        controller: confirmation,
                        obscureText: obscure,
                        textInputAction: TextInputAction.done,
                        onSubmitted: (_) => submit()),
                  ],
                  if (register && _legalAgreementRequired) ...[
                    Wrap(spacing: 8, children: [
                      TextButton(
                          onPressed:
                              _submitting ? null : () => _openLegal('terms'),
                          child: Text(
                              L10n.of(context).ui_terms_of_service_4afa55bf)),
                      TextButton(
                          onPressed:
                              _submitting ? null : () => _openLegal('privacy'),
                          child: Text(
                              L10n.of(context).ui_privacy_policy_506ff394)),
                    ]),
                    CheckboxListTile(
                      contentPadding: EdgeInsets.zero,
                      value: acceptedTerms,
                      onChanged: _submitting
                          ? null
                          : (value) =>
                              setState(() => acceptedTerms = value ?? false),
                      title: Text(L10n.of(context)
                          .ui_i_agree_to_this_server_s_terms_of_service_and_0b72cb35),
                      controlAffinity: ListTileControlAffinity.leading,
                    ),
                  ],
                  SizedBox(height: 26),
                  SaveButton(
                    controllers: [
                      instance,
                      identifier,
                      password,
                      username,
                      email,
                      confirmation
                    ],
                    hasChanges: () => true,
                    isValid: () => _canSubmit,
                    onPressed: state.phase == SessionPhase.authenticating ||
                            _submitting
                        ? null
                        : submit,
                    icon: state.phase == SessionPhase.authenticating ||
                            _submitting
                        ? SizedBox.square(
                            dimension: 18,
                            child: CircularProgressIndicator(strokeWidth: 2))
                        : Icon(register
                            ? Icons.person_add_alt_1_rounded
                            : Icons.login_rounded),
                    label: Text(register
                        ? L10n.of(context).ui_create_account_50dc6622
                        : L10n.of(context).ui_sign_in_744be623),
                  ),
                  if (!register) ...[
                    SizedBox(height: 6),
                    Center(
                      child: ActionButton(
                        kind: ActionButtonKind.text,
                        onPressed: _forgotPassword,
                        child:
                            Text(L10n.of(context).ui_forgot_password_e2619568),
                      ),
                    ),
                  ],
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}

final class _EmailVerificationDialog extends StatefulWidget {
  const _EmailVerificationDialog({
    required this.token,
    required this.email,
    required this.repository,
  });

  final TextEditingController token;
  final String email;
  final KaedeRepository repository;

  @override
  State<_EmailVerificationDialog> createState() =>
      _EmailVerificationDialogState();
}

final class _EmailVerificationDialogState
    extends State<_EmailVerificationDialog> {
  var _busy = false;
  String? _error;

  Future<void> _run(Future<void> Function() operation) async {
    if (_busy) return;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await operation();
    } on Object catch (error) {
      if (mounted) {
        setState(() => _error = userFacingError(
              error,
              summary: L10n.of(context)
                  .ui_could_not_verify_the_email_address_5cb841bb,
            ));
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _resend() => _run(() async {
        await widget.repository.resendVerification(widget.email);
        if (mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            SnackBar(
                content: Text(
                    L10n.of(context).ui_verification_email_requested_a75bb6b0)),
          );
        }
      });

  Future<void> _verify() => _run(() async {
        final value = widget.token.text.trim();
        if (value.isEmpty) {
          throw UserInputException(
              'Enter the verification code or link from your email.');
        }
        await widget.repository.verifyEmail(value);
        if (mounted) Navigator.pop(context);
      });

  @override
  Widget build(BuildContext context) => AlertDialog(
        scrollable: true,
        title: Text(L10n.of(context).ui_verify_your_email_50ec3767),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              L10n.of(context)
                  .ui_we_sent_a_verification_link_to_your_email_ope_284a8624,
            ),
            SizedBox(height: 14),
            TextField(
              controller: widget.token,
              autocorrect: false,
              enableSuggestions: false,
              enabled: !_busy,
              decoration: InputDecoration(
                  labelText: L10n.of(context).ui_verification_token_0c70a2ef),
              onSubmitted: (_) => _verify(),
            ),
            if (_error case final error?) ...[
              SizedBox(height: 10),
              Text(error,
                  style: TextStyle(color: Theme.of(context).colorScheme.error)),
            ],
            if (_busy) ...[
              SizedBox(height: 12),
              LinearProgressIndicator(),
            ],
          ],
        ),
        actions: [
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: _busy ? null : _resend,
            child: Text(L10n.of(context).ui_resend_121c8c1e),
          ),
          ActionButton(
            kind: ActionButtonKind.text,
            onPressed: _busy ? null : () => Navigator.pop(context),
            child: Text(L10n.of(context).ui_verify_later_2b8bfe56),
          ),
          SaveButton(
            controllers: [widget.token],
            hasChanges: () => true,
            isValid: () => widget.token.text.trim().isNotEmpty,
            onPressed: _busy ? null : _verify,
            child: Text(L10n.of(context).ui_verify_2d5c0c44),
          ),
        ],
      );
}

final class _Label extends StatelessWidget {
  const _Label(this.text);
  final String text;
  @override
  Widget build(BuildContext context) => Padding(
        padding: EdgeInsets.only(bottom: 7),
        child: Text(
          text,
          style: TextStyle(
            color: context.kaede.textSoft,
            fontSize: 12.5,
            fontWeight: FontWeight.w600,
          ),
        ),
      );
}

final class _MfaDialog extends StatefulWidget {
  const _MfaDialog();
  @override
  State<_MfaDialog> createState() => _MfaDialogState();
}

final class _MfaDialogState extends State<_MfaDialog> {
  final controller = TextEditingController();
  @override
  Widget build(BuildContext context) => AlertDialog(
        title: Text(L10n.of(context).ui_two_factor_authentication_68cad341),
        content: TextField(
            controller: controller,
            autofocus: true,
            keyboardType: TextInputType.number,
            decoration: InputDecoration(
                hintText: L10n.of(context)
                    .ui_6_digit_code_or_recovery_code_c66a2083)),
        actions: [
          ActionButton(
              kind: ActionButtonKind.text,
              onPressed: () => Navigator.pop(context),
              child: Text(L10n.of(context).ui_cancel_35afca3b)),
          SaveButton(
              controllers: [controller],
              hasChanges: () => true,
              isValid: () => controller.text.trim().isNotEmpty,
              onPressed: () {
                final value = controller.text.trim();
                if (value.isEmpty) {
                  ScaffoldMessenger.of(context).showSnackBar(
                    SnackBar(
                      content: Text(
                        L10n.of(context)
                            .ui_enter_an_authentication_or_recovery_code_740e843d,
                      ),
                    ),
                  );
                  return;
                }
                Navigator.pop(context, value);
              },
              child: Text(L10n.of(context).ui_continue_ab43d664)),
        ],
      );
}
