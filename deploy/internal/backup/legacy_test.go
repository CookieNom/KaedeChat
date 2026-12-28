package backup

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// Run alongside the isolated rehearsal only. Build the old format from the
// disposable source, including the raw volume archives written by legacy.py.
func rehearseLegacy(t *testing.T, ctx context.Context, p project, s *config.Snapshot, opt compose.Options, recipient, identity string) (string, Receipt) {
	t.Helper()
	checked := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	dir := t.TempDir()
	checked(os.Chmod(dir, 0700))
	manifest := oldExport{Project: p.Name, Images: map[string]string{}, Files: map[string]string{}}
	write := func(name string, fn func(io.Writer) error) {
		f, e := os.OpenFile(filepath.Join(dir, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		checked(e)
		hash := sha256.New()
		checked(fn(io.MultiWriter(f, hash)))
		checked(f.Close())
		manifest.Files[name] = fmt.Sprintf("%x", hash.Sum(nil))
	}
	for _, name := range []string{"postgres", "dragonfly", "garage"} {
		manifest.Images[name] = opt.Images[name]
	}
	manifest.Images["clamav"] = "clamav/clamav:1.5.3"
	// The previous Community export predates the federation schema.
	checked(p.run("prepare pre-federation fixture", nil, nil, "run", "--no-deps", "--rm", "-T", "migrate", "alembic", "downgrade", "f627bce216a9"))
	env, err := s.Environment()
	checked(err)
	write("operator.env", func(w io.Writer) error {
		for k, v := range env {
			if _, e := fmt.Fprintf(w, "%s=%s\n", k, v); e != nil {
				return e
			}
		}
		return nil
	})
	write("postgres.dump", func(w io.Writer) error { return p.database(nil, w, "pg_dump", "-U", "kaede", "-d", "kaede", "-Fc") })
	checked(p.run("stop test data services", nil, nil, "stop", "postgres", "dragonfly", "garage"))
	for _, volume := range []string{"garage-data", "garage-meta", "dragonfly-data"} {
		write(volume+".tar", func(w io.Writer) error {
			return p.run("snapshot "+volume, nil, w, "run", "--no-deps", "--rm", "-T", "--user", "0:0", "--cap-add", "DAC_OVERRIDE", "--volume", p.Name+"_"+volume+":/from:ro", "api", "python", "-c", "import tarfile,sys\nwith tarfile.open(fileobj=sys.stdout.buffer,mode='w|') as tar: tar.add('/from', arcname='.')")
		})
	}
	data, err := json.Marshal(manifest)
	checked(err)
	checked(os.WriteFile(filepath.Join(dir, "backup.json"), data, 0600))
	opt.SubnetPool = "10.222.8.0/21"
	archive := filepath.Join(dir, "legacy.age")
	rec, err := ConvertLegacy(ctx, dir, p.Name, archive, recipient, "local", opt)
	checked(err)
	verified, err := Verify(archive, identity)
	checked(err)
	if verified.SHA256 != rec.SHA256 {
		t.Fatal("converted archive verification mismatch")
	}
	checked(os.WriteFile(filepath.Join(dir, "garage-meta.tar"), []byte("corrupted"), 0600))
	if _, err = loadLegacy(ctx, dir, p.Name, opt.Images); err == nil {
		t.Fatal("modified legacy volume accepted")
	}
	return archive, rec
}
