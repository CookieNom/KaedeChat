<script lang="ts">
  export type IconName =
    | 'arrow-left'
    | 'bell'
    | 'bell-ring'
    | 'camera-flip'
    | 'check'
    | 'chevron-down'
    | 'chevron-right'
    | 'clock'
    | 'code'
    | 'copy'
    | 'download'
    | 'edit'
    | 'eye'
    | 'eye-off'
    | 'file'
    | 'forum'
    | 'globe'
    | 'hash'
    | 'headphones'
    | 'headphones-off'
    | 'home'
    | 'image'
    | 'image-plus'
    | 'inbox'
    | 'kanban'
    | 'key'
    | 'lock'
    | 'logout'
    | 'mail'
    | 'megaphone'
    | 'message'
    | 'microphone'
    | 'microphone-off'
    | 'more'
    | 'music'
    | 'palette'
    | 'phone'
    | 'phone-off'
    | 'pin'
    | 'poll'
    | 'plus'
    | 'search'
    | 'server'
    | 'settings'
    | 'shield'
    | 'screen'
    | 'focus'
    | 'grid'
    | 'fullscreen'
    | 'exit-fullscreen'
    | 'pip'
    | 'popout'
    | 'sparkles'
    | 'trash'
    | 'threads'
    | 'user'
    | 'user-check'
    | 'user-clock'
    | 'user-minus'
    | 'user-plus'
    | 'users'
    | 'upload'
    | 'video'
    | 'video-off'
    | 'volume'
    | 'x';

  let {
    name,
    size = 20,
    strokeWidth = 1.8
  }: { name: IconName; size?: number; strokeWidth?: number } = $props();
</script>

<svg
  class="ui-icon"
  width={size}
  height={size}
  viewBox="0 0 24 24"
  fill="none"
  stroke="currentColor"
  stroke-width={strokeWidth}
  stroke-linecap="round"
  stroke-linejoin="round"
  aria-hidden="true"
>
  {#if name === 'arrow-left'}
    <path d="m15 18-6-6 6-6M9 12h11" />
  {:else if name === 'bell'}
    <path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" />
  {:else if name === 'bell-ring'}
    <path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" />
    <path d="M4 2C2.8 3.7 2 5.7 2 8M22 8c0-2.3-.8-4.3-2-6" />
  {:else if name === 'check'}
    <path d="m5 12 4 4L19 6" />
  {:else if name === 'chevron-down'}
    <path d="m6 9 6 6 6-6" />
  {:else if name === 'chevron-right'}
    <path d="m9 18 6-6-6-6" />
  {:else if name === 'clock'}
    <circle cx="12" cy="12" r="9" />
    <path d="M12 7v5l3 2" />
  {:else if name === 'copy'}
    <rect x="8" y="8" width="12" height="12" rx="2" />
    <path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2" />
  {:else if name === 'download'}
    <path d="M12 3v12m-5-5 5 5 5-5M4 16v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3" />
  {:else if name === 'edit'}
    <path d="M12 20h9" />
    <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4Z" />
  {:else if name === 'code'}
    <path d="m8 6-6 6 6 6m8-12 6 6-6 6" />
  {:else if name === 'eye'}
    <path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z" />
    <circle cx="12" cy="12" r="3" />
  {:else if name === 'eye-off'}
    <path
      d="M10.6 5.1A10.8 10.8 0 0 1 12 5c6.4 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.3M6.6 6.7C4 8.4 2 12 2 12s3.6 7 10 7c1.9 0 3.6-.5 5.1-1.4M9.9 9.9a3 3 0 0 0 4.2 4.2M3 3l18 18"
    />
  {:else if name === 'file'}
    <path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9Z" />
    <path d="M14 3v6h6" />
  {:else if name === 'forum'}
    <path d="M7 17H5l-3 3V7a3 3 0 0 1 3-3h8a3 3 0 0 1 3 3v7a3 3 0 0 1-3 3Z" />
    <path d="M8 4V3h11a3 3 0 0 1 3 3v11l-3-3h-3" />
  {:else if name === 'globe'}
    <circle cx="12" cy="12" r="9" />
    <path
      d="M3 12h18M12 3c2.5 2.5 3.8 5.5 3.8 9S14.5 18.5 12 21c-2.5-2.5-3.8-5.5-3.8-9S9.5 5.5 12 3Z"
    />
  {:else if name === 'hash'}
    <path d="M5 9h14M4 15h14M10 3 8 21M16 3l-2 18" />
  {:else if name === 'headphones'}
    <path d="M4 13v4a2 2 0 0 0 2 2h2v-7H4Zm16 0v4a2 2 0 0 1-2 2h-2v-7h4Z" />
    <path d="M4 12a8 8 0 0 1 16 0" />
  {:else if name === 'headphones-off'}
    <path
      d="m3 3 18 18M5.2 8.2A8 8 0 0 1 18.8 7M4 12v5a2 2 0 0 0 2 2h2v-7H4Zm16 2.5V12h-4v3.5M12 4a8 8 0 0 1 8 8v5a2 2 0 0 1-2 2h-1"
    />
  {:else if name === 'home'}
    <path d="m3 11 9-8 9 8v9a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z" />
  {:else if name === 'inbox'}
    <path d="M4 4h16l2 10v5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-5L4 4Z" />
    <path d="M2 14h6l2 3h4l2-3h6" />
  {:else if name === 'image'}
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <circle cx="8.5" cy="9" r="1.5" />
    <path d="m21 15-5-5L5 20" />
  {:else if name === 'image-plus'}
    <rect x="3" y="4" width="15" height="16" rx="2" />
    <circle cx="8" cy="9" r="1.5" />
    <path d="m18 15-4-4L5 20M21 8v6M18 11h6" />
  {:else if name === 'kanban'}
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <path d="M9 4v16M15 4v16M5.5 8h1M11.5 8h1M17.5 8h1M11.5 12h1" />
  {:else if name === 'key'}
    <circle cx="8" cy="15" r="4" />
    <path d="m11 12 9-9M15 8l3 3M17 6l2 2" />
  {:else if name === 'lock'}
    <rect x="4" y="10" width="16" height="11" rx="2" />
    <path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3" />
  {:else if name === 'logout'}
    <path d="M10 17l5-5-5-5M15 12H3M14 3h5a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-5" />
  {:else if name === 'mail'}
    <rect x="3" y="5" width="18" height="14" rx="2" />
    <path d="m3 7 9 6 9-6" />
  {:else if name === 'megaphone'}
    <path d="m3 11 14-5v12L3 13Zm14-1 3-2v8l-3-2M6 14l1.5 5h3L9 13" />
  {:else if name === 'message'}
    <path d="M21 15a4 4 0 0 1-4 4H8l-5 2V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4Z" />
  {:else if name === 'microphone'}
    <rect x="9" y="3" width="6" height="12" rx="3" />
    <path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8" />
  {:else if name === 'microphone-off'}
    <path
      d="m4 4 16 16M9 9v2a3 3 0 0 0 4.6 2.5M15 9V6a3 3 0 0 0-5.8-1M5 11a7 7 0 0 0 11.7 5.2M19 11a7 7 0 0 1-.5 2.6M12 18v3M8 21h8"
    />
  {:else if name === 'more'}
    <circle cx="5" cy="12" r="1.2" fill="currentColor" stroke="none" />
    <circle cx="12" cy="12" r="1.2" fill="currentColor" stroke="none" />
    <circle cx="19" cy="12" r="1.2" fill="currentColor" stroke="none" />
  {:else if name === 'music'}
    <path d="M9 18V5l11-2v13" />
    <circle cx="6" cy="18" r="3" />
    <circle cx="17" cy="16" r="3" />
  {:else if name === 'palette'}
    <path
      d="M12 3a9 9 0 0 0 0 18h1.5a1.5 1.5 0 0 0 0-3H12a2 2 0 0 1 0-4h4a5 5 0 0 0 5-5c0-3.3-3.7-6-9-6Z"
    />
    <circle cx="7.5" cy="10.5" r=".8" fill="currentColor" stroke="none" />
    <circle cx="10" cy="7" r=".8" fill="currentColor" stroke="none" />
    <circle cx="14" cy="7" r=".8" fill="currentColor" stroke="none" />
    <circle cx="17" cy="10" r=".8" fill="currentColor" stroke="none" />
  {:else if name === 'phone'}
    <path
      d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1 1 .3 1.9.7 2.8a2 2 0 0 1-.5 2.1L8 9.9a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.5c.9.4 1.8.6 2.8.7a2 2 0 0 1 1.8 2.1Z"
    />
  {:else if name === 'phone-off'}
    <path
      d="M5.2 10.2a15.5 15.5 0 0 1 13.6 0l1.3.7a2 2 0 0 1 .8 2.6l-1.2 2.2a2 2 0 0 1-2.5.9l-2.4-1.1a2 2 0 0 1-1.1-1.8v-1.2a9 9 0 0 0-3.4 0v1.2a2 2 0 0 1-1.1 1.8l-2.4 1.1a2 2 0 0 1-2.5-.9l-1.2-2.2a2 2 0 0 1 .8-2.6Z"
    />
  {:else if name === 'pin'}
    <path d="m15 3 6 6-3 1-4 5v4l-9-9h4l5-4 1-3ZM9.5 14.5 3 21" />
  {:else if name === 'poll'}
    <path d="M5 20V10M12 20V4M19 20v-7" />
  {:else if name === 'plus'}
    <path d="M12 5v14M5 12h14" />
  {:else if name === 'search'}
    <circle cx="11" cy="11" r="7" />
    <path d="m20 20-4-4" />
  {:else if name === 'server'}
    <rect x="4" y="4" width="16" height="6" rx="2" />
    <rect x="4" y="14" width="16" height="6" rx="2" />
    <path d="M8 7h.01M8 17h.01M12 7h5M12 17h5" />
  {:else if name === 'settings'}
    <circle cx="12" cy="12" r="3" />
    <path
      d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.6v.2h-4V21a1.7 1.7 0 0 0-1-1.6 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9A1.7 1.7 0 0 0 3 14H2.8v-4H3a1.7 1.7 0 0 0 1.6-1 1.7 1.7 0 0 0-.3-1.9L4.2 7 7 4.2l.1.1A1.7 1.7 0 0 0 9 4.6a1.7 1.7 0 0 0 1-1.6v-.2h4V3a1.7 1.7 0 0 0 1 1.6 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.7 1.7 0 0 0 1.6 1h.2v4H21a1.7 1.7 0 0 0-1.6 1Z"
    />
  {:else if name === 'shield'}
    <path d="M12 3 4 6v5c0 5.2 3.4 8.4 8 10 4.6-1.6 8-4.8 8-10V6Z" />
    <path d="m9 12 2 2 4-4" />
  {:else if name === 'screen'}
    <rect x="3" y="4" width="18" height="14" rx="2" />
    <path d="M8 21h8M12 18v3M12 14V8M9 11l3-3 3 3" />
  {:else if name === 'focus'}
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <path d="M16 4v16" />
  {:else if name === 'grid'}
    <rect x="3" y="4" width="18" height="16" rx="2" />
    <path d="M12 4v16" />
  {:else if name === 'fullscreen'}
    <path d="M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5" />
  {:else if name === 'exit-fullscreen'}
    <path d="M3 8h5V3m8 0v5h5M8 21v-5H3m18 0h-5v5" />
  {:else if name === 'pip'}
    <rect x="2" y="4" width="20" height="16" rx="2" />
    <rect x="12" y="11" width="7" height="6" rx="1" />
  {:else if name === 'popout'}
    <path d="M13 4h7v7m0-7-9 9M9 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4" />
  {:else if name === 'sparkles'}
    <path
      d="m12 3 1.4 4.1L17.5 8.5l-4.1 1.4L12 14l-1.4-4.1-4.1-1.4 4.1-1.4ZM19 15l.7 2.3L22 18l-2.3.7L19 21l-.7-2.3L16 18l2.3-.7Z"
    />
  {:else if name === 'trash'}
    <path d="M4 7h16M9 7V4h6v3M18 7l-1 14H7L6 7M10 11v6M14 11v6" />
  {:else if name === 'threads'}
    <path d="M7 3v12a4 4 0 0 0 4 4h8M3 7h8M15 15l4 4-4 4" />
  {:else if name === 'user'}
    <circle cx="12" cy="8" r="4" />
    <path d="M4 21a8 8 0 0 1 16 0" />
  {:else if name === 'user-check'}
    <circle cx="9" cy="8" r="3.5" />
    <path d="M2.5 20a6.5 6.5 0 0 1 11.2-4.5M16 14l2 2 4-4" />
  {:else if name === 'user-clock'}
    <circle cx="9" cy="8" r="3.5" />
    <path d="M2.5 20a6.5 6.5 0 0 1 10.5-5.1" />
    <circle cx="18" cy="16" r="4" />
    <path d="M18 14.3V16l1.2.8" />
  {:else if name === 'user-minus'}
    <circle cx="9" cy="8" r="3.5" />
    <path d="M2.5 20a6.5 6.5 0 0 1 13 0M16 11h6" />
  {:else if name === 'user-plus'}
    <circle cx="9" cy="8" r="3.5" />
    <path d="M2.5 20a6.5 6.5 0 0 1 13 0M19 8v6M16 11h6" />
  {:else if name === 'users'}
    <circle cx="9" cy="7" r="4" />
    <path d="M2 21v-2a6 6 0 0 1 6-6h2a6 6 0 0 1 6 6v2M16 3.5a4 4 0 0 1 0 7M18 14a5 5 0 0 1 4 5v2" />
  {:else if name === 'upload'}
    <path d="M12 16V4m0 0-5 5m5-5 5 5M4 20h16" />
  {:else if name === 'video'}
    <rect x="3" y="6" width="13" height="12" rx="2" />
    <path d="m16 10 5-3v10l-5-3Z" />
  {:else if name === 'camera-flip'}
    <path
      d="M4 8a2 2 0 0 1 2-2h2l1.4-2h5.2L16 6h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2Z"
    />
    <path d="M9.5 11.5a3 3 0 0 1 5-1m.5 0v-2m0 2h-2M14.5 13.5a3 3 0 0 1-5 1m-.5 0v2m0-2h2" />
  {:else if name === 'video-off'}
    <path
      d="m3 3 18 18M10.5 6H5a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h9a2 2 0 0 0 2-2v-1.5M16 9.5 21 7v10l-2.2-1.1"
    />
  {:else if name === 'volume'}
    <path d="M11 5 6 9H3v6h3l5 4ZM15 9a4 4 0 0 1 0 6M18 6a8 8 0 0 1 0 12" />
  {:else if name === 'x'}
    <path d="M6 6l12 12M18 6 6 18" />
  {/if}
</svg>
