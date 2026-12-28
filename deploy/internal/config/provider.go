package config

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rsa"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"regexp"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/legacy"
)

const (
	adminToken = "KAEDE_ADMIN_TOKEN"
	affiliate  = "KAEDE_AFFILIATE_CREDENTIALS"
	relayFCM   = "KAEDE_PUSH_RELAY_FCM_SERVICE_ACCOUNT_B64"
	relayAPNS  = "KAEDE_PUSH_RELAY_APNS_KEY_B64"
	relayID    = "KAEDE_PUSH_RELAY_APNS_KEY_ID"
)

var adminPattern = regexp.MustCompile("^[A-Za-z0-9._~-]{32,256}$")
var appleID = regexp.MustCompile("^[A-Z0-9]{10}$")

func signingKey(data []byte) any {
	block, rest := pem.Decode(data)
	if block == nil || block.Type != "PRIVATE KEY" || len(bytes.TrimSpace(rest)) != 0 {
		return nil
	}
	key, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil
	}
	return key
}

func validFirebase(value string) bool {
	raw, err := base64.StdEncoding.DecodeString(value)
	var fields map[string]any
	if err != nil || strings.ContainsAny(value, "\r\n") || len(raw) > 64*1024 || json.Unmarshal(raw, &fields) != nil || fields["type"] != "service_account" || fields["token_uri"] != "https://oauth2.googleapis.com/token" {
		return false
	}
	for _, name := range []string{"project_id", "client_email", "private_key"} {
		if v, ok := fields[name].(string); !ok || strings.TrimSpace(v) == "" {
			return false
		}
	}
	_, ok := signingKey([]byte(fields["private_key"].(string))).(*rsa.PrivateKey)
	return ok
}

// Keep the signed-out profile projection and field names fixed. Reject
// duplicate names before decoding to maps, which would silently collapse them.
func affiliateRotation(old, next string) bool {
	if legacy.PublicProfiles(old) == "" || legacy.PublicProfiles(next) == "" {
		return false
	}
	var a, b map[string]map[string]string
	if json.Unmarshal([]byte(old), &a) != nil || json.Unmarshal([]byte(next), &b) != nil || len(a) != len(b) {
		return false
	}
	changed := false
	for name, profile := range a {
		replacement, ok := b[name]
		if !ok || len(profile) != len(replacement) {
			return false
		}
		for field, previous := range profile {
			value, exists := replacement[field]
			if !exists {
				return false
			}
			if value == previous {
				continue
			}
			switch field {
			case "provider", "publisher_id", "channel_id":
				return false
			}
			if strings.TrimSpace(value) == "" || value == "redacted" {
				return false
			}
			changed = true
		}
	}
	return changed
}

// Only replace configured credentials. In particular, rotating a token must
// never enable admin access on an installation that had it disabled.
func (s *Snapshot) replaceProvider(key, file string) error {
	data, err := private(file)
	if err != nil {
		return errors.New("expected a private replacement credential file")
	}
	value := strings.TrimSuffix(strings.TrimSuffix(string(data), "\n"), "\r")
	switch key {
	case affiliate:
		if !affiliateRotation(credential(s, key), value) {
			return errors.New("replace private affiliate values while keeping the same profiles, fields and public identifiers")
		}
	case adminToken:
		lower := strings.ToLower(value)
		if !adminPattern.MatchString(value) || strings.HasPrefix(lower, "replace") || strings.HasPrefix(lower, "change-me") {
			return errors.New("expected a non-placeholder admin token of 32–256 URL-safe characters")
		}
	case relayFCM, "KAEDE_PUSH_FCM_SERVICE_ACCOUNT_B64":
		if !validFirebase(value) {
			return errors.New("expected a base64 Firebase service account with an RSA signing key and Google token endpoint")
		}
	case relayAPNS:
		fields, err := LegacyValues(data)
		id := fields[relayID]
		value = fields[relayAPNS]
		if err != nil || len(fields) != 2 || !appleID.MatchString(id) || id == s.Config.Settings[relayID] || s.Config.Settings["KAEDE_PUSH_RELAY_APNS_TEAM_ID"] == "" {
			return errors.New("supply the replacement APNs key and its new ten-character key ID together")
		}
		raw, err := base64.StdEncoding.DecodeString(value)
		if err != nil || len(raw) > 16*1024 {
			return errors.New("invalid base64 APNs key")
		}
		signing, ok := signingKey(raw).(*ecdsa.PrivateKey)
		if !ok || signing.Curve != elliptic.P256() {
			return errors.New("expected a PKCS#8 P-256 APNs key")
		}
		if err = s.Config.SetFields(map[string]string{paths[relayID]: strconv.Quote(id)}); err != nil {
			return err
		}
	default:
		return errors.New("unknown provider credential")
	}
	return s.SetSecret(key, value)
}
