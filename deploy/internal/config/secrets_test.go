package config

import (
	"bytes"
	"encoding/json"
	"filippo.io/age"
	"io"
	"os"
	"path/filepath"
	"testing"
)

func TestRecoveryAndRotation(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "kaede.yaml")
	s, err := New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	id, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("backup.recipient", id.Recipient().String()); err != nil {
		t.Fatal(err)
	}
	if err = s.Save(path); err != nil {
		t.Fatal(err)
	}
	dest := filepath.Join(dir, "root.age")
	digest, err := s.ExportRoot(dest)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.ExportRoot(dest); err == nil {
		t.Fatal("overwrote root export")
	}
	ciphertext, err := ReadPrivate(dest)
	if err != nil || bytes.Contains(ciphertext, []byte(s.Secrets["application_key"])) {
		t.Fatal("unprotected recovery material")
	}
	reader, err := age.Decrypt(bytes.NewReader(ciphertext), id)
	if err != nil {
		t.Fatal(err)
	}
	data, err := io.ReadAll(reader)
	var backup rootMaterial
	if err != nil || json.Unmarshal(data, &backup) != nil || backup.Credentials["KAEDE_SECRET_KEY"] != s.Secrets["application_key"] || len(backup.Credentials) != 3 {
		t.Fatal("wrong root material")
	}
	identity := filepath.Join(dir, "identity")
	if err = atomic(identity, []byte(id.String()+"\n")); err != nil {
		t.Fatal(err)
	}
	base := filepath.Join(dir, ".kaede", "revisions", s.Revision, "secrets")
	lost := filepath.Join(base, s.Config.Credentials["KAEDE_SECRET_KEY"])
	if err = os.Remove(lost); err != nil {
		t.Fatal(err)
	}
	if _, err = RecoverRoot(path, dest, identity, "wrong", true); err == nil {
		t.Fatal("untrusted export accepted")
	}
	other := filepath.Join(base, s.Config.Credentials["KAEDE_GATEWAY_SECRET_KEY"])
	if err = atomic(other, []byte("conflicting")); err != nil {
		t.Fatal(err)
	}
	if _, err = RecoverRoot(path, dest, identity, digest, true); err == nil {
		t.Fatal("conflicting key accepted")
	}
	if err = atomic(other, []byte(backup.Credentials["KAEDE_GATEWAY_SECRET_KEY"])); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(dir, ".kaede", "state", "pending")
	if err = atomic(marker, []byte("00000000000000000000000000000000")); err != nil {
		t.Fatal(err)
	}
	if _, err = RecoverRoot(path, dest, identity, digest, true); err == nil {
		t.Fatal("crossed an unfinished credential edit")
	}
	if err = atomic(marker, []byte(s.Revision)); err != nil {
		t.Fatal(err)
	}
	missing, err := RecoverRoot(path, dest, identity, digest, false)
	if err != nil || len(missing) != 1 || missing[0] != "KAEDE_SECRET_KEY" {
		t.Fatal("incorrect recovery preview", err)
	}
	if _, err = os.Lstat(lost); !os.IsNotExist(err) {
		t.Fatal("preview wrote a key")
	}
	if data, err = private(marker); err != nil || string(data) != s.Revision {
		t.Fatal("preview changed the pending marker")
	}
	if _, err = RecoverRoot(path, dest, identity, digest, true); err != nil {
		t.Fatal(err)
	}
	if missing, err = RecoverRoot(path, dest, identity, digest, true); err != nil || len(missing) != 0 {
		t.Fatal("retry changed credentials", err)
	}
	if restored, err := Open(path); err != nil || !equal(restored.Secrets, s.Secrets) || restored.Revision != s.Revision {
		t.Fatal("failed to recover the exact revision", err)
	}
	if _, err = os.Lstat(marker); !os.IsNotExist(err) {
		t.Fatal("committed edit still pending after reopen")
	}
	for _, key := range []string{"KAEDE_SECRET_KEY", "KAEDE_SAFETY_EVIDENCE_KEY", "POSTGRES_PASSWORD", "DRAGONFLY_PASSWORD"} {
		if _, _, err = s.PrepareSecret(key, "", true); err == nil {
			t.Fatal("unsafe key rotation")
		}
	}
	if value, err := s.ReplaceApplicationKey(); err == nil || value != "" {
		t.Fatal("replaced an installed application key")
	}
	if value, err := s.ReplaceEvidenceKey(); err == nil || value != "" {
		t.Fatal("allowed replacement of a live evidence key")
	}
	old := s.Secrets["kaede_proxy_secret"]
	draft, change, err := s.PrepareSecret("KAEDE_PROXY_SECRET", "", true)
	if err != nil || !change.Maintenance || draft.Secrets["kaede_proxy_secret"] == old || s.Secrets["kaede_proxy_secret"] != old {
		t.Fatal("incorrect staged service rotation", err)
	}
	if err = draft.Save(path); err != nil {
		t.Fatal(err)
	}
	if _, err = RecoverRoot(path, dest, identity, digest, true); err == nil {
		t.Fatal("old export accepted after revision change")
	}
	saved, err := Open(path)
	if err != nil || saved.Revision == s.Revision || saved.Secrets["kaede_proxy_secret"] != draft.Secrets["kaede_proxy_secret"] || saved.Secrets["application_key"] != s.Secrets["application_key"] {
		t.Fatal("bad rotation after restart")
	}
	original, err := os.ReadFile(filepath.Join(dir, ".kaede", "revisions", s.Revision, "secrets", "kaede_proxy_secret"))
	if err != nil || string(original) != old {
		t.Fatal("rotation deleted rollback credential")
	}
}

func TestRestoreApplicationKeyEncoding(t *testing.T) {
	s, err := New("community", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	original := s.Secrets["application_key"]
	s.Secrets["application_key"] = original[:42] + "!"
	if old, err := s.ReplaceApplicationKey(); err == nil || old != "" || s.Secrets["application_key"] != original[:42]+"!" {
		t.Fatal("accepted or changed an invalid key")
	}
	s.Secrets["application_key"] = original + "="
	if old, err := s.ReplaceApplicationKey(); err != nil || old != original+"=" || s.Secrets["application_key"] == original {
		t.Fatal("failed to rotate a padded legacy key", err)
	}
}
