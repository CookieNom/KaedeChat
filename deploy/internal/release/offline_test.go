package release

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestImageMirrors(t *testing.T) {
	path := filepath.Join(t.TempDir(), "map.json")
	write := func(s string) {
		if err := os.WriteFile(path, []byte(s), 0600); err != nil {
			t.Fatal(err)
		}
	}
	pin := "@sha256:" + strings.Repeat("d", 64)
	m := Manifest{Images: map[string]string{"backend": "ghcr.io/app/server" + pin, "db": "ghcr.io/sql/cluster:16.15" + pin}}
	for _, s := range []string{
		`{"backend":"foo.tld/app"}`,
		`{"backend":"foo.tld/app","db":"foo.tld/app"}`,
		`{"backend":"foo.tld/app","db":"foo.tld/db:latest"}`,
		`{"backend":"foo.tld/app","db":"secret@foo.tld/db"}`,
		`{"backend":"foo.tld/app","db":"foo.tld/db","db":"foo.tld/new"}`,
		`{"backend":"foo.tld/app","db":"foo/../db"}`,
		`{"backend":"foo.tld/app","db":"foo.tld:99999/db"}`,
	} {
		write(s)
		if Remap(path, &m) == nil {
			t.Fatal("invalid map accepted")
		}
	}
	write(`{"backend":"foo.tld:443/app","db":"foo.tld/db"}`)
	if err := Remap(path, &m); err != nil {
		t.Fatal(err)
	}
	if m.Images["backend"] != "foo.tld:443/app"+pin || m.Images["db"] != "foo.tld/db:16.15"+pin {
		t.Fatal("lost signed digest or database tag")
	}
	if Independent(path, filepath.Dir(path)) == nil || Independent(path, t.TempDir()) != nil {
		t.Fatal("offline trust root must be independent")
	}
}
