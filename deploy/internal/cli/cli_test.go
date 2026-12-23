//go:build unix

package cli

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestOfflineConfiguration(t *testing.T) {
	root := t.TempDir()
	path := filepath.Join(root, "kaede.yaml")
	run := func(code int, args ...string) {
		t.Helper()
		var out, stderr bytes.Buffer
		got := Run(append([]string{"--config", path, "--output", "json", "--non-interactive"}, args...), &out, &stderr)
		if got != code || !json.Valid(out.Bytes()) || stderr.Len() != 0 || strings.Contains(out.String(), "private-marker") {
			t.Fatalf("status %d, expected %d, malformed or unsafe result", got, code)
		}
	}
	read := func(p string) string {
		t.Helper()
		data, err := os.ReadFile(p)
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}
	run(2, "init", "--domain", "chat.example.org")
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("unconfirmed setup touched the configuration")
	}
	run(0, "init", "--domain", "chat.example.org", "--yes")
	state := filepath.Join(root, ".kaede", "state", "current")
	original := read(state)
	key := func() string {
		return read(filepath.Join(root, ".kaede", "revisions", read(state), "secrets", "application_key"))
	}
	firstKey := key()
	run(2, "init", "--domain", "another.example.org", "--yes")
	run(2, "config", "set", "settings.KAEDE_SECRET_KEY", "private-marker", "--yes")
	if original != read(state) {
		t.Fatal("rejected writes changed the saved revision")
	}
	run(0, "config", "set", "federation.replicas.total", "1TiB", "--yes")
	if original == read(state) || key() != firstKey {
		t.Fatal("budget change must advance revision while preserving credentials")
	}
	run(0, "config", "validate")
	if !json.Valid([]byte(read(filepath.Join(root, "kaede.schema.json")))) {
		t.Fatal("invalid editor schema")
	}
}
