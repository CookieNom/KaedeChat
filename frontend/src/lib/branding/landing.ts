import { isNativeDesktop } from '$lib/platform/native';
import {
  normalizeLandingVariant,
  resolveOperatorLegalConfig,
  type OperatorLegalConfig
} from './public-build-config';

export { normalizeLandingVariant, type LandingPageVariant } from './public-build-config';

// Never reuse settings across origins, even if a reverse proxy shares the static image.
export async function publicConfiguration(signal?: AbortSignal): Promise<Record<string, string>> {
  const response = await fetch('/api/v1/public-config', {
    cache: 'no-store',
    credentials: 'omit',
    mode: 'same-origin',
    redirect: 'error',
    signal
  });
  if (!response.ok) throw new Error('Could not load server settings.');
  const data: unknown = await response.json();
  if (!data || typeof data !== 'object' || Array.isArray(data))
    throw new Error('Invalid public configuration.');
  const settings: Record<string, string> = {};
  for (const [key, value] of Object.entries(data)) {
    if (value === null) continue;
    if (typeof value !== 'string') throw new Error('Invalid public configuration.');
    settings[key] = value;
  }
  return settings;
}

export async function loadLanding(signal?: AbortSignal) {
  const values = isNativeDesktop() ? {} : await publicConfiguration(signal);
  const variant = normalizeLandingVariant(values.KAEDE_LANDING_PAGE);
  return {
    isCustomLanding: variant === 'custom',
    operatorLegalConfig: resolveOperatorLegalConfig(values, variant)
  };
}

// Native registration reads this hidden prerendered template as text only.
// Keep these markers in sync with app/auth/native_registration.py.
export type PolicyFields = Omit<OperatorLegalConfig, 'minimumAge'> & {
  minimumAge: number | string;
};
export const policyTemplate: PolicyFields = {
  instanceName: '@LEGAL_INSTANCE_NAME@',
  operatorName: '@LEGAL_OPERATOR_NAME@',
  contactEmail: '@LEGAL_CONTACT_EMAIL@',
  effectiveDate: '@LEGAL_EFFECTIVE_DATE@',
  minimumAge: '@LEGAL_MINIMUM_AGE@',
  jurisdiction: '@LEGAL_JURISDICTION@'
};
