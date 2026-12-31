// Package catalog describes application settings and service-specific mounts.
package catalog

import (
	"crypto/sha256"
	_ "embed"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

//go:generate python3 generate.py
//go:embed metadata.json
var metadata []byte
var Fields map[string]string
var Bounds map[string]map[string]int64
var Roles map[string][]string

func init() {
	var data struct {
		Fields map[string]string
		Bounds map[string]map[string]int64
		Roles  map[string][]string
	}
	if err := json.Unmarshal(metadata, &data); err != nil {
		panic(err)
	}
	Fields, Roles, Bounds = data.Fields, data.Roles, data.Bounds
}

var Reference = regexp.MustCompile("^[a-z][a-z0-9_]{0,100}$")

func SecretName(key string) string {
	switch key {
	case "KAEDE_SECRET_KEY":
		return "application_key"
	case "KAEDE_GATEWAY_SECRET_KEY":
		return "gateway_key"
	}
	return strings.ToLower(key)
}

// RoleEnvironment passes only public values and file paths to each process.
func RoleEnvironment(role string, values, credentials map[string]string) (map[string]string, map[string]string, error) {
	keys, ok := Roles[role]
	if !ok {
		return nil, nil, fmt.Errorf("unknown service role")
	}
	env, mounts := map[string]string{}, map[string]string{}
	if role == "preflight" {
		keys = append(append([]string{}, keys...), "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_TURN_CERT_PATH", "LIVEKIT_TURN_KEY_PATH")
	}
	for _, key := range keys {
		if role == "worker" && InteractionSetting(key) {
			continue
		}
		dest := key
		if role == "gateway" && key == "KAEDE_SECRET_KEY" {
			key = "KAEDE_GATEWAY_SECRET_KEY"
		}
		if role == "gateway" && key == "KAEDE_GATEWAY_SECRET_KEY" {
			dest = "KAEDE_SECRET_KEY"
		}
		if key == "KAEDE_VOICE_API_KEY" && credentials["LIVEKIT_API_KEY"] != "" {
			key = "LIVEKIT_API_KEY"
		}
		if key == "KAEDE_VOICE_API_SECRET" && credentials["LIVEKIT_API_SECRET"] != "" {
			key = "LIVEKIT_API_SECRET"
		}
		if ref, exists := credentials[key]; exists {
			if Fields[key] != "secret" || !Reference.MatchString(ref) {
				return nil, nil, fmt.Errorf("invalid credential reference for %s", key)
			}
			if _, exists := values[key]; exists {
				return nil, nil, fmt.Errorf("conflicting credential sources for %s", key)
			}
			mounts[ref] = "/run/secrets/" + ref
			env[dest+"_FILE"] = mounts[ref]
		} else if v, exists := values[key]; exists {
			if Fields[key] == "secret" {
				return nil, nil, fmt.Errorf("credential %s must be mounted", key)
			}
			env[dest] = v
		}
	}
	switch role {
	case "storage-init", "scheduler", "photodna":
	case "migrate":
		env["KAEDE_SERVICE_ROLE"] = "migration"
	default:
		env["KAEDE_SERVICE_ROLE"] = role
	}
	if role == "api" || role == "worker" || role == "migrate" || role == "preflight" {
		env["KAEDE_MEDIA_CLAMAV_HOST"] = "clamav"
	}
	if role == "api" {
		env["KAEDE_PUSH_RELAY_VOIP_AVAILABLE"] = strconv.FormatBool(credentials["KAEDE_PUSH_RELAY_APNS_KEY_B64"] != "")
	}
	return env, mounts, nil
}

// LegacyEnvironment reproduces old Secret inputs only for unmodified releases.
// Use RoleEnvironment for installations that have adopted credential files.
func LegacyEnvironment(role string, values map[string]string) map[string]string {
	return LegacyEnvironmentForKeys(role, values, Roles[role])
}

func LegacyEnvironmentForKeys(role string, values map[string]string, keys []string) map[string]string {
	env := map[string]string{}
	if role == "preflight" {
		for k, v := range values {
			env[k] = v
		}
	} else {
		for _, k := range keys {
			if v, ok := values[k]; ok {
				env[k] = v
			}
		}
	}
	switch role {
	case "scheduler", "storage-init":
	case "migrate":
		env["KAEDE_SERVICE_ROLE"] = "migration"
	default:
		env["KAEDE_SERVICE_ROLE"] = role
	}
	switch role {
	case "gateway":
		env["KAEDE_SECRET_KEY"] = values["KAEDE_GATEWAY_SECRET_KEY"]
	case "api", "worker", "migrate", "preflight":
		env["KAEDE_VOICE_API_KEY"] = values["LIVEKIT_API_KEY"]
		env["KAEDE_VOICE_API_SECRET"] = values["LIVEKIT_API_SECRET"]
		env["KAEDE_MEDIA_CLAMAV_HOST"] = "clamav"
	}
	if role == "api" {
		env["KAEDE_PUSH_RELAY_VOIP_AVAILABLE"] = strconv.FormatBool(values["KAEDE_PUSH_RELAY_APNS_KEY_B64"] != "")
	}
	return env
}

// PublicEnvironment matches the signed-out service in stack.py. The derived
// key has no authority over stored data. Never pass the source credentials.
func PublicEnvironment(env map[string]string, gateway, raw string) {
	key := sha256.Sum256([]byte("kaede-public-role:" + gateway))
	env["KAEDE_SECRET_KEY"] = base64.URLEncoding.EncodeToString(key[:])
	var profiles map[string]map[string]any
	if json.Unmarshal([]byte(raw), &profiles) != nil || profiles == nil {
		return
	}
	for name, profile := range profiles {
		if profile == nil {
			delete(profiles, name)
			continue
		}
		for field, value := range profile {
			switch field {
			case "provider", "publisher_id", "channel_id":
				if _, ok := value.(string); !ok {
					delete(profile, field)
				}
			default:
				profile[field] = "redacted"
			}
		}
	}
	data, err := json.Marshal(profiles)
	if err == nil {
		env["KAEDE_AFFILIATE_CREDENTIALS"] = string(data)
	}
}
