<script lang="ts">
  import { categories as reportReasons } from '$lib/reports/categories';
  import TaskReportSnapshot, { type TaskSnapshot } from '$lib/admin/TaskReportSnapshot.svelte';
  import ReportText, { type EmojiSnapshot } from '$lib/admin/ReportText.svelte';
  import RTCSettings from '$lib/admin/RTCSettings.svelte';
  import PublicPagesAdmin from '$lib/admin/PublicPagesAdmin.svelte';
  import ChildSafetyQueue from '$lib/admin/ChildSafetyQueue.svelte';
  import Toast from '$lib/components/Toast.svelte';
  import { t } from '$lib/ui/locale';
  import { confirmDialog } from '$lib/ui/dialogs';

  import { resolve } from '$app/paths';
  import { hasAdminCapability } from '$lib/admin/capabilities';
  import { api, userErrorMessage } from '$lib/api/client';
  import InstanceStatistics, {
    type InstanceStats
  } from '$lib/components/InstanceStatistics.svelte';
  import ReportExternal from '$lib/components/ReportExternal.svelte';
  import VideoPlayer from '$lib/components/VideoPlayer.svelte';
  import Icon, { type IconName } from '$lib/components/Icon.svelte';
  import { authenticatedMedia, downloadAuthenticatedMedia } from '$lib/media/authenticated';
  import { onMount, tick } from 'svelte';

  import VendorPane from '$lib/vendor/VendorPane.svelte';
  import ShoppingAdmin from '$lib/vendor/ShoppingAdmin.svelte';
  import type { Pane } from '$lib/vendor/panes';
  let panes = $state<Pane[]>([]);
  let publicPagesRevision = $state(0);
  const activePane = $derived(panes.find((p) => view === 'extension-' + p.id));
  type View =
    | `extension-${string}`
    | 'rtc'
    | 'overview'
    | 'users'
    | 'applications'
    | 'reports'
    | 'child-safety'
    | 'public-pages'
    | 'instances'
    | 'operators'
    | 'audit';

  interface AdminIdentity {
    roles: string[];
    capabilities: string[];
    user: {
      id: string;
      origin_domain: string;
      username: string;
      display_name: string | null;
    };
  }

  interface User {
    id: string;
    origin_domain: string;
    username: string;
    display_name: string | null;
    account_type?: string;
    disabled_at: string | null;
    suspended_until: string | null;
    age_assurance_state: 'unknown' | 'adult' | 'minor';
  }

  interface App {
    ref: string;
    name: string;
    status: string;
    directory_enabled: boolean;
    directory_approved: boolean;
    directory_collections: string[];
    team_ref: string;
    state_authority: string;
    can_manage_state: boolean;
    updated_at: string;
  }

  interface Report {
    id: string;
    source?: 'user' | 'photodna' | string;
    severity?: string;
    reporter_ref?: string | null;
    reporter_user?: ReportIdentity | null;
    subject_user?: ReportIdentity | null;
    prior_reports?: Record<string, number> | null;
    target_type: string;
    target_ref: string;
    category: string;
    description: string | null;
    message_ref?: string | null;
    evidence: {
      task_snapshot?: TaskSnapshot;
      custom_emojis?: Record<string, EmojiSnapshot>;
      content?: string | null;
      author_ref?: string;
      channel_ref?: string;
      created_at?: string;
      disclosure?: { source?: string; server_verified?: boolean };
      [key: string]: unknown;
    };
    encryption_mode?: string;
    status: string;
    assigned_admin_ref?: string | null;
    created_at: string;
    updated_at?: string;
    resolved_at?: string | null;
    resolution: string | null;
  }

  interface ReportIdentity {
    ref: string;
    username: string;
    display_name: string | null;
    handle: string;
    profile_resolved: boolean;
  }

  interface ReportDraft {
    status: string;
    resolution: string;
  }

  type AccountAction = 'none' | 'suspend_24h' | 'suspend_7d' | 'suspend_30d' | 'ban_permanent';
  type MessageAction =
    | 'none'
    | 'delete_reported'
    | 'delete_1h'
    | 'delete_24h'
    | 'delete_7d'
    | 'delete_30d'
    | 'delete_all';

  interface EnforcementDraft {
    account_action: AccountAction;
    message_action: MessageAction;
    reason: string;
  }

  interface EnforcementResponse {
    report: Report;
    enforcement: {
      subject_ref: string;
      account_action: AccountAction;
      suspended_until: string | null;
      banned: boolean;
      permanently_suspended: boolean;
      guild_memberships_removed: number;
      message_action: MessageAction;
      messages_deleted: number;
      messages_requiring_remote_action: number;
    };
  }

  interface PhotoDnaFlag {
    source: string;
    violations: string[];
    match_distance: number | null;
    match_id: string | null;
  }

  interface ReportAttachmentMetadata {
    attachment_ref: string;
    uploader_ref?: string;
    filename?: string;
    content_type?: string;
    size?: number;
    encryption_mode?: string;
  }

  interface Block {
    domain: string;
    level: 'silence' | 'suspend';
    include_subdomains: boolean;
    reason: string | null;
  }

  interface Operator {
    id: string;
    role: string;
    user: { id: string; origin_domain: string; username: string; display_name: string | null };
    created_at: string;
  }

  interface Audit {
    id: string;
    actor_ref: string | null;
    actor_kind: string;
    action: string;
    target_type: string;
    target_ref: string;
    metadata: Record<string, unknown>;
    created_at: string;
  }

  interface SectionDefinition {
    id: View;
    label: string;
    icon: IconName;
    description: string;
    capability: string;
  }

  const directoryCollections = [
    ['featured', 'Featured'],
    ['staff-picks', 'Staff picks'],
    ['new-and-noteworthy', 'New & noteworthy']
  ] as const;

  let sections: SectionDefinition[] = $derived([
    ...panes.map((p): SectionDefinition => ({
      id: `extension-${p.id}`,
      label: p.title,
      icon: 'server',
      description: p.description,
      capability: 'extensions.manage'
    })),
    {
      id: 'rtc',
      label: 'Voice and video',
      icon: 'server',
      description: 'Configure RTC providers, routing, and webhooks.',
      capability: 'rtc.manage'
    },
    {
      id: 'overview',
      label: $t('ui_overview_d4b1ea57'),
      icon: 'server',
      description: $t('ui_instance_health_and_the_work_that_needs_atten_907d1f90'),
      capability: 'admin.read'
    },
    {
      id: 'users',
      label: $t('ui_users_6b0cc904'),
      icon: 'users',
      description: $t('ui_find_local_accounts_and_manage_account_access_d0741a41'),
      capability: 'admin.read'
    },
    {
      id: 'applications',
      label: $t('ui_applications_98e33b0f'),
      icon: 'sparkles',
      description: $t('ui_review_apps_and_suspend_unsafe_integrations_b3f18ce6'),
      capability: 'admin.read'
    },
    {
      id: 'reports',
      label: $t('ui_reports_dacca3cb'),
      icon: 'shield',
      description: $t('reports_intro'),
      capability: 'reports.read'
    },
    {
      id: 'child-safety',
      label: 'Child safety',
      icon: 'shield',
      description: 'Review restricted child safety reports and preserved evidence.',
      capability: 'safety.read'
    },
    {
      id: 'public-pages',
      label: $t('public_pages'),
      icon: 'globe',
      description: $t('public_admin_description'),
      capability: 'admin.read'
    },
    {
      id: 'instances',
      label: $t('ui_instances_aa8c181a'),
      icon: 'globe',
      description: $t('ui_control_federation_with_specific_remote_insta_eca0fb79'),
      capability: 'admin.read'
    },
    {
      id: 'operators',
      label: $t('ui_operators_2cd413f0'),
      icon: 'key',
      description: $t('ui_delegate_scoped_administrative_access_3674dd98'),
      capability: 'admin.read'
    },
    {
      id: 'audit',
      label: $t('ui_audit_log_e4d36f9a'),
      icon: 'clock',
      description: $t('ui_review_recent_administrative_changes_6bebe643'),
      capability: 'audit.read'
    }
  ]);

  function storageSize(bytes: number): string {
    const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
    const index = Math.min(units.length - 1, Math.floor(Math.log10(Math.max(1, bytes)) / 3));
    return (
      (bytes / 1000 ** index).toLocaleString(undefined, { maximumFractionDigits: 1 }) +
      ' ' +
      units[index]
    );
  }

  const overviewCards = [
    ['local_users', 'Local users', 'Human and bot accounts hosted here'],
    ['known_instances', 'Known instances', 'Federation peers discovered by this instance'],
    ['applications', 'Applications', 'Registered apps'],
    ['active_installations', 'Active installations', 'Bots currently installed in guilds'],
    ['open_reports', 'Open reports', 'Safety cases awaiting a final outcome'],
    ['blocked_instances', 'Blocked instances', 'Active federation restrictions']
  ] as const;

  const reportStatuses = [
    'submitted',
    'triaged',
    'in_review',
    'awaiting_remote',
    'needs_information',
    'action_taken',
    'closed_no_action',
    'false_report',
    'duplicate',
    'reopened'
  ];
  const closedReportStatuses = new Set([
    'action_taken',
    'closed_no_action',
    'false_report',
    'duplicate'
  ]);
  const roleOptions = ['administrator', 'trust_safety', 'bot_reviewer', 'operations', 'auditor'];
  let accountActionOptions: { value: AccountAction; label: string }[] = $derived([
    { value: 'none', label: $t('ui_no_account_restriction_5510f78d') },
    { value: 'suspend_24h', label: $t('ui_suspend_for_24_hours_4d238d3d') },
    { value: 'suspend_7d', label: $t('ui_suspend_for_7_days_aeb0c389') },
    { value: 'suspend_30d', label: $t('ui_suspend_for_30_days_64100ba6') },
    { value: 'ban_permanent', label: $t('ui_ban_permanently_394212ab') }
  ]);
  let messageActionOptions: { value: MessageAction; label: string }[] = $derived([
    { value: 'none', label: $t('ui_keep_messages_2376e3cd') },
    { value: 'delete_reported', label: $t('ui_delete_reported_message_0eebb9d5') },
    { value: 'delete_1h', label: $t('ui_delete_messages_from_last_hour_540f64ce') },
    { value: 'delete_24h', label: $t('ui_delete_messages_from_last_24_hours_6343ef64') },
    { value: 'delete_7d', label: $t('ui_delete_messages_from_last_7_days_affbf68c') },
    { value: 'delete_30d', label: $t('ui_delete_messages_from_last_30_days_6bf27920') },
    { value: 'delete_all', label: $t('ui_delete_all_message_history_298a1530') }
  ]);

  let me = $state<AdminIdentity | null>(null);
  let overview = $state<Record<string, number>>({});
  let users = $state<User[]>([]);
  let apps = $state<App[]>([]);
  let reports = $state<Report[]>([]);
  let reportDrafts = $state<Record<string, ReportDraft>>({});
  let enforcementDrafts = $state<Record<string, EnforcementDraft>>({});
  let reportedAttachmentErrors = $state<Record<string, string>>({});
  let instanceStats = $state<InstanceStats[]>([]);
  let blocks = $state<Block[]>([]);
  let operators = $state<Operator[]>([]);
  let audits = $state<Audit[]>([]);
  let view = $state<View>('overview');
  let identityLoading = $state(true);
  let globalError = $state('');
  let notice = $state('');
  let loading = $state<Record<View, boolean>>({
    rtc: false,
    overview: false,
    users: false,
    applications: false,
    reports: false,
    'child-safety': false,
    'public-pages': false,
    instances: false,
    operators: false,
    audit: false
  });
  let loaded = $state<Record<View, boolean>>({
    rtc: false,
    overview: false,
    users: false,
    applications: false,
    reports: false,
    'child-safety': false,
    'public-pages': false,
    instances: false,
    operators: false,
    audit: false
  });
  let sectionErrors = $state<Partial<Record<View, string>>>({});
  let busyAction = $state('');
  let userQuery = $state('');
  let blockDomain = $state('');
  let blockLevel = $state<'silence' | 'suspend'>('suspend');
  let blockReason = $state('');
  let directoryReasons = $state<Record<string, string>>({});
  let blockSubdomains = $state(false);
  let operatorRef = $state('');
  let operatorRole = $state('administrator');
  let reportFilter = $state<'open' | 'closed' | 'all'>('open');

  const activeSection = $derived(sections.find((section) => section.id === view) ?? sections[0]);
  const visibleSections = $derived(
    sections.filter((section) => hasAdminCapability(me?.capabilities, section.capability))
  );
  // CSAM has a separate queue. Older reports retain their original category.
  const categories = [
    ...reportReasons.filter((reason) => reason !== 'csam'),
    'sexual_content',
    'copyright'
  ];
  const targets = [
    'message',
    'user',
    'bot',
    'application',
    'guild',
    'instance',
    'invite',
    'attachment',
    'task',
    'forum_post'
  ];
  const scopes = ['open', 'closed', 'all'] as const;
  interface ReportPage {
    items: Report[];
    counts: Record<string, number>;
    page: number;
    size: number;
    total: number;
  }
  let queue = $state<ReportPage>({ items: [], counts: {}, page: 1, size: 25, total: 0 });
  let reportQuery = $state('');
  let reportCategory = $state('');
  let reportTarget = $state('');
  let reportStatus = $state('');
  let reportSort = $state('newest');
  let expanded = $state('');
  let requestedPage = 1;
  let reportRequest = 0;
  let searchTimer: ReturnType<typeof setTimeout> | undefined;
  const filtered = $derived(
    Boolean(reportQuery.trim() || reportCategory || reportTarget || reportStatus)
  );
  const scopeCounts = $derived.by(() => {
    const totals = { open: 0, closed: 0, all: 0 };
    for (const [status, count] of Object.entries(queue.counts)) {
      totals[closedReportStatuses.has(status) ? 'closed' : 'open'] += count;
      totals.all += count;
    }
    return totals;
  });
  let openReportCount = $state(0);
  const availableStatuses = $derived(
    reportStatuses.filter(
      (status) =>
        reportFilter === 'all' || closedReportStatuses.has(status) === (reportFilter === 'closed')
    )
  );
  const pageCount = $derived(Math.ceil(queue.total / queue.size));
  function reportDate(report: Report) {
    return (
      (reportSort === 'resolved'
        ? report.resolved_at
        : reportSort === 'updated'
          ? report.updated_at
          : null) || report.created_at
    );
  }

  function reportMonth(report: Report) {
    return new Date(reportDate(report)).toLocaleDateString(undefined, {
      month: 'long',
      year: 'numeric'
    });
  }

  let queueControls = $state<HTMLElement>();

  function changeQueue(page = 1, debounce = false) {
    clearTimeout(searchTimer);
    if (page !== queue.page && !debounce) queueControls?.scrollIntoView({ block: 'start' });
    requestedPage = page;
    expanded = '';
    reportRequest++;
    loading.reports = true;
    if (debounce) searchTimer = setTimeout(() => void loadSection('reports'), 300);
    else void loadSection('reports');
  }

  function resetFilters() {
    reportQuery = reportStatus = reportCategory = reportTarget = '';
    changeQueue();
  }

  function changeScope(scope: typeof reportFilter) {
    reportFilter = scope;
    reportStatus = '';
    reportSort = scope === 'closed' ? 'resolved' : 'newest';
    changeQueue();
  }

  async function loadReports() {
    clearTimeout(searchTimer);
    const request = ++reportRequest;
    loading.reports = true;
    sectionErrors.reports = undefined;
    const params = new URLSearchParams({
      scope: reportFilter,
      page: String(requestedPage),
      sort: reportSort,
      query: reportQuery.trim(),
      category: reportCategory,
      target: reportTarget,
      status: reportStatus
    });
    try {
      const result = await api<ReportPage>(`/administration/reports/queue?${params}`);
      if (request !== reportRequest) return;
      syncReportDrafts(result.items);
      queue = result;
      requestedPage = result.page;
      reports = result.items;
      if (!reportQuery.trim() && !reportCategory && !reportTarget)
        openReportCount = scopeCounts.open;
      if (!reports.some((report) => report.id === expanded)) expanded = '';
      loaded.reports = true;
    } catch (error) {
      if (request === reportRequest)
        sectionErrors.reports = userErrorMessage(error, 'Could not load reports.');
    } finally {
      if (request === reportRequest) loading.reports = false;
    }
  }

  function can(capability: string): boolean {
    return hasAdminCapability(me?.capabilities, capability);
  }

  function directoryReason(app: App): string {
    return (directoryReasons[app.ref] ?? '').trim();
  }

  function hasDirectoryReason(app: App): boolean {
    return directoryReason(app).length >= 3;
  }

  function setDirectoryReason(app: App, value: string): void {
    directoryReasons = { ...directoryReasons, [app.ref]: value };
  }

  function sectionBadge(section: View): number | null {
    if (section === 'reports') return openReportCount;
    if (section === 'instances') return blocks.length;
    return null;
  }

  function showError(caught: unknown, fallback: string): void {
    notice = '';
    globalError = userErrorMessage(caught, fallback);
  }

  function syncReportDrafts(nextReports: Report[]): void {
    reportDrafts = Object.fromEntries(
      nextReports.map((report) => [
        report.id,
        reports.some((old) => old.id === report.id && reportChanged(old))
          ? reportDrafts[report.id]
          : { status: report.status, resolution: report.resolution ?? '' }
      ])
    );
    enforcementDrafts = Object.fromEntries(
      nextReports.map((report) => [
        report.id,
        enforcementDrafts[report.id] ?? {
          account_action: 'none',
          message_action: 'none',
          reason: ''
        }
      ])
    );
  }

  function applyReportUpdate(current: Report, updated: Report) {
    const merged = {
      ...updated,
      prior_reports: current.prior_reports,
      reporter_user: updated.reporter_user ?? current.reporter_user,
      subject_user: updated.subject_user ?? current.subject_user
    };
    reports = reports.map((entry) => (entry.id === current.id ? merged : entry));
    reportDrafts[current.id] = { status: updated.status, resolution: updated.resolution ?? '' };
    const wasClosed = closedReportStatuses.has(current.status);
    const isClosed = closedReportStatuses.has(updated.status);
    if (isClosed)
      enforcementDrafts[current.id] = {
        account_action: 'none',
        message_action: 'none',
        reason: ''
      };
    if (wasClosed !== isClosed) {
      openReportCount = Math.max(0, openReportCount + (isClosed ? -1 : 1));
    }
  }

  function reportSubjectRef(report: Report): string | null {
    if (report.target_type === 'user') return report.target_ref;
    const key = report.target_type === 'attachment' ? 'uploader_ref' : 'author_ref';
    const value = report.evidence[key];
    return typeof value === 'string' && value ? value : null;
  }

  function localReportSubject(report: Report): string | null {
    const subject = reportSubjectRef(report);
    if (!subject || !me || !subject.endsWith(`@${me.user.origin_domain}`)) return null;
    return subject;
  }

  function identityName(identity: ReportIdentity | null | undefined, fallback: string): string {
    return identity?.display_name?.trim() || identity?.username || fallback;
  }

  function identityContext(identity: ReportIdentity | null | undefined, fallback: string): string {
    return identity ? `${identity.handle} · ${identity.ref}` : fallback;
  }

  function reportAttachments(report: Report): ReportAttachmentMetadata[] {
    const value = report.evidence.attachments;
    const attachments = Array.isArray(value)
      ? value.filter(
          (item): item is ReportAttachmentMetadata =>
            typeof item === 'object' &&
            item !== null &&
            typeof (item as Record<string, unknown>).attachment_ref === 'string'
        )
      : [];
    const focusedRef = report.evidence.attachment_ref;
    const targetRef = report.target_type === 'attachment' ? report.target_ref : null;
    const attachmentRef =
      typeof focusedRef === 'string'
        ? focusedRef
        : typeof targetRef === 'string'
          ? targetRef
          : null;
    if (attachmentRef && !attachments.some((item) => item.attachment_ref === attachmentRef)) {
      attachments.push({
        attachment_ref: attachmentRef,
        uploader_ref:
          typeof report.evidence.uploader_ref === 'string'
            ? report.evidence.uploader_ref
            : undefined,
        filename:
          typeof report.evidence.filename === 'string' ? report.evidence.filename : undefined,
        content_type:
          typeof report.evidence.content_type === 'string'
            ? report.evidence.content_type
            : undefined,
        size: typeof report.evidence.size === 'number' ? report.evidence.size : undefined,
        encryption_mode:
          typeof report.evidence.attachment_encryption_mode === 'string'
            ? report.evidence.attachment_encryption_mode
            : undefined
      });
    }
    return attachments;
  }

  function isDisclosedReportAttachment(
    report: Report,
    attachment: ReportAttachmentMetadata
  ): boolean {
    return (
      report.encryption_mode === 'e2ee_user_disclosed' &&
      report.evidence.attachment_ref === attachment.attachment_ref &&
      typeof report.evidence.disclosed_attachment_ref === 'string'
    );
  }

  function reportAttachmentContentType(
    report: Report,
    attachment: ReportAttachmentMetadata
  ): string | null {
    const value = isDisclosedReportAttachment(report, attachment)
      ? report.evidence.disclosed_content_type
      : attachment.content_type;
    return typeof value === 'string' ? value : null;
  }

  function reportAttachmentPreviewRef(
    report: Report,
    attachment: ReportAttachmentMetadata
  ): string {
    const disclosed = report.evidence.disclosed_attachment_ref;
    return isDisclosedReportAttachment(report, attachment) && typeof disclosed === 'string'
      ? disclosed
      : attachment.attachment_ref;
  }

  function canAccessReportAttachment(
    report: Report,
    attachment: ReportAttachmentMetadata
  ): boolean {
    const previewRef = reportAttachmentPreviewRef(report, attachment);
    const contentType = reportAttachmentContentType(report, attachment);
    return Boolean(
      me &&
      previewRef.endsWith(`@${me.user.origin_domain}`) &&
      report.encryption_mode !== 'e2ee_metadata' &&
      contentType &&
      (report.encryption_mode !== 'e2ee_user_disclosed' ||
        !isDisclosedReportAttachment(report, attachment) ||
        report.evidence.disclosed_attachment_scan_status === 'clean') &&
      (isDisclosedReportAttachment(report, attachment) || attachment.encryption_mode !== 'e2ee')
    );
  }

  function canPreviewReportAttachment(
    report: Report,
    attachment: ReportAttachmentMetadata
  ): boolean {
    const contentType = reportAttachmentContentType(report, attachment);
    return Boolean(
      canAccessReportAttachment(report, attachment) &&
      contentType &&
      (contentType.startsWith('image/') ||
        contentType.startsWith('video/') ||
        contentType.startsWith('audio/'))
    );
  }

  function reportAttachmentPath(
    report: Report,
    attachment: ReportAttachmentMetadata,
    variant: 'original' | 'thumbnail_512' | 'poster'
  ): string {
    return `/api/v1/administration/reports/${encodeURIComponent(report.id)}/attachment/${variant}?attachment_ref=${encodeURIComponent(attachment.attachment_ref)}`;
  }

  async function downloadReportedAttachment(
    report: Report,
    attachment: ReportAttachmentMetadata
  ): Promise<void> {
    const key = `${report.id}:${attachment.attachment_ref}`;
    const contentType =
      reportAttachmentContentType(report, attachment) ?? 'application/octet-stream';
    const disclosedFilename = report.evidence.disclosed_filename;
    const filename =
      isDisclosedReportAttachment(report, attachment) && typeof disclosedFilename === 'string'
        ? disclosedFilename
        : attachment.filename || `reported-attachment-${attachment.attachment_ref}`;
    reportedAttachmentErrors = { ...reportedAttachmentErrors, [key]: '' };
    try {
      await downloadAuthenticatedMedia(
        { path: reportAttachmentPath(report, attachment, 'original'), contentType },
        filename
      );
    } catch (caught) {
      reportedAttachmentErrors = {
        ...reportedAttachmentErrors,
        [key]: userErrorMessage(caught, `Could not download ${filename}.`)
      };
    }
  }

  function hasEnforcementAction(report: Report): boolean {
    const draft = enforcementDrafts[report.id];
    return Boolean(
      draft &&
      draft.reason.trim().length >= 3 &&
      (draft.account_action !== 'none' || draft.message_action !== 'none')
    );
  }

  function userIsSuspended(user: User): boolean {
    return Boolean(
      user.disabled_at ||
      (user.suspended_until && new Date(user.suspended_until).getTime() > Date.now())
    );
  }

  function reportChanged(report: Report): boolean {
    const draft = reportDrafts[report.id];
    return Boolean(
      draft &&
      (draft.status !== report.status ||
        draft.resolution.trim() !== (report.resolution ?? '').trim())
    );
  }

  function photoDnaEvidence(report: Report, key: string): string | null {
    const value = report.evidence[key];
    return typeof value === 'string' && value.trim() ? value : null;
  }

  function photoDnaFlags(report: Report): PhotoDnaFlag[] {
    const value = report.evidence.match_flags;
    if (!Array.isArray(value)) return [];
    return value.flatMap((item) => {
      if (typeof item !== 'object' || item === null || Array.isArray(item)) return [];
      const candidate = item as Record<string, unknown>;
      if (typeof candidate.source !== 'string') return [];
      return [
        {
          source: candidate.source,
          violations: Array.isArray(candidate.violations)
            ? candidate.violations.filter((entry): entry is string => typeof entry === 'string')
            : [],
          match_distance:
            typeof candidate.match_distance === 'number' ? candidate.match_distance : null,
          match_id: typeof candidate.match_id === 'string' ? candidate.match_id : null
        }
      ];
    });
  }

  function clearFeedback(): void {
    globalError = '';
    notice = '';
  }

  async function loadSection(section: View): Promise<void> {
    if (!me) return;
    if (section === 'reports') return loadReports();
    loading[section] = true;
    sectionErrors[section] = undefined;
    try {
      if (
        section.startsWith('extension-') ||
        section === 'rtc' ||
        section === 'child-safety' ||
        section === 'public-pages'
      ) {
        /* These sections own their form and loading state. */
      } else if (section === 'overview') overview = await api('/administration/overview');
      else if (section === 'users') users = await api('/administration/users');
      else if (section === 'applications') apps = await api('/administration/applications');
      else if (section === 'instances') {
        [blocks, instanceStats] = await Promise.all([
          api<Block[]>('/administration/instances/blocks'),
          api<InstanceStats[]>('/administration/instances/statistics')
        ]);
      } else if (section === 'operators') operators = await api('/administration/operators');
      else audits = await api('/administration/audit');
      loaded[section] = true;
    } catch (caught) {
      sectionErrors[section] = userErrorMessage(caught, `Could not load ${section}.`);
    } finally {
      loading[section] = false;
    }
  }

  async function loadAdministration(): Promise<void> {
    identityLoading = true;
    globalError = '';
    try {
      me = await api<AdminIdentity>('/administration/@me');
      if (can('extensions.manage')) panes = await api<Pane[]>('/administration/extensions');
      await Promise.all(
        sections
          .filter((section) => hasAdminCapability(me?.capabilities, section.capability))
          .map((section) => loadSection(section.id))
      );
    } catch (caught) {
      globalError = userErrorMessage(
        caught,
        $t('ui_administration_is_unavailable_for_this_accoun_60f4dfa9')
      );
    } finally {
      identityLoading = false;
    }
  }

  async function selectView(next: View): Promise<void> {
    view = next;
    if (!loaded[next] && !loading[next]) await loadSection(next);
  }

  async function refreshCurrent(): Promise<void> {
    clearFeedback();
    if (view.startsWith('extension-')) {
      try {
        panes = await api<Pane[]>('/administration/extensions');
      } catch (error) {
        showError(error, 'Could not refresh extensions.');
      }
    } else if (view === 'public-pages') publicPagesRevision += 1;
    else await loadSection(view);
  }

  async function searchUsers(): Promise<void> {
    clearFeedback();
    loading.users = true;
    sectionErrors.users = undefined;
    try {
      users = await api<User[]>(`/administration/users?query=${encodeURIComponent(userQuery)}`);
      loaded.users = true;
    } catch (caught) {
      sectionErrors.users = userErrorMessage(caught, $t('ui_could_not_search_users_f5d53a80'));
    } finally {
      loading.users = false;
    }
  }

  async function patchUser(user: User): Promise<void> {
    const disabled = !userIsSuspended(user);
    if (
      !(await confirmDialog({
        title: disabled ? 'Ban account' : 'Restore account',
        message: `${disabled ? $t('ui_ban_520ed297') : $t('ui_restore_access_for_d81d3c37')} ${user.username}?`,
        confirmLabel: disabled ? 'Ban account' : 'Restore access',
        danger: disabled
      }))
    )
      return;
    if (busyAction) return;
    clearFeedback();
    busyAction = `user:${user.id}@${user.origin_domain}`;
    try {
      const updated = await api<User>(`/administration/users/${user.id}@${user.origin_domain}`, {
        method: 'PATCH',
        body: JSON.stringify({ disabled, reason: null })
      });
      users = users.map((entry) =>
        entry.id === user.id && entry.origin_domain === user.origin_domain ? updated : entry
      );
      notice = `${user.username} was ${disabled ? 'banned' : 'restored'}.`;
      await loadSection('overview');
    } catch (caught) {
      showError(caught, 'Could not update the account.');
    } finally {
      busyAction = '';
    }
  }

  async function patchUserAgeAssurance(
    user: User,
    ageAssuranceState: User['age_assurance_state']
  ): Promise<void> {
    if (ageAssuranceState === user.age_assurance_state) return;
    if (
      !(await confirmDialog({
        title: 'Update age assurance',
        message: `Set age assurance for ${user.username} to ${ageAssuranceState}? This changes access to age-restricted commands.`,
        confirmLabel: 'Update'
      }))
    )
      return;
    if (busyAction) return;
    clearFeedback();
    busyAction = `user:${user.id}@${user.origin_domain}`;
    try {
      const updated = await api<User>(`/administration/users/${user.id}@${user.origin_domain}`, {
        method: 'PATCH',
        body: JSON.stringify({ age_assurance_state: ageAssuranceState, reason: null })
      });
      users = users.map((entry) =>
        entry.id === user.id && entry.origin_domain === user.origin_domain ? updated : entry
      );
      notice = `${user.username} age assurance is now ${ageAssuranceState}.`;
    } catch (caught) {
      showError(caught, 'Could not update age assurance.');
    } finally {
      busyAction = '';
    }
  }

  async function patchApp(app: App): Promise<void> {
    if (!app.can_manage_state) return;
    const status = app.status === 'suspended' ? 'active' : 'suspended';
    if (
      !(await confirmDialog({
        title: status === 'suspended' ? 'Suspend application' : 'Activate application',
        message: `${status === 'suspended' ? $t('ui_suspend_4948e134') : $t('ui_activate_24433c70')} ${app.name}?`,
        confirmLabel: status === 'suspended' ? 'Suspend' : 'Activate',
        danger: status === 'suspended'
      }))
    )
      return;
    if (busyAction) return;
    clearFeedback();
    busyAction = `app:${app.ref}`;
    try {
      const updated = await api<{ status: string }>(
        `/administration/applications/${encodeURIComponent(app.ref)}`,
        { method: 'PATCH', body: JSON.stringify({ status, reason: null }) }
      );
      apps = apps.map((entry) =>
        entry.ref === app.ref ? { ...entry, status: updated.status } : entry
      );
      notice = `${app.name} is now ${updated.status}.`;
    } catch (caught) {
      showError(caught, 'Could not update the application.');
    } finally {
      busyAction = '';
    }
  }

  async function patchAppDirectory(app: App): Promise<void> {
    if (!app.can_manage_state) return;
    const reason = directoryReason(app);
    if (reason.length < 3) {
      showError(new Error($t('ui_enter_a_review_reason_with_at_least_3_charact_14a27137')), '');
      return;
    }
    const approved = !app.directory_approved;
    if (
      !(await confirmDialog({
        title: approved ? 'Approve application' : 'Remove from App Directory',
        message: `${approved ? $t('ui_approve_6007acbe') : $t('ui_remove_c3812fc4')} ${app.name} from the App Directory?`,
        confirmLabel: approved ? 'Approve' : 'Remove',
        danger: !approved
      }))
    )
      return;
    if (busyAction) return;
    clearFeedback();
    busyAction = `app-directory:${app.ref}`;
    try {
      const updated = await api<App>(
        `/administration/applications/${encodeURIComponent(app.ref)}/directory`,
        { method: 'PATCH', body: JSON.stringify({ approved, reason }) }
      );
      apps = apps.map((entry) => (entry.ref === app.ref ? updated : entry));
      setDirectoryReason(app, '');
      notice = `${app.name} is ${updated.directory_approved ? 'approved' : 'not approved'} for discovery.`;
    } catch (caught) {
      showError(caught, 'Could not update the directory approval.');
    } finally {
      busyAction = '';
    }
  }

  async function toggleAppDirectoryCollection(app: App, collection: string): Promise<void> {
    if (!app.can_manage_state) return;
    const reason = directoryReason(app);
    if (reason.length < 3) {
      showError(new Error($t('ui_enter_a_curation_reason_with_at_least_3_chara_7b65a4f3')), '');
      return;
    }
    const collections = app.directory_collections.includes(collection)
      ? app.directory_collections.filter((item) => item !== collection)
      : [...app.directory_collections, collection];
    clearFeedback();
    busyAction = `app-directory:${app.ref}`;
    try {
      const updated = await api<App>(
        `/administration/applications/${encodeURIComponent(app.ref)}/directory`,
        { method: 'PATCH', body: JSON.stringify({ collections, reason }) }
      );
      apps = apps.map((entry) => (entry.ref === app.ref ? updated : entry));
      setDirectoryReason(app, '');
      notice = `${app.name} directory collections updated.`;
    } catch (caught) {
      showError(caught, 'Could not update directory collections.');
    } finally {
      busyAction = '';
    }
  }

  async function patchReport(report: Report): Promise<void> {
    if (busyAction || loading.reports || !reportChanged(report)) return;
    clearFeedback();
    busyAction = `report:${report.id}`;
    try {
      const draft = reportDrafts[report.id] ?? {
        status: report.status,
        resolution: report.resolution ?? ''
      };
      const updated = await api<Report>(`/administration/reports/${report.id}`, {
        method: 'PATCH',
        body: JSON.stringify({
          status: draft.status,
          resolution: draft.resolution.trim() || null
        })
      });
      applyReportUpdate(report, updated);
      notice = $t('reports_saved', { id: report.id, status: $t('reports_' + updated.status) });
      await Promise.all([loadReports(), can('admin.read') && loadSection('overview')]);
    } catch (caught) {
      showError(caught, 'Could not update the report.');
    } finally {
      busyAction = '';
    }
  }

  async function enforceReport(report: Report): Promise<void> {
    if (busyAction || loading.reports || closedReportStatuses.has(report.status)) return;
    const draft = enforcementDrafts[report.id];
    const subject = reportSubjectRef(report);
    if (!draft || !subject || !hasEnforcementAction(report)) return;
    const selected = [
      accountActionOptions.find((option) => option.value === draft.account_action)?.label,
      messageActionOptions.find((option) => option.value === draft.message_action)?.label
    ].filter((label) => label && !label.startsWith('No ') && label !== 'Keep messages');
    if (
      !(await confirmDialog({
        title: 'Apply enforcement action',
        message: `Apply to ${identityName(report.subject_user, subject)} (${identityContext(report.subject_user, subject)})?\n\n${selected.join('\n')}${
          draft.message_action === 'none' ? '' : $t('ui_message_deletion_cannot_be_undone_68e73d30')
        }`,
        confirmLabel: 'Apply action',
        danger: true
      }))
    )
      return;
    if (busyAction || loading.reports || closedReportStatuses.has(report.status)) return;
    clearFeedback();
    busyAction = `enforce:${report.id}`;
    try {
      const result = await api<EnforcementResponse>(
        `/administration/reports/${report.id}/actions`,
        {
          method: 'POST',
          body: JSON.stringify({
            account_action: draft.account_action,
            message_action: draft.message_action,
            reason: draft.reason.trim()
          })
        }
      );
      applyReportUpdate(report, result.report);
      const deleted = result.enforcement.messages_deleted;
      const accountResult = result.enforcement.banned
        ? `Account banned.${result.enforcement.guild_memberships_removed ? ` Removed from ${result.enforcement.guild_memberships_removed} local guild(s).` : ''}`
        : result.enforcement.suspended_until
          ? `Account suspended until ${new Date(result.enforcement.suspended_until).toLocaleString()}.`
          : '';
      const remoteResult = result.enforcement.messages_requiring_remote_action
        ? ` ${result.enforcement.messages_requiring_remote_action} message(s) require remote moderation.`
        : '';
      notice =
        `${accountResult}${deleted ? ` ${deleted} message(s) deleted.` : ''}${remoteResult}`.trim();
      const refreshes = [loadReports()];
      if (can('admin.read')) refreshes.push(loadSection('overview'), loadSection('users'));
      if (can('audit.read')) refreshes.push(loadSection('audit'));
      await Promise.all(refreshes);
    } catch (caught) {
      showError(caught, 'Could not apply the report enforcement action.');
    } finally {
      busyAction = '';
    }
  }

  async function addBlock(): Promise<void> {
    if (!blockDomain.trim()) return;
    clearFeedback();
    busyAction = 'block:add';
    try {
      await api('/administration/instances/blocks', {
        method: 'PUT',
        body: JSON.stringify({
          domain: blockDomain.trim(),
          level: blockLevel,
          include_subdomains: blockSubdomains,
          reason: blockReason.trim() || null
        })
      });
      blockDomain = '';
      blockReason = '';
      blockSubdomains = false;
      notice = $t('ui_federation_policy_updated_02ff654d');
      await Promise.all([loadSection('instances'), loadSection('overview')]);
    } catch (caught) {
      showError(caught, 'Could not update federation policy.');
    } finally {
      busyAction = '';
    }
  }

  async function removeBlock(domain: string): Promise<void> {
    if (
      !(await confirmDialog({
        title: 'Remove federation block',
        message: `Remove the block for ${domain}?`,
        confirmLabel: 'Remove block',
        danger: true
      }))
    )
      return;
    if (busyAction) return;
    clearFeedback();
    busyAction = `block:${domain}`;
    try {
      await api(`/administration/instances/blocks/${encodeURIComponent(domain)}`, {
        method: 'DELETE'
      });
      blocks = blocks.filter((entry) => entry.domain !== domain);
      notice = `Federation policy for ${domain} was removed.`;
      await loadSection('overview');
    } catch (caught) {
      showError(caught, 'Could not remove federation policy.');
    } finally {
      busyAction = '';
    }
  }

  async function addOperator(): Promise<void> {
    if (!operatorRef.trim()) return;
    clearFeedback();
    busyAction = 'operator:add';
    try {
      await api('/administration/operators', {
        method: 'POST',
        body: JSON.stringify({ user_ref: operatorRef.trim(), role: operatorRole })
      });
      operatorRef = '';
      notice = $t('ui_administrative_role_granted_54987673');
      await loadSection('operators');
    } catch (caught) {
      showError(caught, 'Could not grant the role.');
    } finally {
      busyAction = '';
    }
  }

  async function removeOperator(operator: Operator): Promise<void> {
    if (operator.role === 'owner') return;
    if (
      !(await confirmDialog({
        title: 'Revoke role',
        message: `Revoke ${operator.role.replaceAll('_', ' ')} from ${operator.user.username}?`,
        confirmLabel: 'Revoke role',
        danger: true
      }))
    )
      return;
    if (busyAction) return;
    clearFeedback();
    busyAction = `operator:${operator.id}`;
    try {
      await api(`/administration/operators/${operator.id}`, { method: 'DELETE' });
      operators = operators.filter((entry) => entry.id !== operator.id);
      notice = `Role revoked from ${operator.user.username}.`;
    } catch (caught) {
      showError(caught, 'Could not revoke the role.');
    } finally {
      busyAction = '';
    }
  }

  onMount(() => {
    void loadAdministration();
    const reportRefresh = window.setInterval(() => {
      if (
        view === 'reports' &&
        me &&
        !loading.reports &&
        !expanded &&
        !busyAction &&
        !document.hidden
      ) {
        void loadSection('reports');
      }
    }, 15_000);
    return () => {
      clearTimeout(searchTimer);
      window.clearInterval(reportRefresh);
    };
  });
</script>

<Toast message={notice} onDismiss={() => (notice = '')} />

<svelte:head><title>{$t('ui_instance_administration_kaede_chat_179586fc')}</title></svelte:head>

<main class="admin-shell">
  <aside class="sidebar">
    <div class="sidebar-top">
      <a class="back-link" href={resolve('settings')}>
        <Icon name="arrow-left" size={18} />
        <span>{$t('ui_user_settings_2b363e87')}</span>
      </a>
      <div class="instance-label">
        <span>{$t('ui_instance_control_5d9f5c05')}</span>
        <h1>{$t('ui_administration_4b42c669')}</h1>
      </div>
      {#if me}
        <div class="identity">
          <div class="identity-avatar">
            {(me.user.display_name ?? me.user.username)[0].toUpperCase()}
          </div>
          <div>
            <strong>{me.user.display_name ?? me.user.username}</strong>
            <small>{me.roles.map((role) => role.replaceAll('_', ' ')).join(' · ')}</small>
          </div>
        </div>
      {/if}
    </div>

    <nav aria-label={$t('ui_administration_sections_deaacf99')}>
      {#each visibleSections as section (section.id)}
        <button
          type="button"
          class:active={view === section.id}
          aria-current={view === section.id ? 'page' : undefined}
          onclick={() => void selectView(section.id)}
        >
          <Icon name={section.icon} size={19} />
          <span>{section.label}</span>
          {#if (sectionBadge(section.id) ?? 0) > 0}
            <small class="nav-badge">{sectionBadge(section.id)}</small>
          {/if}
        </button>
      {/each}
    </nav>

    <div class="sidebar-footer">
      <span class="status-dot"></span>
      <span>{$t('ui_authenticated_with_your_user_session_02177c9d')}</span>
    </div>
  </aside>

  <section class="content">
    <div class="content-inner">
      <header class="page-header">
        <div>
          <span class="eyebrow">{$t('ui_instance_control_center_a14905d6')}</span>
          <h2>{activeSection.label}</h2>
          <p>{activeSection.description}</p>
        </div>
        <div class="header-actions">
          <button
            type="button"
            class="icon-button"
            aria-label={`Refresh ${activeSection.label}`}
            title={`Refresh ${activeSection.label}`}
            disabled={loading[view] || identityLoading || !!busyAction}
            onclick={() => void refreshCurrent()}>↻</button
          >
          <a
            class="icon-button"
            href={resolve('home')}
            aria-label={$t('ui_close_administration_d6def969')}>×</a
          >
        </div>
      </header>

      {#if globalError}<div class="feedback error" role="alert">{globalError}</div>{/if}
      {#if notice && view !== 'reports'}<div class="feedback success" role="status">
          {notice}
        </div>{/if}

      {#if identityLoading}
        <section class="state-card" aria-live="polite">
          <span class="spinner"></span>
          <div>
            <h3>{$t('ui_loading_administration_0c4f7692')}</h3>
            <p>{$t('ui_checking_your_roles_and_instance_data_2512ca19')}</p>
          </div>
        </section>
      {:else if !me}
        <section class="state-card error-state">
          <Icon name="shield" size={30} />
          <div>
            <h3>{$t('ui_administration_unavailable_78a6757f')}</h3>
            <p>{globalError || $t('ui_this_account_does_not_have_administrative_acc_a81faf8d')}</p>
          </div>
        </section>
      {:else if sectionErrors[view]}
        <section class="state-card error-state" role="alert">
          <Icon name="shield" size={28} />
          <div>
            <h3>{$t('ui_this_section_could_not_load_c86f34da')}</h3>
            <p>{sectionErrors[view]}</p>
          </div>
          <button type="button" class="secondary-button" onclick={() => void refreshCurrent()}
            >{$t('ui_try_again_d8b8392e')}</button
          >
        </section>
      {:else if loading[view] && !loaded[view]}
        <section class="state-card" aria-live="polite">
          <span class="spinner"></span>
          <div>
            <h3>
              {$t('ui_loading_value0_e87d0f13', {
                value0: String(activeSection.label.toLowerCase())
              })}
            </h3>
            <p>{$t('ui_fetching_the_latest_instance_data_19146c34')}</p>
          </div>
        </section>
      {:else if activePane}
        {#key activePane}
          {#if activePane.presets}
            <ShoppingAdmin pane={activePane} />
          {:else}
            <VendorPane pane={activePane} />
          {/if}
        {/key}
      {:else if view === 'rtc'}
        <RTCSettings />
      {:else if view === 'public-pages'}
        {#key publicPagesRevision}
          <PublicPagesAdmin
            onOpenReports={can('reports.read') ? () => void selectView('reports') : undefined}
          />
        {/key}
      {:else if view === 'overview'}
        <div class="metrics">
          {#each overviewCards as [key, label, description] (key)}
            <article class:attention={key === 'open_reports' && (overview[key] ?? 0) > 0}>
              <div class="metric-heading">
                <span>{label}</span>{#if key === 'open_reports'}<Icon
                    name="shield"
                    size={18}
                  />{/if}
              </div>
              <strong>{(overview[key] ?? 0).toLocaleString()}</strong>
              <p>{description}</p>
            </article>
          {/each}
        </div>
        {#if overview.media_logical_bytes !== undefined}
          {@const saved = overview.media_logical_bytes - overview.media_stored_bytes}
          <section class="panel storage-summary">
            <h3>{$t('admin_storage_title')}</h3>
            <p>{$t('admin_storage_description')}</p>
            <dl>
              <div>
                <dt>{$t('admin_storage_logical')}</dt>
                <dd>{storageSize(overview.media_logical_bytes)}</dd>
              </div>
              <div>
                <dt>{$t('admin_storage_stored')}</dt>
                <dd>{storageSize(overview.media_stored_bytes)}</dd>
              </div>
              <div>
                <dt>{$t('admin_storage_saved')}</dt>
                <dd>{storageSize(saved)}</dd>
              </div>
              <div>
                <dt>{$t('admin_storage_duplicates')}</dt>
                <dd>{overview.media_duplicate_count.toLocaleString()}</dd>
              </div>
            </dl>
          </section>
        {/if}
        <section class="panel access-panel">
          <div class="panel-icon"><Icon name="key" size={24} /></div>
          <div>
            <h3>{$t('ui_administrative_access_is_scoped_and_auditable_db2fa516')}</h3>
            <p>{$t('ui_your_browser_uses_your_normal_kaede_session_o_89c6c56c')}</p>
          </div>
        </section>
      {:else if view === 'users'}
        <section class="panel">
          <form
            class="toolbar search-toolbar"
            onsubmit={(event) => {
              event.preventDefault();
              void searchUsers();
            }}
          >
            <label class="search-field">
              <Icon name="search" size={19} />
              <input
                bind:value={userQuery}
                aria-label={$t('ui_search_local_usernames_100a7d88')}
                placeholder={$t('ui_search_local_usernames_100a7d88')}
              />
            </label>
            <button type="submit" class="primary-button" disabled={loading.users}
              >{$t('ui_search_49c266ba')}</button
            >
          </form>
          {#if users.length === 0}
            <div class="empty-state">
              <Icon name="users" size={28} />
              <h3>{$t('ui_no_local_users_found_94352f6a')}</h3>
              <p>{$t('ui_try_a_different_username_or_clear_the_search__54614f07')}</p>
            </div>
          {:else}
            <div class="data-list">
              {#each users as user (`${user.id}@${user.origin_domain}`)}
                <article class="data-row">
                  <div class="row-avatar">
                    {(user.display_name ?? user.username)[0].toUpperCase()}
                  </div>
                  <div class="row-main">
                    <strong>{user.display_name ?? user.username}</strong>
                    <small
                      >@{user.username} · {user.id}@{user.origin_domain} · {user.account_type ??
                        'human'}</small
                    >
                  </div>
                  <span class:danger-badge={userIsSuspended(user)} class="badge"
                    >{user.disabled_at
                      ? $t('ui_banned_05eb2107')
                      : userIsSuspended(user)
                        ? `Suspended until ${new Date(user.suspended_until!).toLocaleString()}`
                        : $t('ui_active_92340695')}</span
                  >
                  {#if can('users.manage') && (user.account_type ?? 'human') === 'human'}
                    <label class="age-assurance-control">
                      <span class="sr-only"
                        >{$t('ui_age_assurance_for_value0_cb69de11', {
                          value0: String(user.username)
                        })}</span
                      >
                      <select
                        value={user.age_assurance_state}
                        disabled={busyAction === `user:${user.id}@${user.origin_domain}`}
                        onchange={(event) =>
                          void patchUserAgeAssurance(
                            user,
                            event.currentTarget.value as User['age_assurance_state']
                          )}
                      >
                        <option value="unknown">{$t('ui_age_unknown_0f9f75f1')}</option>
                        <option value="adult">{$t('ui_verified_adult_9820090d')}</option>
                        <option value="minor">{$t('ui_verified_minor_7abbad37')}</option>
                      </select>
                    </label>
                  {/if}
                  {#if can('users.manage') && (user.account_type ?? 'human') === 'human'}
                    <button
                      type="button"
                      class:danger-button={!userIsSuspended(user)}
                      class:secondary-button={userIsSuspended(user)}
                      disabled={busyAction === `user:${user.id}@${user.origin_domain}`}
                      onclick={() => void patchUser(user)}
                      >{userIsSuspended(user)
                        ? $t('ui_restore_access_4ba2fb20')
                        : $t('ui_ban_permanently_394212ab')}</button
                    >
                  {/if}
                </article>
              {/each}
            </div>
          {/if}
        </section>
      {:else if view === 'applications'}
        <section class="panel">
          <div class="panel-intro">
            <Icon name="sparkles" size={22} />
            <p>{$t('ui_suspending_an_application_immediately_suspend_de60bca4')}</p>
          </div>
          {#if apps.length === 0}
            <div class="empty-state">
              <Icon name="sparkles" size={28} />
              <h3>{$t('ui_no_applications_62a5da4b')}</h3>
              <p>{$t('ui_applications_registered_on_this_instance_or_l_fdaae04f')}</p>
            </div>
          {:else}
            <div class="data-list">
              {#each apps as app (app.ref)}
                <article class="data-row">
                  <div class="row-avatar app-avatar"><Icon name="sparkles" size={20} /></div>
                  <div class="row-main">
                    <strong>{app.name}</strong><small
                      >{$t('ui_value0_team_value1_updated_value2_value3_e02e9da4', {
                        value0: String(app.ref),
                        value1: String(app.team_ref),
                        value2: String(new Date(app.updated_at).toLocaleString()),
                        value3: String(
                          app.can_manage_state ? '' : ` · state managed by ${app.state_authority}`
                        )
                      })}</small
                    >
                  </div>
                  <span class:danger-badge={app.status === 'suspended'} class="badge"
                    >{app.status}</span
                  >
                  {#if can('bots.manage')}
                    {#if app.directory_enabled}
                      <label class="directory-review-reason">
                        <span>{$t('ui_directory_review_reason_de6f4781')}</span>
                        <input
                          value={directoryReasons[app.ref] ?? ''}
                          minlength="3"
                          maxlength="500"
                          placeholder={$t('ui_required_for_approval_and_curation_b4b637af')}
                          disabled={!app.can_manage_state ||
                            busyAction === `app-directory:${app.ref}`}
                          aria-describedby={`directory-reason-help-${app.ref}`}
                          oninput={(event) => setDirectoryReason(app, event.currentTarget.value)}
                        />
                        <small id={`directory-reason-help-${app.ref}`}
                          >{$t('ui_at_least_3_characters_stored_in_the_audit_log_b23bcb3e')}</small
                        >
                      </label>
                      {#each directoryCollections as collection (collection[0])}
                        <button
                          type="button"
                          class:secondary-button={!app.directory_collections.includes(
                            collection[0]
                          )}
                          disabled={!app.can_manage_state ||
                            !hasDirectoryReason(app) ||
                            busyAction === `app-directory:${app.ref}`}
                          title={!hasDirectoryReason(app)
                            ? $t('ui_enter_a_directory_review_reason_first_aaf19345')
                            : undefined}
                          aria-pressed={app.directory_collections.includes(collection[0])}
                          onclick={() => void toggleAppDirectoryCollection(app, collection[0])}
                          >{collection[1]}</button
                        >
                      {/each}
                      <button
                        type="button"
                        class:secondary-button={!app.directory_approved}
                        class:danger-button={app.directory_approved}
                        disabled={!app.can_manage_state ||
                          !hasDirectoryReason(app) ||
                          busyAction === `app-directory:${app.ref}`}
                        title={!hasDirectoryReason(app)
                          ? $t('ui_enter_a_directory_review_reason_first_aaf19345')
                          : undefined}
                        onclick={() => void patchAppDirectory(app)}
                        >{app.directory_approved
                          ? $t('ui_remove_listing_2063d5a7')
                          : $t('ui_approve_listing_ac630df2')}</button
                      >
                    {/if}
                    <button
                      type="button"
                      class:danger-button={app.status !== 'suspended'}
                      class:secondary-button={app.status === 'suspended'}
                      disabled={!app.can_manage_state || busyAction === `app:${app.ref}`}
                      title={app.can_manage_state
                        ? undefined
                        : `Application state is managed by ${app.state_authority}.`}
                      onclick={() => void patchApp(app)}
                      >{app.status === 'suspended'
                        ? $t('ui_activate_24433c70')
                        : $t('ui_suspend_4948e134')}</button
                    >
                  {/if}
                </article>
              {/each}
            </div>
          {/if}
        </section>
      {:else if view === 'child-safety'}
        <ChildSafetyQueue capabilities={me?.capabilities ?? []} />
      {:else if view === 'reports'}
        <section class="report-controls" bind:this={queueControls}>
          <div class="queue-line">
            <div class="segmented" aria-label={$t('ui_report_filter_8908b6f8')}>
              {#each scopes as scope (scope)}
                <button
                  type="button"
                  class:active={reportFilter === scope}
                  aria-pressed={reportFilter === scope}
                  disabled={!!busyAction}
                  onclick={() => reportFilter !== scope && changeScope(scope)}
                >
                  {$t('reports_' + scope)} <span>{scopeCounts[scope]}</span>
                </button>
              {/each}
            </div>
            {#if filtered}<button
                type="button"
                class="secondary-button"
                disabled={!!busyAction}
                onclick={resetFilters}>{$t('reports_reset')}</button
              >{/if}
          </div>
          <label class="search-field">
            <Icon name="search" size={19} />
            <input
              type="search"
              maxlength="150"
              disabled={!!busyAction}
              aria-label={$t('reports_search')}
              placeholder={$t('reports_search')}
              value={reportQuery}
              oninput={(event) => {
                reportQuery = event.currentTarget.value;
                changeQueue(1, true);
              }}
            />
          </label>
          <div class="queue-options">
            <label
              >{reportFilter === 'closed' ? $t('reports_outcome') : $t('ui_status_920e413c')}
              <select
                disabled={!!busyAction}
                bind:value={reportStatus}
                onchange={async () => {
                  await tick();
                  changeQueue();
                }}
              >
                <option value="">{$t('reports_any')}</option>
                {#each availableStatuses as status (status)}
                  <option value={status}
                    >{$t('reports_' + status)} ({queue.counts[status] ?? 0})</option
                  >
                {/each}
              </select>
            </label>
            <label
              >{$t('reports_category')}
              <select
                disabled={!!busyAction}
                bind:value={reportCategory}
                onchange={async () => {
                  await tick();
                  changeQueue();
                }}
              >
                <option value="">{$t('reports_any')}</option>
                {#each categories as category (category)}<option value={category}
                    >{$t('reports_' + category)}</option
                  >{/each}
              </select>
            </label>
            <label
              >{$t('ui_target_978354db')}
              <select
                disabled={!!busyAction}
                bind:value={reportTarget}
                onchange={async () => {
                  await tick();
                  changeQueue();
                }}
              >
                <option value="">{$t('reports_any')}</option>
                {#each targets as target (target)}<option value={target}
                    >{$t('reports_' + target)}</option
                  >{/each}
              </select>
            </label>
            <label
              >{$t('ui_sort_bec69036')}
              <select
                disabled={!!busyAction}
                bind:value={reportSort}
                onchange={async () => {
                  await tick();
                  changeQueue();
                }}
              >
                {#if reportFilter === 'closed'}<option value="resolved"
                    >{$t('reports_recent')}</option
                  >{/if}
                <option value="newest">{$t('tracker_newest')}</option>
                <option value="oldest">{$t('tracker_oldest')}</option>
                <option value="updated">{$t('reports_updated')}</option>
              </select>
            </label>
          </div>
        </section>
        {#snippet pagination()}
          <div class="queue-line results">
            <span role="status"
              >{loading.reports
                ? $t('reports_loading')
                : $t('reports_range', {
                    start: queue.total ? (queue.page - 1) * queue.size + 1 : 0,
                    end: Math.min(queue.page * queue.size, queue.total),
                    total: queue.total
                  })}</span
            >
            {#if pageCount > 1}
              <div class="page-buttons">
                <button
                  class="secondary-button"
                  disabled={!!busyAction || loading.reports || queue.page <= 1}
                  onclick={() => changeQueue(queue.page - 1)}>{$t('reports_previous')}</button
                >
                <span>{queue.page} / {pageCount}</span>
                <button
                  class="secondary-button"
                  disabled={!!busyAction || loading.reports || queue.page >= pageCount}
                  onclick={() => changeQueue(queue.page + 1)}>{$t('reports_next')}</button
                >
              </div>
            {/if}
          </div>
        {/snippet}
        {@render pagination()}
        {#if reports.length === 0 && !loading.reports}
          <section class="empty-state panel">
            <Icon name="shield" size={28} />
            <h3>
              {filtered ? $t('reports_none') : $t('reports_empty_' + reportFilter)}
            </h3>
            {#if filtered}<button
                class="secondary-button"
                disabled={!!busyAction}
                onclick={resetFilters}>{$t('reports_reset')}</button
              >{/if}
          </section>
        {:else}
          <div class="report-list" aria-busy={loading.reports}>
            {#each reports as report, index (report.id)}
              {@const closed = closedReportStatuses.has(report.status)}
              {@const date = new Date(reportDate(report))}
              {@const month = reportMonth(report)}
              {#if reportFilter === 'closed' && (!index || month !== reportMonth(reports[index - 1]))}
                <h3 class="month">{month}</h3>
              {/if}
              <article class="report-card" class:expanded={expanded === report.id}>
                <button
                  class="case-summary"
                  type="button"
                  aria-expanded={expanded === report.id}
                  disabled={!!busyAction || loading.reports}
                  onclick={() => (expanded = expanded === report.id ? '' : report.id)}
                >
                  <span class="summary-main">
                    <span class="case-tags">
                      <span
                        class="case-status"
                        class:closed
                        class:false-report={report.status === 'false_report'}
                        >{$t('reports_' + report.status)}</span
                      >
                      <strong>{$t('reports_' + report.category)}</strong>
                      <small>{$t('reports_' + report.target_type)} · #{report.id}</small>
                    </span>
                    <span class="people"
                      >{identityName(
                        report.subject_user,
                        reportSubjectRef(report) ?? report.target_ref
                      )}
                      <small>
                        · {$t('ui_reporter_ed738fe8')}
                        {report.source === 'guest'
                          ? $t('reports_guest')
                          : identityName(report.reporter_user, report.reporter_ref ?? '—')}</small
                      ></span
                    >
                    {#if report.resolution || report.description}
                      <span class="preview">{report.resolution || report.description}</span>
                    {/if}
                  </span>
                  <span class="case-side">
                    <time datetime={reportDate(report)}
                      >{reportSort === 'resolved' && report.resolved_at
                        ? $t('reports_closed_date')
                        : reportSort === 'updated'
                          ? $t('reports_modified')
                          : $t('reports_filed')}
                      {date.toLocaleDateString()}</time
                    >
                    <span class="case-link"
                      >{expanded === report.id
                        ? $t('reports_hide')
                        : closed
                          ? $t('reports_details')
                          : $t('reports_review')}
                      <Icon
                        name={expanded === report.id ? 'chevron-down' : 'chevron-right'}
                        size={16}
                      /></span
                    >
                  </span>
                </button>
                {#if expanded === report.id}
                  <div class="case-history">
                    <span>{$t('reports_filed')} {new Date(report.created_at).toLocaleString()}</span
                    >
                    {#if report.resolved_at}<span
                        >{$t('reports_closed_date')}
                        {new Date(report.resolved_at).toLocaleString()}</span
                      >{/if}
                    {#if report.resolution}<p>
                        <strong>{$t('ui_internal_resolution_note_188c05e1')}</strong>
                        {report.resolution}
                      </p>{/if}
                    {#if report.encryption_mode?.startsWith('e2ee')}<small
                        >{$t('ui_encrypted_message_evidence_is_shown_only_when_15c2dfa5')}</small
                      >{/if}
                  </div>
                  <div class="report-grid">
                    <dl>
                      <div>
                        <dt>{$t('ui_target_978354db')}</dt>
                        <dd>{report.target_type} · {report.target_ref}</dd>
                      </div>
                      <div>
                        <dt>{$t('ui_reporter_ed738fe8')}</dt>
                        <dd class="report-identity">
                          <strong>
                            {identityName(
                              report.reporter_user,
                              report.source === 'photodna'
                                ? 'PhotoDNA scanner'
                                : report.source === 'guest'
                                  ? $t('reports_guest')
                                  : 'Unknown reporter'
                            )}
                          </strong>
                          {#if report.source !== 'photodna' && report.source !== 'guest'}<small>
                              {identityContext(
                                report.reporter_user,
                                report.reporter_ref ?? 'Identity unavailable'
                              )}
                            </small>{/if}
                        </dd>
                      </div>
                      {#if typeof report.evidence.public_url === 'string'}<div>
                          <dt>{$t('reports_public_page')}</dt>
                          <dd>
                            <a href={report.evidence.public_url} target="_blank" rel="noopener"
                              >{report.evidence.public_url}</a
                            >
                          </dd>
                        </div>{/if}
                      {#if report.subject_user || reportSubjectRef(report)}<div>
                          <dt>{$t('ui_reported_user_b4f2b206')}</dt>
                          <dd class="report-identity">
                            <strong>
                              {identityName(
                                report.subject_user,
                                reportSubjectRef(report) ?? 'Unknown user'
                              )}
                            </strong>
                            <small>
                              {identityContext(
                                report.subject_user,
                                reportSubjectRef(report) ?? 'Identity unavailable'
                              )}
                            </small>
                            {#if report.prior_reports}
                              {@const total = Object.values(report.prior_reports).reduce(
                                (sum, count) => sum + count,
                                0
                              )}
                              <div class="prior-reports">
                                {#if total}
                                  <strong>{$t('reports_prior')} <span>{total}</span></strong>
                                  {#each ['action_taken', 'open', 'closed_no_action', 'duplicate', 'false_report'] as outcome (outcome)}
                                    {@const count = report.prior_reports[outcome]}
                                    {#if count || outcome === 'action_taken'}
                                      <span>{$t('reports_' + outcome)} <b>{count}</b></span>
                                    {/if}
                                  {/each}
                                {:else}
                                  {$t('reports_no_prior')}
                                {/if}
                              </div>
                            {/if}
                          </dd>
                        </div>{/if}
                      <div>
                        <dt>{$t('ui_evidence_mode_51a56731')}</dt>
                        <dd>
                          {report.encryption_mode?.replaceAll('_', ' ') ??
                            $t('ui_metadata_only_1878533c')}
                        </dd>
                      </div>
                      {#if report.assigned_admin_ref}<div>
                          <dt>{$t('ui_assigned_8191888d')}</dt>
                          <dd>{report.assigned_admin_ref}</dd>
                        </div>{/if}
                    </dl>
                    <div class="report-body">
                      <p>{report.description ?? $t('ui_no_reporter_note_was_provided_88bbb541')}</p>
                      {#if (report.target_type === 'attachment' || reportAttachments(report).length) && report.source !== 'photodna'}
                        <div class="safety-note attachment-evidence-note">
                          <Icon name="image" size={19} />
                          <span>
                            {$t('ui_this_report_covers_the_complete_message_and_i_276e23e7')}
                          </span>
                        </div>
                        {#if reportAttachments(report).length}
                          {#each reportAttachments(report) as attachment (attachment.attachment_ref)}
                            {@const contentType = reportAttachmentContentType(report, attachment)}
                            {@const accessible = canAccessReportAttachment(report, attachment)}
                            {@const attachmentError =
                              reportedAttachmentErrors[`${report.id}:${attachment.attachment_ref}`]}
                            <section class="reported-attachment">
                              <dl class="match-metadata">
                                {#each [[$t('ui_attachment_040d2b36'), attachment.attachment_ref], [$t('ui_uploader_29ca9741'), attachment.uploader_ref], [$t('ui_filename_971b9742'), attachment.filename], [$t('ui_content_type_6f51cb04'), attachment.content_type], [$t('ui_size_1af85190'), attachment.size], [$t('ui_encryption_82f4e719'), attachment.encryption_mode]] as [label, value] (label)}
                                  {#if typeof value === 'string' || typeof value === 'number'}
                                    <div>
                                      <dt>{label}</dt>
                                      <dd>
                                        {typeof value === 'number' ? value.toLocaleString() : value}
                                      </dd>
                                    </div>
                                  {/if}
                                {/each}
                              </dl>
                              {#if canPreviewReportAttachment(report, attachment) && contentType}
                                <div class="report-attachment-preview">
                                  {#if contentType.startsWith('image/')}
                                    <img
                                      use:authenticatedMedia={{
                                        path: reportAttachmentPath(
                                          report,
                                          attachment,
                                          'thumbnail_512'
                                        ),
                                        contentType
                                      }}
                                      alt={attachment.filename
                                        ? `Reported attachment: ${attachment.filename}`
                                        : $t('ui_reported_attachment_preview_c0d5978c')}
                                    />
                                  {:else if contentType.startsWith('video/')}
                                    <VideoPlayer
                                      authenticated={{
                                        path: reportAttachmentPath(report, attachment, 'original'),
                                        contentType
                                      }}
                                      maxWidth={680}
                                      maxHeight={420}
                                      radius="10px"
                                      label={attachment.filename ?? ''}
                                    />
                                  {:else}
                                    <audio
                                      use:authenticatedMedia={{
                                        path: reportAttachmentPath(report, attachment, 'original'),
                                        contentType
                                      }}
                                      controls
                                      preload="metadata"
                                    ></audio>
                                  {/if}
                                  <small>
                                    {$t(
                                      'ui_restricted_value0_successful_access_is_record_c982762b',
                                      {
                                        value0: String(
                                          isDisclosedReportAttachment(report, attachment)
                                            ? 'reporter-disclosed plaintext evidence'
                                            : 'preview'
                                        )
                                      }
                                    )}
                                  </small>
                                </div>
                              {:else if isDisclosedReportAttachment(report, attachment)}
                                <small class="disclosure-note">
                                  {report.evidence.disclosed_attachment_scan_status ===
                                  'quarantined'
                                    ? $t(
                                        'ui_the_disclosed_copy_was_quarantined_after_a_sa_1719e4b1'
                                      )
                                    : report.evidence.disclosed_attachment_scan_status ===
                                          'infected' ||
                                        report.evidence.disclosed_attachment_scan_status ===
                                          'rejected'
                                      ? $t(
                                          'ui_the_disclosed_copy_failed_safety_validation_a_368cd349'
                                        )
                                      : report.evidence.disclosed_attachment_scan_status ===
                                          'failed'
                                        ? $t(
                                            'ui_the_disclosed_copy_could_not_be_processed_fol_f8b94c4f'
                                          )
                                        : report.evidence.disclosed_attachment_scan_status ===
                                            'clean'
                                          ? $t(
                                              'ui_this_evidence_type_cannot_be_shown_inline_dow_2242a0ef'
                                            )
                                          : $t(
                                              'ui_the_disclosed_evidence_is_being_scanned_reloa_239e583a'
                                            )}
                                </small>
                              {:else if report.encryption_mode === 'e2ee_metadata' || attachment.encryption_mode === 'e2ee'}
                                <small class="disclosure-note">
                                  {$t('ui_encrypted_attachment_metadata_only_no_decrypt_541c1fb9')}
                                </small>
                              {:else if !accessible}
                                <small class="disclosure-note">
                                  {$t('ui_preview_unavailable_here_remote_attachments_m_50af80a0')}
                                </small>
                              {/if}
                              {#if accessible}
                                <div class="reported-attachment-actions">
                                  <button
                                    type="button"
                                    class="secondary-button"
                                    onclick={() =>
                                      void downloadReportedAttachment(report, attachment)}
                                    >{$t('ui_download_original_9f82c2f9')}</button
                                  >
                                </div>
                              {/if}
                              {#if attachmentError}<p class="form-error" role="alert">
                                  {attachmentError}
                                </p>{/if}
                              {#if isDisclosedReportAttachment(report, attachment)}
                                <dl class="match-metadata disclosed-attachment-metadata">
                                  {#each [[$t('ui_disclosed_evidence_91092f42'), report.evidence.disclosed_attachment_ref], [$t('ui_disclosed_filename_50ae8674'), report.evidence.disclosed_filename], [$t('ui_disclosed_content_type_6de0f59d'), report.evidence.disclosed_content_type], [$t('ui_disclosed_size_69410324'), report.evidence.disclosed_size], [$t('ui_disclosed_scan_4cf68eb9'), report.evidence.disclosed_attachment_scan_status]] as [label, value] (label)}
                                    {#if typeof value === 'string' || typeof value === 'number'}
                                      <div>
                                        <dt>{label}</dt>
                                        <dd>
                                          {typeof value === 'number'
                                            ? value.toLocaleString()
                                            : value}
                                        </dd>
                                      </div>
                                    {/if}
                                  {/each}
                                </dl>
                                <small class="disclosure-note">
                                  {$t('ui_the_reporter_explicitly_decrypted_and_uploade_bd1bb025')}
                                </small>
                              {/if}
                            </section>
                          {/each}
                        {/if}
                        {#if typeof report.evidence.photodna === 'object' && report.evidence.photodna !== null}
                          <div class="safety-note">
                            <Icon name="shield" size={19} />
                            <span>
                              {$t('ui_the_disclosed_evidence_produced_a_critical_ph_dc3d18f6')}
                            </span>
                          </div>
                        {/if}
                      {/if}
                      {#if report.target_type === 'task' || report.target_type === 'forum_post'}
                        <strong>{$t('reports_' + report.target_type)}</strong>
                        <blockquote>
                          <ReportText
                            reportId={report.id}
                            content={String(report.evidence.content ?? '')}
                            emojis={report.evidence.custom_emojis}
                          />
                        </blockquote>
                        {#if report.target_type === 'task'}
                          <section class="evidence-timeline" aria-label="Task history">
                            <strong>Created by {String(report.evidence.creator_ref)}</strong>
                            {#if report.evidence.task_snapshot}
                              <TaskReportSnapshot
                                snapshot={report.evidence.task_snapshot}
                                taskKey={String(report.evidence.task_key)}
                                lane={String(report.evidence.task_lane)}
                              />
                            {/if}
                            {#if Array.isArray(report.evidence.task_editors) && report.evidence.task_editors.length}
                              <details>
                                <summary>Last editor by field</summary>
                                {#each report.evidence.task_editors as editor, i (i)}
                                  <blockquote>
                                    <strong>{editor.part}</strong>
                                    <small
                                      >{editor.actor} · {new Date(
                                        editor.at
                                      ).toLocaleString()}</small
                                    >
                                  </blockquote>
                                {/each}
                              </details>
                            {/if}
                            {#if Array.isArray(report.evidence.task_attachments)}
                              {#each report.evidence.task_attachments as file, i (i)}
                                <small
                                  >{file.field} · Attachment #{file.index} added by {file.actor} · {new Date(
                                    file.at
                                  ).toLocaleString()}</small
                                >
                              {/each}
                            {/if}
                            {#if Array.isArray(report.evidence.task_comments)}
                              {#each report.evidence.task_comments as comment, i (i)}
                                <blockquote>
                                  <small
                                    >{comment.field} · {comment.actor} · {new Date(
                                      comment.at
                                    ).toLocaleString()}</small
                                  >
                                  <ReportText
                                    reportId={report.id}
                                    content={comment.text}
                                    emojis={report.evidence.custom_emojis}
                                  />
                                  {#if comment.edited_at}<small
                                      >Edited {new Date(comment.edited_at).toLocaleString()}</small
                                    >{/if}
                                  {#each Object.entries(comment.reactions ?? {}) as [emoji, actors] (emoji)}
                                    {#if Array.isArray(actors)}
                                      <ReportText
                                        reportId={report.id}
                                        content={emoji}
                                        emojis={report.evidence.custom_emojis}
                                      />
                                      <small>Reacted by {actors.join(', ')}</small>
                                    {/if}
                                  {/each}
                                </blockquote>
                              {/each}
                            {/if}
                            {#if Array.isArray(report.evidence.task_activity) && report.evidence.task_activity.length}
                              <details>
                                <summary
                                  >Recent task changes ({report.evidence.task_activity
                                    .length})</summary
                                >
                                {#each report.evidence.task_activity
                                  .slice()
                                  .reverse() as event, i (i)}
                                  <blockquote>
                                    <small
                                      >{event.actor} · {new Date(event.at).toLocaleString()}</small
                                    >
                                    <div>{event.changes.join(', ')}</div>
                                  </blockquote>
                                {/each}
                              </details>
                            {/if}
                          </section>
                        {/if}
                      {:else if typeof report.evidence.content === 'string'}
                        <section
                          class="evidence-timeline"
                          aria-label="Reported message and context"
                        >
                          {#each [{ ...report.evidence, message_ref: report.message_ref, reported: true }, ...(Array.isArray(report.evidence.context_messages) ? report.evidence.context_messages : [])].sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)) || String(a.message_ref ?? '')
                                .split('@')[0]
                                .padStart(20, '0')
                                .localeCompare(String(b.message_ref ?? '')
                                    .split('@')[0]
                                    .padStart(20, '0'))) as entry (entry.message_ref ?? 'reported')}
                            <blockquote class:reported-message={entry.reported === true}>
                              <strong
                                >{entry.reported ? 'Reported message' : 'Context message'}</strong
                              >
                              <small
                                >{entry.reported
                                  ? identityName(
                                      report.subject_user,
                                      entry.author_ref ?? 'Unknown author'
                                    )
                                  : String(entry.author_ref ?? 'Unknown author')} · {entry.created_at
                                  ? new Date(String(entry.created_at)).toLocaleString()
                                  : ''}</small
                              >
                              <ReportText
                                reportId={report.id}
                                content={String(entry.content || 'No text / attachment message')}
                                emojis={report.evidence.custom_emojis}
                              />
                              {#if !entry.reported && Array.isArray(entry.attachments)}
                                {#each entry.attachments as attachment (attachment.attachment_ref)}<small
                                    >Attachment: {String(
                                      attachment.filename ?? 'Encrypted attachment'
                                    )}</small
                                  >{/each}
                              {/if}
                              {#if entry.disclosure}<small class="disclosure-note"
                                  >Reporter-disclosed encrypted text · not verified by the server</small
                                >{/if}
                            </blockquote>
                          {/each}
                        </section>
                      {:else if report.source === 'photodna'}
                        <div class="safety-note">
                          <Icon name="image" size={19} /><span
                            >{$t('ui_matched_image_content_is_not_rendered_in_the__80c64088')}</span
                          >
                        </div>
                        <dl class="match-metadata">
                          {#if photoDnaEvidence(report, 'attachment_ref')}<div>
                              <dt>{$t('ui_attachment_040d2b36')}</dt>
                              <dd>{photoDnaEvidence(report, 'attachment_ref')}</dd>
                            </div>{/if}
                          {#if photoDnaEvidence(report, 'uploader_ref')}<div>
                              <dt>{$t('ui_uploader_29ca9741')}</dt>
                              <dd>{photoDnaEvidence(report, 'uploader_ref')}</dd>
                            </div>{/if}
                          {#if photoDnaEvidence(report, 'detected_content_type')}<div>
                              <dt>{$t('ui_detected_type_c9edcac7')}</dt>
                              <dd>{photoDnaEvidence(report, 'detected_content_type')}</dd>
                            </div>{/if}
                          {#if photoDnaEvidence(report, 'provider_tracking_id')}<div>
                              <dt>{$t('ui_provider_tracking_id_6eee2cc0')}</dt>
                              <dd>{photoDnaEvidence(report, 'provider_tracking_id')}</dd>
                            </div>{/if}
                          {#each photoDnaFlags(report) as flag, index (`${flag.source}:${flag.match_id ?? index}`)}
                            <div>
                              <dt>{$t('ui_match_source_aff375b1')}</dt>
                              <dd>
                                {flag.source}{flag.violations.length
                                  ? ` · ${flag.violations.join(', ')}`
                                  : ''}{flag.match_distance !== null
                                  ? ` · distance ${flag.match_distance}`
                                  : ''}{flag.match_id ? ` · match ${flag.match_id}` : ''}
                              </dd>
                            </div>
                          {/each}
                        </dl>
                      {/if}
                    </div>
                  </div>
                  {#if can('reports.manage')}
                    <footer class="case-actions">
                      <div class="decision-options">
                        {#each closed ? ['reopened'] : ['closed_no_action', 'false_report', 'duplicate'] as choice (choice)}
                          <button
                            type="button"
                            class="secondary-button"
                            aria-pressed={reportDrafts[report.id].status === choice}
                            disabled={!!busyAction || reportDrafts[report.id].status === choice}
                            onclick={() => (reportDrafts[report.id].status = choice)}
                          >
                            {choice === 'reopened' ? $t('reports_reopen') : $t('reports_' + choice)}
                          </button>
                        {/each}
                      </div>
                      {#if reportDrafts[report.id].status === 'false_report' && report.status !== 'false_report'}
                        <p class="decision-help">{$t('reports_false_help')}</p>
                      {/if}
                      <label
                        ><span>{$t('ui_status_920e413c')}</span><select
                          disabled={!!busyAction}
                          bind:value={reportDrafts[report.id].status}
                          >{#each reportStatuses as status (status)}<option value={status}
                              >{$t('reports_' + status)}</option
                            >{/each}</select
                        ></label
                      >
                      <label class="resolution-field"
                        ><span>{$t('ui_internal_resolution_note_188c05e1')}</span><textarea
                          disabled={!!busyAction}
                          bind:value={reportDrafts[report.id].resolution}
                          rows="2"
                          maxlength="2000"
                          placeholder={$t(
                            'ui_record_what_was_reviewed_and_any_action_taken_8c5f30ce'
                          )}></textarea></label
                      >
                      <button
                        type="button"
                        class="primary-button"
                        disabled={!!busyAction || loading.reports || !reportChanged(report)}
                        onclick={() => void patchReport(report)}
                        >{busyAction === `report:${report.id}`
                          ? $t('ui_saving_23e39291')
                          : reportDrafts[report.id].status !== report.status &&
                              closedReportStatuses.has(reportDrafts[report.id].status)
                            ? $t('reports_close_case')
                            : $t('ui_save_case_4309a079')}</button
                      >
                    </footer>
                  {/if}
                  {#if can('reports.manage') && !closed && !closedReportStatuses.has(reportDrafts[report.id].status)}
                    {@const subjectRef = reportSubjectRef(report)}
                    {@const localSubjectRef = localReportSubject(report)}
                    {#if subjectRef}
                      <section
                        class="enforcement-panel"
                        aria-label={$t('ui_report_enforcement_9287e6de')}
                      >
                        <div class="enforcement-heading">
                          <div class="panel-icon danger-icon"><Icon name="shield" size={20} /></div>
                          <div>
                            <h4>
                              {$t('ui_enforce_against_value0_52979137', {
                                value0: String(identityName(report.subject_user, subjectRef))
                              })}
                            </h4>
                            <small>{identityContext(report.subject_user, subjectRef)}</small>
                            <p>
                              {$t('ui_value0_every_action_is_written_to_the_audit_l_cfe25c20', {
                                value0: String(
                                  localSubjectRef
                                    ? 'Suspend creation access or ban login, and remove messages in rooms this instance controls.'
                                    : 'Suspend this remote user across locally hosted guilds, or ban and remove them from those guilds.'
                                )
                              })}
                            </p>
                          </div>
                        </div>
                        <div class="enforcement-fields">
                          <label>
                            <span>{$t('ui_account_action_ff17cf80')}</span>
                            <select
                              bind:value={enforcementDrafts[report.id].account_action}
                              disabled={!can('users.manage')}
                            >
                              {#each accountActionOptions as option (option.value)}
                                <option value={option.value}>{option.label}</option>
                              {/each}
                            </select>
                          </label>
                          <label>
                            <span>{$t('ui_message_action_aed12200')}</span>
                            <select bind:value={enforcementDrafts[report.id].message_action}>
                              {#each messageActionOptions as option (option.value)}
                                <option
                                  value={option.value}
                                  disabled={option.value === 'delete_reported' &&
                                    !report.message_ref}>{option.label}</option
                                >
                              {/each}
                            </select>
                          </label>
                          <label class="enforcement-reason">
                            <span>{$t('ui_enforcement_reason_5a273008')}</span>
                            <textarea
                              bind:value={enforcementDrafts[report.id].reason}
                              rows="2"
                              maxlength="500"
                              placeholder={$t(
                                'ui_required_visible_in_the_administrative_audit__d7cafec2'
                              )}></textarea>
                          </label>
                          <button
                            type="button"
                            class="danger-button"
                            disabled={!!busyAction ||
                              loading.reports ||
                              !hasEnforcementAction(report)}
                            onclick={() => void enforceReport(report)}
                            >{busyAction === `enforce:${report.id}`
                              ? $t('ui_applying_3329a9bb')
                              : $t('ui_apply_punishment_40100d0d')}</button
                          >
                        </div>
                        <small>
                          {$t('ui_all_messages_means_all_active_messages_stored_26524da2')}
                        </small>
                      </section>
                    {:else}
                      <div class="enforcement-unavailable">
                        <Icon name="globe" size={18} />
                        <span>
                          {$t('ui_this_report_does_not_identify_a_user_account__7848305c')}
                        </span>
                      </div>
                    {/if}
                  {/if}
                  {#if report.source === 'photodna' || typeof report.evidence.photodna === 'object'}
                    <ReportExternal {report} canManage={can('reports.manage')} />
                  {/if}
                {/if}
              </article>
            {/each}
          </div>
        {/if}
        {#if pageCount > 1}{@render pagination()}{/if}
      {:else if view === 'instances'}
        <InstanceStatistics instances={instanceStats} />
        <section class="panel">
          <div class="panel-intro">
            <Icon name="globe" size={22} />
            <p>
              <strong>{$t('ui_silence_6c61fe49')}</strong>
              {$t('ui_stops_inbound_delivery_and_reports_ab31e8e0')}
              <strong>{$t('ui_suspend_4948e134')}</strong>
              {$t('ui_also_disables_shared_replicas_and_outbound_co_2530539a')}
            </p>
          </div>
          {#if can('instances.manage')}
            <form
              class="policy-form"
              onsubmit={(event) => {
                event.preventDefault();
                void addBlock();
              }}
            >
              <label
                ><span>{$t('ui_instance_domain_57b0b406')}</span><input
                  bind:value={blockDomain}
                  required
                  placeholder="instance.example"
                /></label
              >
              <label
                ><span>{$t('ui_policy_c611981f')}</span><select bind:value={blockLevel}
                  ><option value="silence">{$t('ui_silence_6c61fe49')}</option><option
                    value="suspend">{$t('ui_suspend_4948e134')}</option
                  ></select
                ></label
              >
              <label class="reason-field"
                ><span>{$t('ui_reason_f81ab834')} <small>{$t('ui_optional_0059798b')}</small></span
                ><input
                  bind:value={blockReason}
                  maxlength="500"
                  placeholder={$t('ui_internal_reason_for_this_policy_3560846e')}
                /></label
              >
              <label class="checkbox-field"
                ><input type="checkbox" bind:checked={blockSubdomains} /><span
                  >{$t('ui_include_subdomains_504d83dc')}</span
                ></label
              >
              <button type="submit" class="primary-button" disabled={busyAction === 'block:add'}
                >{$t('ui_apply_policy_8c90340e')}</button
              >
            </form>
          {/if}
          {#if blocks.length === 0}
            <div class="empty-state">
              <Icon name="globe" size={28} />
              <h3>{$t('ui_no_federation_restrictions_59fcdb2c')}</h3>
              <p>{$t('ui_this_instance_currently_accepts_federation_fr_1405134a')}</p>
            </div>
          {:else}
            <div class="data-list">
              {#each blocks as block (block.domain)}
                <article class="data-row">
                  <div class="row-avatar"><Icon name="globe" size={20} /></div>
                  <div class="row-main">
                    <strong>{block.domain}</strong><small
                      >{block.reason ??
                        $t('ui_no_internal_reason_c9dd2a04')}{block.include_subdomains
                        ? $t('ui_includes_subdomains_f36ef546')
                        : $t('ui_exact_domain_only_ed4382ee')}</small
                    >
                  </div>
                  <span class="badge danger-badge">{block.level}</span>
                  {#if can('instances.manage')}<button
                      type="button"
                      class="secondary-button"
                      disabled={busyAction === `block:${block.domain}`}
                      onclick={() => void removeBlock(block.domain)}
                      >{$t('ui_remove_c3812fc4')}</button
                    >{/if}
                </article>
              {/each}
            </div>
          {/if}
        </section>
      {:else if view === 'operators'}
        <section class="panel">
          <div class="panel-intro">
            <Icon name="key" size={22} />
            <p>{$t('ui_owner_access_is_cli_only_owners_may_delegate__4ada0b95')}</p>
          </div>
          {#if me.roles.includes('owner')}
            <form
              class="operator-form"
              onsubmit={(event) => {
                event.preventDefault();
                void addOperator();
              }}
            >
              <label
                ><span>{$t('ui_local_user_reference_b89270f9')}</span><input
                  bind:value={operatorRef}
                  required
                  placeholder="123456789@this.instance"
                /></label
              >
              <label
                ><span>{$t('ui_role_14736a2e')}</span><select bind:value={operatorRole}
                  >{#each roleOptions as role (role)}<option value={role}
                      >{role.replaceAll('_', ' ')}</option
                    >{/each}</select
                ></label
              >
              <button type="submit" class="primary-button" disabled={busyAction === 'operator:add'}
                >{$t('ui_grant_role_4549a77f')}</button
              >
            </form>
          {/if}
          {#if operators.length === 0}
            <div class="empty-state">
              <Icon name="key" size={28} />
              <h3>{$t('ui_no_active_operator_grants_f5063598')}</h3>
              <p>{$t('ui_grant_a_scoped_role_to_a_local_user_or_use_th_42c4ba3c')}</p>
            </div>
          {:else}
            <div class="data-list">
              {#each operators as operator (operator.id)}
                <article class="data-row">
                  <div class="row-avatar">
                    {(operator.user.display_name ?? operator.user.username)[0].toUpperCase()}
                  </div>
                  <div class="row-main">
                    <strong>{operator.user.display_name ?? operator.user.username}</strong><small
                      >{$t('ui_value0_value1_value2_granted_value3_0d225df8', {
                        value0: String(operator.user.username),
                        value1: String(operator.user.id),
                        value2: String(operator.user.origin_domain),
                        value3: String(new Date(operator.created_at).toLocaleDateString())
                      })}</small
                    >
                  </div>
                  <span class="badge">{operator.role.replaceAll('_', ' ')}</span>
                  {#if me.roles.includes('owner') && operator.role !== 'owner'}<button
                      type="button"
                      class="secondary-button"
                      disabled={busyAction === `operator:${operator.id}`}
                      onclick={() => void removeOperator(operator)}
                      >{$t('ui_revoke_87e6d00b')}</button
                    >{/if}
                </article>
              {/each}
            </div>
          {/if}
        </section>
      {:else if view === 'audit'}
        <section class="panel">
          {#if audits.length === 0}
            <div class="empty-state">
              <Icon name="clock" size={28} />
              <h3>{$t('ui_no_audit_events_2c223793')}</h3>
              <p>{$t('ui_administrative_changes_will_appear_here_with__27085372')}</p>
            </div>
          {:else}
            <div class="audit-list">
              {#each audits as event (event.id)}
                <article>
                  <div class="audit-marker"><Icon name="clock" size={18} /></div>
                  <div class="row-main">
                    <strong>{event.action.replaceAll('.', ' › ')}</strong><small
                      >{event.actor_ref ?? event.actor_kind} · {new Date(
                        event.created_at
                      ).toLocaleString()}</small
                    >
                    <p>{event.target_type}: <code>{event.target_ref}</code></p>
                    {#if Object.keys(event.metadata).length > 0}<details>
                        <summary>{$t('ui_safe_metadata_1e07ac6f')}</summary>
                        <pre>{JSON.stringify(event.metadata, null, 2)}</pre>
                      </details>{/if}
                  </div>
                </article>
              {/each}
            </div>
          {/if}
        </section>
      {/if}
    </div>
  </section>
</main>

<style>
  .evidence-timeline {
    display: grid;
    gap: 0.75rem;
    min-width: 0;
  }
  .evidence-timeline blockquote {
    margin: 0;
    padding: 1rem;
    border: 1px solid var(--line);
    border-radius: 10px;
    background: var(--surface-subtle);
    overflow-wrap: anywhere;
  }
  .evidence-timeline blockquote.reported-message {
    border: 2px solid var(--danger);
    background: color-mix(in srgb, var(--danger) 7%, var(--surface));
  }
  .evidence-timeline strong,
  .evidence-timeline small {
    display: block;
    margin-bottom: 0.35rem;
  }

  :global(body) {
    overflow: auto;
  }

  .admin-shell {
    min-height: 100dvh;
    display: grid;
    grid-template-columns: minmax(250px, 286px) minmax(0, 1fr);
    color: var(--text);
    background: var(--app-bg);
  }

  .sidebar {
    position: sticky;
    top: 0;
    z-index: 2;
    height: 100dvh;
    display: flex;
    flex-direction: column;
    border-right: 1px solid var(--line);
    padding: 1.4rem 1rem 1rem;
    background: var(--sidebar);
  }

  .back-link,
  .identity,
  nav button,
  .panel-intro,
  .state-card,
  .access-panel,
  .metric-heading,
  .header-actions,
  .search-field,
  .checkbox-field,
  .safety-note {
    display: flex;
    align-items: center;
  }

  .attachment-evidence-note {
    color: var(--text-soft);
    background: var(--surface-subtle);
  }

  .report-attachment-preview {
    display: grid;
    gap: 0.45rem;
    width: min(100%, 680px);
    margin-top: 0.75rem;
  }

  .report-attachment-preview img {
    display: block;
    width: auto;
    height: auto;
    max-width: 100%;
    max-height: 420px;
    border: 0;
    border-radius: 10px;
    background: transparent;
  }

  .report-attachment-preview audio {
    display: block;
    width: 100%;
    min-height: 54px;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    background: var(--surface-raised);
  }

  .report-attachment-preview small {
    color: var(--text-muted);
  }

  .back-link {
    gap: 0.55rem;
    width: fit-content;
    color: var(--text-muted);
    text-decoration: none;
  }

  .back-link:hover {
    color: var(--text);
  }

  .instance-label {
    margin: 2.25rem 0 1.1rem;
  }

  .instance-label span,
  .eyebrow {
    color: var(--accent-text);
    font-size: 0.72rem;
    font-weight: 850;
    letter-spacing: 0.1em;
    text-transform: uppercase;
  }

  .instance-label h1 {
    margin-top: 0.25rem;
    font-size: clamp(1.65rem, 2.2vw, 2.15rem);
    overflow-wrap: normal;
  }

  .identity {
    gap: 0.7rem;
    border: 1px solid var(--line-soft);
    border-radius: var(--radius-md);
    padding: 0.7rem;
    background: var(--surface-subtle);
  }

  .identity-avatar,
  .row-avatar {
    width: 2.35rem;
    height: 2.35rem;
    flex: 0 0 auto;
    display: grid;
    place-items: center;
    border-radius: 10px;
    color: var(--on-pine);
    background: var(--pine);
    font-weight: 850;
  }

  .identity > div:last-child {
    min-width: 0;
    display: grid;
  }

  .identity small,
  .row-main small {
    color: var(--text-muted);
    overflow-wrap: anywhere;
  }

  nav {
    display: grid;
    gap: 0.25rem;
    margin-top: 1.25rem;
  }

  nav button {
    width: 100%;
    gap: 0.7rem;
    border: 0;
    border-radius: 10px;
    padding: 0.72rem 0.8rem;
    color: var(--text-muted);
    background: transparent;
    font: inherit;
    font-weight: 700;
    text-align: left;
    cursor: pointer;
  }

  nav button:hover {
    color: var(--text);
    background: var(--surface-hover);
  }

  nav button.active {
    color: var(--accent-text);
    background: var(--accent-soft);
  }

  nav button > span {
    flex: 1;
  }

  .nav-badge {
    min-width: 1.4rem;
    border-radius: 999px;
    padding: 0.1rem 0.35rem;
    color: var(--on-danger);
    background: var(--danger);
    text-align: center;
  }

  .sidebar-footer {
    display: flex;
    align-items: flex-start;
    gap: 0.55rem;
    margin-top: auto;
    padding: 0.8rem;
    color: var(--text-muted);
    font-size: 0.72rem;
  }

  .status-dot {
    width: 0.55rem;
    height: 0.55rem;
    flex: 0 0 auto;
    border-radius: 50%;
    margin-top: 0.25rem;
    background: var(--success, #3fb979);
  }

  .content {
    min-width: 0;
    padding: clamp(1.25rem, 3vw, 3rem);
  }

  .content-inner {
    width: min(100%, 1440px);
    margin-inline: auto;
  }

  .page-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 1.5rem;
    margin-bottom: 1.5rem;
  }

  .page-header h2 {
    margin: 0.25rem 0 0.15rem;
    font-size: clamp(2rem, 4vw, 3.25rem);
    overflow-wrap: normal;
  }

  .page-header p,
  .panel p,
  .metric-heading + strong + p,
  .empty-state p,
  .state-card p {
    color: var(--text-muted);
  }

  .header-actions {
    gap: 0.45rem;
  }

  .icon-button {
    width: 2.55rem;
    height: 2.55rem;
    display: grid;
    place-items: center;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0;
    color: var(--text-muted);
    background: var(--surface);
    font: inherit;
    font-size: 1.45rem;
    line-height: 1;
    text-decoration: none;
    cursor: pointer;
  }

  .icon-button:hover:not(:disabled) {
    color: var(--text);
    background: var(--surface-hover);
  }

  .metrics {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 0.85rem;
  }

  .metrics article,
  .panel,
  .report-card,
  .state-card,
  .feedback,
  .report-controls {
    border: 1px solid var(--line);
    border-radius: var(--radius-lg);
    background: var(--surface);
    box-shadow: var(--shadow-sm);
  }

  .metrics article {
    min-height: 150px;
    padding: 1.15rem;
  }

  .storage-summary {
    container-type: inline-size;
  }

  .storage-summary p {
    margin: 0.35rem 0 1rem;
    color: var(--text-soft);
  }

  .storage-summary dl {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 1rem;
    margin: 0;
  }

  @container (max-width: 39rem) {
    .storage-summary dl {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }

  @container (max-width: 16rem) {
    .storage-summary dl {
      grid-template-columns: 1fr;
    }
  }

  .storage-summary dt {
    font-size: 0.85rem;
    color: var(--text-soft);
  }

  .storage-summary dd {
    margin: 0.25rem 0 0;
    font-size: 1.3rem;
    font-weight: var(--weight-bold);
  }

  .metrics article.attention {
    border-color: color-mix(in srgb, var(--danger) 55%, var(--line));
    background: color-mix(in srgb, var(--danger-soft) 32%, var(--surface));
  }

  .metric-heading {
    justify-content: space-between;
    gap: 0.7rem;
    color: var(--text-soft);
    font-weight: var(--weight-bold);
  }

  .metrics strong {
    display: block;
    margin: 0.45rem 0 0.15rem;
    font-family: var(--font-display);
    font-size: 2.25rem;
    line-height: 1;
  }

  .metrics p {
    font-size: 0.78rem;
  }

  .panel,
  .report-controls {
    margin-top: 1rem;
    padding: clamp(1rem, 2vw, 1.35rem);
  }

  .access-panel,
  .panel-intro,
  .state-card {
    gap: 0.9rem;
  }

  .panel-icon {
    width: 2.8rem;
    height: 2.8rem;
    flex: 0 0 auto;
    display: grid;
    place-items: center;
    border-radius: 12px;
    color: var(--accent-text);
    background: var(--accent-soft);
  }

  .access-panel h3,
  .state-card h3,
  .empty-state h3 {
    margin: 0 0 0.2rem;
  }

  .panel-intro {
    align-items: flex-start;
    border-bottom: 1px solid var(--line-soft);
    padding-bottom: 1rem;
  }

  .panel-intro > :global(svg) {
    flex: 0 0 auto;
    margin-top: 0.1rem;
    color: var(--accent-text);
  }

  .feedback {
    margin-bottom: 1rem;
    padding: 0.85rem 1rem;
  }

  .feedback.error,
  .error-state {
    border-color: color-mix(in srgb, var(--danger) 55%, var(--line));
    color: var(--danger);
    background: color-mix(in srgb, var(--danger-soft) 30%, var(--surface));
  }

  .feedback.success {
    border-color: color-mix(in srgb, var(--pine) 55%, var(--line));
    color: var(--pine);
  }

  .state-card {
    min-height: 110px;
    padding: 1.2rem;
  }

  .state-card > div {
    flex: 1;
  }

  .spinner {
    width: 1.5rem;
    height: 1.5rem;
    flex: 0 0 auto;
    border: 3px solid var(--line);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.8s linear infinite;
  }

  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }

  button,
  input,
  textarea,
  select {
    font: inherit;
  }

  input,
  textarea,
  select {
    width: 100%;
    min-width: 0;
    border: 1px solid var(--control-border, var(--line));
    border-radius: 9px;
    padding: 0.68rem 0.75rem;
    color: var(--text);
    background: var(--control-surface, var(--surface-raised));
  }

  textarea {
    resize: vertical;
  }

  button:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .primary-button,
  .secondary-button,
  .danger-button {
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 0.68rem 0.9rem;
    font-weight: 800;
    white-space: nowrap;
    cursor: pointer;
  }

  .primary-button {
    color: var(--on-accent);
    background: var(--accent);
  }

  .primary-button:hover:not(:disabled) {
    background: var(--accent-hover);
  }

  .secondary-button {
    border-color: var(--line);
    color: var(--text);
    background: var(--surface-raised);
  }

  .secondary-button:hover:not(:disabled) {
    background: var(--surface-hover);
  }

  .danger-button {
    color: var(--on-danger);
    background: var(--danger);
  }

  .toolbar,
  .policy-form,
  .operator-form,
  .case-actions {
    display: grid;
    gap: 0.75rem;
  }

  .search-toolbar {
    grid-template-columns: minmax(0, 1fr) auto;
  }

  .search-field {
    gap: 0.6rem;
    border: 1px solid var(--control-border, var(--line));
    border-radius: 9px;
    padding-left: 0.75rem;
    color: var(--text-muted);
    background: var(--control-surface, var(--surface-raised));
  }

  .search-field input {
    border: 0;
    padding-left: 0;
    background: transparent;
  }

  .data-list {
    display: grid;
    margin-top: 1rem;
  }

  .data-row {
    display: flex;
    align-items: center;
    gap: 0.8rem;
    border-top: 1px solid var(--line-soft);
    padding: 0.85rem 0;
  }

  .data-row:first-child {
    border-top: 0;
  }

  .row-main {
    min-width: 0;
    flex: 1;
    display: grid;
    gap: 0.12rem;
  }

  .app-avatar {
    color: var(--on-purple);
    background: var(--purple);
  }

  .directory-review-reason {
    min-width: 220px;
    flex: 0 1 280px;
    display: grid;
    gap: 0.25rem;
    color: var(--text-soft);
    font-size: 0.72rem;
    font-weight: 800;
  }

  .directory-review-reason input {
    padding-block: 0.55rem;
  }

  .directory-review-reason small {
    color: var(--text-muted);
    font-weight: 500;
  }

  .badge {
    display: inline-flex;
    align-items: center;
    width: fit-content;
    border-radius: 999px;
    padding: 0.23rem 0.55rem;
    color: var(--pine);
    background: var(--pine-soft);
    font-size: 0.72rem;
    font-weight: 800;
    line-height: 1.3;
    text-transform: capitalize;
    white-space: nowrap;
  }

  .danger-badge {
    color: var(--danger);
    background: var(--danger-soft);
  }

  .empty-state {
    display: grid;
    place-items: center;
    min-height: 240px;
    padding: 2rem;
    color: var(--text-muted);
    text-align: center;
  }

  .empty-state h3 {
    color: var(--text);
  }

  .report-controls,
  .summary-main,
  .case-side {
    display: grid;
    gap: 0.8rem;
    min-width: 0;
  }
  .queue-line,
  .page-buttons,
  .case-tags,
  .case-link,
  .case-history {
    display: flex;
    align-items: center;
    gap: 0.65rem;
    flex-wrap: wrap;
  }
  .queue-line {
    justify-content: space-between;
  }
  .queue-options {
    display: grid;
    grid-template-columns: minmax(0, 1.3fr) minmax(18.5rem, 2fr) repeat(2, minmax(0, 1fr));
    gap: 0.8rem;
  }
  .queue-options label {
    display: grid;
    gap: 0.35rem;
    min-width: 0;
    color: var(--text-muted);
    font-size: 0.8rem;
    font-weight: 600;
  }
  .queue-options select {
    font-size: 0.9rem;
    font-weight: 500;
  }
  .results {
    margin-top: 1rem;
    color: var(--text-muted);
    font-size: 0.85rem;
  }
  .month {
    font-size: 1rem;
    margin: 0.5rem 0 0;
  }
  .case-summary {
    width: 100%;
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 1rem;
    align-items: center;
    text-align: left;
    color: var(--text);
    background: transparent;
    border: 0;
    padding: 1rem 1.2rem;
    cursor: pointer;
  }
  .case-summary:hover,
  .expanded .case-summary {
    background: var(--surface-subtle);
  }
  .case-summary:focus-visible {
    outline-offset: -3px;
  }
  .report-card.expanded {
    border-color: var(--accent);
  }
  .case-status,
  .case-link {
    color: var(--accent-text);
    background: var(--accent-soft);
    padding: 0.35rem 0.6rem;
    border-radius: 7px;
    font-size: 0.8rem;
    font-weight: 700;
  }
  .case-status.closed {
    background: var(--surface-subtle);
    color: var(--text-soft);
    border: 1px solid var(--line);
  }
  .case-status.false-report {
    color: var(--danger);
  }
  .case-link {
    padding: 0.6rem 0.8rem;
    gap: 0.35rem;
  }
  .summary-main {
    gap: 0.45rem;
  }
  .case-side {
    justify-items: end;
  }
  .people,
  .preview {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 0.9rem;
  }
  .preview,
  .case-history {
    color: var(--text-muted);
    font-size: 0.85rem;
  }
  .case-history {
    padding: 1rem 1.2rem;
    border-block: 1px solid var(--line);
    overflow-wrap: anywhere;
  }
  .case-history p,
  .case-history small {
    margin: 0;
    width: 100%;
    white-space: pre-wrap;
  }
  .report-controls {
    scroll-margin-top: 8rem;
  }
  .decision-options {
    display: flex;
    grid-column: 1/-1;
    gap: 0.5rem;
    flex-wrap: wrap;
  }
  .decision-options button {
    font-size: 0.85rem;
    flex: 1 1 auto;
  }
  .decision-options button[aria-pressed='true'] {
    background: var(--accent-soft);
    border-color: var(--accent);
    color: var(--accent-text);
    opacity: 1;
  }
  .decision-help {
    grid-column: 1/-1;
    color: var(--text-soft);
    margin: 0;
    font-size: 0.88rem;
  }
  .case-tags {
    overflow-wrap: anywhere;
  }
  @media (max-width: 1050px) {
    .queue-options {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  @media (max-width: 640px) {
    .case-summary {
      grid-template-columns: minmax(0, 1fr);
      padding: 0.9rem;
    }
    .case-side {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
    }
    .queue-options {
      grid-template-columns: minmax(0, 1fr);
    }
    .queue-options select {
      padding-inline: 0.4rem;
      font-size: 0.82rem;
    }
    .report-controls .segmented button {
      padding: 0.55rem 0.3rem;
      font-size: 0.82rem;
    }
  }
  .segmented {
    display: inline-flex;
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 0.2rem;
    background: var(--surface-subtle);
  }

  .segmented button {
    border: 0;
    border-radius: 7px;
    padding: 0.45rem 0.7rem;
    color: var(--text-muted);
    background: transparent;
    font-weight: var(--weight-bold);
    cursor: pointer;
  }

  .segmented button.active {
    color: var(--text);
    background: var(--surface-raised);
    box-shadow: var(--shadow-sm);
  }

  .segmented button span {
    margin-left: 0.25rem;
    color: var(--accent-text);
  }

  .report-list {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 1rem;
    margin-top: 1rem;
  }

  .report-card {
    overflow: hidden;
  }

  .case-actions {
    padding: 1rem 1.15rem;
    background: var(--surface-subtle);
  }
  .report-card time,
  .report-card dt,
  .report-card small {
    color: var(--text-muted);
    font-size: 0.75rem;
  }

  .report-grid {
    display: grid;
    grid-template-columns: minmax(180px, 0.45fr) minmax(0, 1fr);
    gap: 1.5rem;
    padding: 1.5rem;
  }

  .report-card dl {
    display: grid;
    align-content: start;
    gap: 0.7rem;
    margin: 0;
  }

  .report-card dl > div {
    display: grid;
    gap: 0.12rem;
  }

  .report-card dt {
    font-weight: 800;
    text-transform: uppercase;
  }

  .report-card dd {
    margin: 0;
    overflow-wrap: anywhere;
  }

  .report-identity {
    display: grid;
    gap: 0.12rem;
  }

  .report-identity strong {
    color: var(--text);
    font-size: 0.94rem;
  }

  .prior-reports {
    display: grid;
    gap: 0.25rem;
    margin-top: 0.4rem;
    padding: 0.65rem 0.8rem;
    border-radius: 8px;
    background: var(--surface-subtle);
    color: var(--text-soft);
    font-size: 0.82rem;
    font-variant-numeric: tabular-nums;
  }
  .prior-reports > * {
    display: flex;
    justify-content: space-between;
    gap: 0.4rem;
  }

  .reported-attachment {
    display: grid;
    gap: 0.65rem;
    margin-top: 0.8rem;
  }

  .reported-attachment .match-metadata,
  .reported-attachment .report-attachment-preview,
  .reported-attachment .disclosure-note {
    margin-top: 0 !important;
  }

  .reported-attachment-actions {
    display: flex;
    gap: 0.55rem;
  }

  .disclosed-attachment-metadata {
    border-color: color-mix(in srgb, var(--warning) 35%, var(--line-soft)) !important;
  }

  .report-body > p {
    color: var(--text-soft);
  }

  blockquote,
  .safety-note {
    margin: 0.8rem 0 0;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    padding: 0.85rem;
    background: var(--surface-subtle);
  }

  .disclosure-note {
    display: block;
    margin-top: 0.65rem;
    color: var(--warning) !important;
  }

  .enforcement-panel {
    display: grid;
    gap: 0.9rem;
    margin: 1.15rem;
    border: 1px solid color-mix(in srgb, var(--danger) 42%, var(--line));
    border-radius: 12px;
    padding: 1rem;
    background: color-mix(in srgb, var(--danger-soft) 55%, var(--surface-raised));
  }

  .enforcement-heading {
    display: flex;
    align-items: flex-start;
    gap: 0.75rem;
  }

  .enforcement-heading h4,
  .enforcement-heading p {
    margin: 0;
  }

  .enforcement-heading p,
  .enforcement-panel > small {
    margin-top: 0.2rem;
    color: var(--text-muted);
    font-size: 0.78rem;
  }

  .danger-icon {
    flex: 0 0 auto;
    color: var(--danger);
    background: var(--danger-soft);
  }

  .enforcement-fields {
    display: grid;
    grid-template-columns: minmax(170px, 0.55fr) minmax(190px, 0.7fr) minmax(250px, 1fr) auto;
    align-items: end;
    gap: 0.75rem;
  }

  .enforcement-fields label {
    min-width: 0;
    display: grid;
    gap: 0.35rem;
    color: var(--text-soft);
    font-size: 0.78rem;
    font-weight: var(--weight-bold);
  }

  .enforcement-fields textarea {
    min-height: 2.75rem;
    resize: vertical;
  }

  .enforcement-unavailable {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    margin: 1.15rem;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    padding: 0.75rem 0.85rem;
    color: var(--text-muted);
    background: var(--surface-subtle);
    font-size: 0.82rem;
  }

  .safety-note {
    align-items: flex-start;
    gap: 0.65rem;
    color: var(--danger);
    background: var(--danger-soft);
  }

  .match-metadata {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    margin-top: 0.75rem !important;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    padding: 0.85rem;
    background: var(--surface-subtle);
  }

  .case-actions {
    grid-template-columns: minmax(150px, 0.35fr) minmax(260px, 1fr) auto;
    align-items: end;
    border-top: 1px solid var(--line-soft);
  }

  .case-actions label,
  .policy-form label,
  .operator-form label {
    min-width: 0;
    display: grid;
    gap: 0.35rem;
    color: var(--text-soft);
    font-size: 0.76rem;
    font-weight: 800;
  }

  .policy-form {
    grid-template-columns: 1fr 180px 1.25fr auto;
    align-items: end;
    margin-top: 1rem;
    border-bottom: 1px solid var(--line-soft);
    padding-bottom: 1rem;
  }

  .policy-form .checkbox-field {
    grid-column: 1 / -2;
  }

  .checkbox-field {
    grid-template-columns: auto 1fr !important;
    justify-self: start;
    gap: 0.5rem !important;
  }

  .checkbox-field input {
    width: 1rem;
    height: 1rem;
  }

  .operator-form {
    grid-template-columns: minmax(0, 1fr) minmax(180px, 0.4fr) auto;
    align-items: end;
    margin-top: 1rem;
    border-bottom: 1px solid var(--line-soft);
    padding-bottom: 1rem;
  }

  .audit-list {
    display: grid;
  }

  .audit-list article {
    display: flex;
    align-items: flex-start;
    gap: 0.8rem;
    border-top: 1px solid var(--line-soft);
    padding: 0.9rem 0;
  }

  .audit-list article:first-child {
    border-top: 0;
  }

  .audit-marker {
    width: 2.2rem;
    height: 2.2rem;
    flex: 0 0 auto;
    display: grid;
    place-items: center;
    border-radius: 50%;
    color: var(--purple);
    background: var(--purple-soft);
  }

  .audit-list p {
    margin-top: 0.35rem;
  }

  code,
  pre {
    font-family: var(--font-mono);
    overflow-wrap: anywhere;
  }

  details {
    margin-top: 0.45rem;
  }

  summary {
    width: fit-content;
    color: var(--text-muted);
    cursor: pointer;
  }

  pre {
    max-height: 260px;
    overflow: auto;
    border-radius: 8px;
    padding: 0.7rem;
    background: var(--surface-subtle);
    font-size: 0.72rem;
    white-space: pre-wrap;
  }

  @media (max-width: 1080px) {
    .metrics {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }

    .policy-form {
      grid-template-columns: 1fr 180px;
    }

    .reason-field {
      grid-column: 1 / -1;
    }

    .policy-form .checkbox-field {
      grid-column: auto;
    }

    .report-grid {
      grid-template-columns: 1fr;
    }

    .enforcement-fields {
      grid-template-columns: 1fr 1fr;
    }

    .enforcement-reason {
      grid-column: 1 / -1;
    }

    .enforcement-fields button {
      grid-column: 1 / -1;
      justify-self: end;
    }

    .case-actions {
      grid-template-columns: 1fr 2fr;
    }

    .case-actions button {
      grid-column: 1 / -1;
      justify-self: end;
    }
  }

  @media (max-width: 760px) {
    .admin-shell {
      display: block;
    }

    .sidebar {
      position: sticky;
      height: auto;
      max-height: none;
      border-right: 0;
      border-bottom: 1px solid var(--line);
      padding: 0.8rem;
    }

    .instance-label,
    .identity,
    .sidebar-footer {
      display: none;
    }

    nav {
      display: flex;
      overflow-x: auto;
      margin-top: 0.7rem;
      padding-bottom: 0.15rem;
      scrollbar-width: thin;
    }

    nav button {
      width: auto;
      flex: 0 0 auto;
      padding: 0.55rem 0.7rem;
    }

    nav button > span {
      flex: none;
    }

    .content {
      padding: 1rem;
    }

    .page-header h2 {
      font-size: 2rem;
    }

    .metrics {
      grid-template-columns: 1fr 1fr;
    }

    .metrics article {
      min-height: 135px;
    }

    .data-row {
      align-items: flex-start;
      flex-wrap: wrap;
    }

    .data-row .row-main {
      flex-basis: calc(100% - 3.2rem);
    }

    .case-actions,
    .enforcement-fields,
    .operator-form,
    .policy-form {
      grid-template-columns: 1fr;
    }

    .reason-field,
    .enforcement-reason,
    .policy-form .checkbox-field,
    .case-actions button {
      grid-column: auto;
    }

    .case-actions button,
    .enforcement-fields button,
    .operator-form button,
    .policy-form button {
      width: 100%;
      justify-self: stretch;
    }

    .enforcement-panel,
    .enforcement-unavailable {
      margin-inline: 0.75rem;
    }
  }

  @media (max-width: 480px) {
    .metrics {
      grid-template-columns: 1fr;
    }

    .search-toolbar {
      grid-template-columns: 1fr;
    }

    .access-panel {
      align-items: flex-start;
    }

    .segmented {
      width: 100%;
    }

    .segmented button {
      flex: 1;
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .spinner {
      animation: none;
    }
  }
</style>
