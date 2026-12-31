package catalog

import (
	"maps"
	"slices"
	"strings"
)

var storageRoles = []string{"media", "image", "animation", "background-removal", "video", "safety", "federation", "bots", "maintenance"}

// Needs returns whether a pool needs credentials and network access for a service.
// A nil assignment denotes the combined legacy worker.
func Needs(roles []string, service string) bool {
	if len(roles) == 0 {
		return true
	}
	switch service {
	case "garage":
		return slices.ContainsFunc(roles, func(r string) bool { return slices.Contains(storageRoles, r) })
	case "meilisearch", "search":
		return slices.Contains(roles, "search") || slices.Contains(roles, "maintenance")
	case "photodna", "clamav":
		return slices.Contains(roles, "media") || slices.Contains(roles, "animation")
	case "postgres", "dragonfly":
		return true
	default:
		return slices.Contains(roles, service)
	}
}

// InteractionSetting identifies flags and keys used only by request handlers.
// The legacy catalog retains them for installations that predate file mounts.
func InteractionSetting(key string) bool {
	switch key {
	case "KAEDE_KLIPY_ENABLED", "KAEDE_KLIPY_API_KEY", "KAEDE_TURNSTILE_ENABLED", "KAEDE_TURNSTILE_SITE_KEY", "TURNSTILE_SECRET":
		return true
	}
	return false
}

// PoolEnvironment limits each worker to the union of its role credentials.
func PoolEnvironment(roles []string, values, credentials map[string]string) (map[string]string, map[string]string, error) {
	values = maps.Clone(values)
	credentials = maps.Clone(credentials)
	for key, service := range map[string]string{
		"KAEDE_MEDIA_S3_ACCESS_KEY": "garage", "KAEDE_MEDIA_S3_SECRET_KEY": "garage", "KAEDE_MEDIA_S3_SESSION_TOKEN": "garage",
		"KAEDE_CLOUDFLARE_PURGE_TOKEN": "maintenance", "KAEDE_SEARCH_MASTER_KEY": "search", "KAEDE_SMTP_URL": "email", "KAEDE_MAILTRAP_API_TOKEN": "email",
		"KAEDE_VOICE_API_KEY": "voice", "KAEDE_VOICE_API_SECRET": "voice", "LIVEKIT_API_KEY": "voice", "LIVEKIT_API_SECRET": "voice",
		"KAEDE_PHOTODNA_SUBSCRIPTION_KEY": "photodna", "KAEDE_PHOTODNA_SCANNER_TOKEN": "photodna",
	} {
		if !Needs(roles, service) {
			delete(credentials, key)
		}
	}
	if !Needs(roles, "push") {
		for k := range credentials {
			if strings.HasPrefix(k, "KAEDE_PUSH_") {
				delete(credentials, k)
			}
		}
		for k := range values {
			if strings.HasPrefix(k, "KAEDE_PUSH_RELAY_APNS_") {
				delete(values, k)
			}
		}
	}
	if !Needs(roles, "safety") && !Needs(roles, "photodna") && !Needs(roles, "image") && !Needs(roles, "background-removal") {
		delete(credentials, "KAEDE_SAFETY_EVIDENCE_KEY")
	}
	if !Needs(roles, "photodna") {
		delete(values, "PHOTODNA_EDGEHASHGENERATOR")
		delete(values, "KAEDE_PHOTODNA_SCANNER_URL")
	}
	env, mounts, err := RoleEnvironment("worker", values, credentials)
	if err == nil && len(roles) > 0 {
		env["KAEDE_WORKER_ROLES"] = strings.Join(roles, ",")
	}
	return env, mounts, err
}
