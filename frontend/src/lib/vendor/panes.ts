import { ApiError, userErrorMessage } from '$lib/api/client';
import type { AffiliatePane } from './affiliate';

export type Entry = Record<string, string | boolean>;
export interface BasePane {
  id: string;
  title: string;
  description: string;
  fields: { key: string; label: string; type?: string; placeholder?: string }[];
  version: number;
  actions: [string, string][];
}

export interface GenericPane extends BasePane {
  records: Entry[];
  presets?: never;
}

export type Pane = GenericPane | AffiliatePane;

export function paneError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === 'VENDOR_CONFIGURATION_INVALID' && typeof error.detail.reason === 'string')
      return error.detail.reason;
    if (error.code === 'VENDOR_CONFIGURATION_STALE')
      return 'The configuration changed. Refresh this page before editing.';
  }
  return userErrorMessage(error, 'Could not complete this request.');
}
