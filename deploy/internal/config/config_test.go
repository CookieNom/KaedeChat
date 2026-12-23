package config

import (
	"bytes"
	"encoding/base64"
	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const sample = `version: 1
domain: chat.example
profile: community
federation:
  replicas:
    per_guild: 2GiB
    per_origin: 5GiB
    total: 10GiB
  remote_media:
    total: 5GiB
    retention_days: 7
  history:
    bulk_import: false # manual access only
`

func TestSchema(t *testing.T) {
	c, err := Parse([]byte(sample))
	if err != nil {
		t.Fatal(err)
	}
	if c.Settings["KAEDE_FEDERATION_REPLICA_MAX_BYTES_TOTAL"] != "10737418240" {
		t.Fatal("size conversion failed")
	}
	for _, pair := range [][2]string{{"10GiB", "1GiB"}, {"10GiB", "1234"}, {"7", "07"}, {"7", "'7'"}, {"false", "on"}, {"false", "True"}, {"false", "!!bool false"}, {"community", "&profile community"}, {"chat.example", "*profile"}, {"per_guild", "per_room"}, {"10GiB", "18446744073709551615TiB"}} {
		if _, err = Parse([]byte(strings.Replace(sample, pair[0], pair[1], 1))); err == nil {
			t.Errorf("accepted invalid %s", pair[1])
		}
	}
	for _, extra := range []string{"domain: chat.example", "---\nversion: 1", "settings:\n  KAEDE_SECRET_KEY: PRIVATE", "settings:\n  KAEDE_MEDIA_S3_ENDPOINT: https://user:PRIVATE@host", "settings:\n  1: bad", "credentials:\n  KAEDE_SECRET_KEY: ../PRIVATE", "settings:\n  <<: {KAEDE_DOMAIN: example}"} {
		if _, err = Parse([]byte(sample + extra)); err == nil || strings.Contains(err.Error(), "PRIVATE") {
			t.Errorf("unexpected error %v", err)
		}
	}
	if err = c.Set("federation.replicas.total", "12GiB"); err != nil {
		t.Fatal(err)
	}
	data, err := c.YAML()
	if err != nil || string(data) != strings.Replace(sample, "10GiB", "12GiB", 1) {
		t.Fatal("unrelated change to edited YAML")
	}
}
func TestLegacyIsolation(t *testing.T) {
	data, err := os.ReadFile("../../.env.schema")
	if err != nil {
		t.Fatal(err)
	}
	data = append(data, []byte("\nEXTRA='$HOME=a # PRIVATE'\nTURNSTILE_SECRET='  PRIVATE  '\n")...)
	s, err := ImportLegacy(data, "production")
	if err != nil {
		t.Fatal(err)
	}
	public, _ := s.Config.YAML()
	if bytes.Contains(public, []byte("PRIVATE")) || s.Quarantine["EXTRA"] != "$HOME=a # PRIVATE" || s.Secrets["turnstile_secret"] != "  PRIVATE  " {
		t.Fatal("literal handling or isolation failed")
	}
	if _, err = ImportLegacy(append(data, []byte("EXTRA=duplicate")...), "production"); err == nil {
		t.Fatal("duplicate accepted")
	}
	for role, key := range map[string]string{"gateway": "gateway_key", "api": "application_key", "preflight": "application_key"} {
		env, mounts, err := catalog.RoleEnvironment(role, s.Config.Settings, s.Config.Credentials)
		if err != nil {
			t.Fatal(err)
		}
		if env["KAEDE_SECRET_KEY_FILE"] != "/run/secrets/"+key {
			t.Fatal(role)
		}
		if role != "preflight" && mounts["application_key"] != "" && mounts["gateway_key"] != "" {
			t.Fatal("secret leak")
		}
		if role == "preflight" && (env["POSTGRES_PASSWORD_FILE"] == "" || env["DRAGONFLY_PASSWORD_FILE"] == "" || env["KAEDE_GATEWAY_SECRET_KEY_FILE"] == "") {
			t.Fatal("preflight missing credentials")
		}
	}
}
func TestSnapshot(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kaede.yaml")
	s, err := New("community", "chat.example")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	for _, ref := range []string{"application_key", "gateway_key"} {
		raw, err := base64.RawURLEncoding.DecodeString(s.Secrets[ref])
		if err != nil || len(raw) != 32 {
			t.Fatal("invalid generated application key")
		}
	}
	if s.Secrets["application_key"] == s.Secrets["gateway_key"] {
		t.Fatal("shared application and gateway keys")
	}
	first := s.Revision
	if err = s.Save(path); err != nil || first != s.Revision {
		t.Fatal("no-op changed revision", err)
	}
	other, _ := New("community", "chat.example")
	if other.Save(path) == nil {
		t.Fatal("overwrote existing install")
	}
	current, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if err = current.SetSecret("TURNSTILE_SECRET", "\n PRIVATE \n"); err != nil {
		t.Fatal(err)
	}
	if err = current.Save(path); err != nil {
		t.Fatal(err)
	}
	if s.Save(path) == nil {
		t.Fatal("accepted stale editor")
	}
	current, err = Open(path)
	if err != nil || current.Secrets["turnstile_secret"] != "\n PRIVATE \n" || current.Secrets["application_key"] != s.Secrets["application_key"] {
		t.Fatal("credential change not isolated", err)
	}
	secret := filepath.Join(filepath.Dir(path), ".kaede", "revisions", current.Revision, "secrets", "gateway_key")
	if err = os.Link(secret, path+".link"); err != nil {
		t.Fatal(err)
	}
	if _, err = Open(path); err == nil {
		t.Fatal("accepted linked secret")
	}
	if err = os.Remove(secret); err != nil {
		t.Fatal(err)
	}
	if _, err = Open(path); err == nil {
		t.Fatal("accepted missing secret")
	}
}

func TestRecoverStagedCredentials(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	state := filepath.Join(dir, ".kaede", "state")
	s, err := New("community", "chat.example")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	old := s.Revision
	if err = s.SetSecret("TURNSTILE_SECRET", "new secret"); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	// Simulate interruption after the working copy was published.
	if err = atomic(filepath.Join(state, "current"), []byte(old)); err != nil {
		t.Fatal(err)
	}
	if err = atomic(filepath.Join(state, "pending"), []byte(s.Revision)); err != nil {
		t.Fatal(err)
	}
	restored, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	if restored.Revision != s.Revision || restored.Secrets["turnstile_secret"] != "new secret" {
		t.Fatal("inconsistent revision")
	}
}
