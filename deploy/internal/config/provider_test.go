package config

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestProviderReplacement(t *testing.T) {
	s, err := New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "replacement")
	replace := func(s *Snapshot, key, value string) (*Snapshot, SecretChange, error) {
		if err := atomic(file, []byte(value)); err != nil {
			t.Fatal(err)
		}
		return s.PrepareSecret(key, file, true)
	}
	if _, _, err := replace(s, adminToken, strings.Repeat("n", 40)); err == nil {
		t.Fatal("enabled admin access through rotation")
	}
	t.Run("explicit admin setup", func(t *testing.T) {
		draft, err := s.Copy()
		if err != nil {
			t.Fatal(err)
		}
		if err = draft.SupplyCredential(adminToken, file); err != nil {
			t.Fatal(err)
		}
		if credential(draft, adminToken) != strings.Repeat("n", 40) || draft.SupplyCredential(adminToken, file) == nil {
			t.Fatal("admin setup did not require explicit rotation for a configured token")
		}
	})
	t.Run("affiliate private fields", func(t *testing.T) {
		draft, err := s.Copy()
		if err != nil {
			t.Fatal(err)
		}
		const original = `{"eu":{"provider":"vendor","access_token":"prior"}}`
		if err = draft.SetSecret(affiliate, original); err != nil {
			t.Fatal(err)
		}
		for _, bad := range []string{
			`{"eu":{"provider":"other","access_token":"new"}}`,
			`{"eu":{"provider":"vendor","access_token":"new","access_token":"again"}}`,
			`{"eu":{"provider":"vendor","access_token":"redacted"}}`,
			`{"eu":{"provider":"vendor","password":"new"}}`,
		} {
			if _, _, err := replace(draft, affiliate, bad); err == nil {
				t.Fatal("accepted ambiguous profile or changed public data")
			}
		}
		const updated = `{"eu":{"access_token":"new","provider":"vendor"}}`
		next, change, err := replace(draft, affiliate, updated)
		if err != nil || !slices.Equal(change.Roles, []string{"api"}) || credential(next, affiliate) != updated || credential(draft, affiliate) != original {
			t.Fatal("incorrect affiliate rotation", change.Roles, err)
		}
	})
	encode := base64.StdEncoding.EncodeToString
	signing := func(key any) string {
		der, err := x509.MarshalPKCS8PrivateKey(key)
		if err != nil {
			t.Fatal(err)
		}
		return string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}))
	}
	apple, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	firebase, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	account := func(endpoint string) string {
		raw, err := json.Marshal(map[string]string{"type": "service_account", "client_email": "test@example.org", "project_id": "test", "token_uri": endpoint, "private_key": signing(firebase)})
		if err != nil {
			t.Fatal(err)
		}
		return encode(raw)
	}
	if err := s.Config.SetFields(map[string]string{paths[relayID]: "ABCDEFGHIJ", paths["KAEDE_PUSH_RELAY_APNS_TEAM_ID"]: "TEAM123456"}); err != nil {
		t.Fatal(err)
	}
	pair := relayID + "=1234567890\n" + relayAPNS + "="
	for _, tc := range []struct{ key, role, bad, good string }{
		{adminToken, "api", "change-me" + strings.Repeat("x", 32), strings.Repeat("n", 40)},
		{relayFCM, "worker", account("https://example.org/token"), account("https://oauth2.googleapis.com/token")},
		{relayAPNS, "worker", pair + encode([]byte(signing(firebase))), pair + encode([]byte(signing(apple)))},
	} {
		t.Run(tc.key, func(t *testing.T) {
			s, err := s.Copy()
			if err != nil {
				t.Fatal(err)
			}
			if err := s.SetSecret(tc.key, "old"); err != nil {
				t.Fatal(err)
			}
			if _, _, err := replace(s, tc.key, tc.bad); err == nil || strings.Contains(err.Error(), tc.bad) {
				t.Fatal("bad credential accepted or disclosed")
			}
			draft, change, err := replace(s, tc.key, tc.good+"\n")
			if err != nil {
				t.Fatal(err)
			}
			if !slices.Contains(change.Roles, tc.role) || credential(s, tc.key) != "old" || credential(draft, tc.key) != strings.TrimPrefix(tc.good, pair) {
				t.Fatal("incorrect role or replacement", change.Roles)
			}
			if tc.key == relayAPNS && (draft.Config.Settings[relayID] != "1234567890" || s.Config.Settings[relayID] != "ABCDEFGHIJ") {
				t.Fatal("key ID not staged atomically")
			}
			if err := CompatibleSettings(s, draft); err != nil {
				t.Fatal(err)
			}
		})
	}
}
