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
	if err = s.ExportRoot(dest); err != nil {
		t.Fatal(err)
	}
	if err = s.ExportRoot(dest); err == nil {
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
	for _, key := range []string{"KAEDE_SECRET_KEY", "KAEDE_SAFETY_EVIDENCE_KEY", "POSTGRES_PASSWORD", "DRAGONFLY_PASSWORD"} {
		if _, _, err = s.PrepareSecret(key, "", true); err == nil {
			t.Fatal("unsafe key rotation")
		}
	}
	old := s.Secrets["kaede_proxy_secret"]
	draft, change, err := s.PrepareSecret("KAEDE_PROXY_SECRET", "", true)
	if err != nil || !change.Maintenance || draft.Secrets["kaede_proxy_secret"] == old || s.Secrets["kaede_proxy_secret"] != old {
		t.Fatal("incorrect staged service rotation", err)
	}
	if err = draft.Save(path); err != nil {
		t.Fatal(err)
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
