package distribution

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func write(t *testing.T, path string, b []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, b, 0600); err != nil {
		t.Fatal(err)
	}
}

func fixture(t *testing.T, path string) (string, string) {
	t.Helper()
	return fixtureWithImages(t, path, func(images []descriptor) []descriptor { return images })
}

func fixtureWithImages(t *testing.T, path string, edit func([]descriptor) []descriptor) (string, string) {
	t.Helper()
	data := func(v any) []byte {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	put := func(media string, b []byte) descriptor {
		d := descriptor{Digest: fmt.Sprintf("sha256:%x", sha256.Sum256(b)), Size: int64(len(b)), MediaType: "application/vnd.oci.image." + media}
		write(t, filepath.Join(path, blob(d.Digest)), b)
		return d
	}
	layer := put("layer.v1.tar", []byte("layer data"))
	var images []descriptor
	for _, arch := range []string{"arm64", "amd64"} {
		config := put("config.v1+json", data(map[string]string{"os": "linux", "architecture": arch}))
		d := put("manifest.v1+json", data(document{Version: 2, Config: &config, Layers: []descriptor{layer}}))
		d.Platform = &platform{OS: "linux", Architecture: arch}
		images = append(images, d)
	}
	root := put("index.v1+json", data(document{Version: 2, Manifests: edit(images)}))
	root.Annotations = map[string]string{refName: "kaede", "io.containerd.image.name": "malicious.invalid/other:latest"}
	write(t, filepath.Join(path, "oci-layout"), []byte(`{"imageLayoutVersion":"1.0.0"}`))
	write(t, filepath.Join(path, "index.json"), data(document{Version: 2, Manifests: []descriptor{root}}))
	return root.Digest, layer.Digest
}

func TestImagePlatforms(t *testing.T) {
	for _, tc := range []struct {
		name    string
		edit    func([]descriptor) []descriptor
		wantErr string
	}{
		{"mislabeled shared image", func(images []descriptor) []descriptor {
			images[1].Digest, images[1].Size = images[0].Digest, images[0].Size
			return images
		}, "does not match Linux amd64"},
		{"duplicate", func(images []descriptor) []descriptor {
			return append(images, images[0])
		}, "duplicate Linux arm64"},
		{"additional unknown platform", func(images []descriptor) []descriptor {
			extra := images[0]
			extra.Platform = &platform{OS: "unknown", Architecture: "unknown"}
			return append(images, extra)
		}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			digest, _ := fixtureWithImages(t, dir, tc.edit)
			_, err := verifyLayout(dir, digest, nil)
			if (err == nil) != (tc.wantErr == "") || err != nil && !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("got %v, want %q", err, tc.wantErr)
			}
		})
	}
}

func TestSignedImageGraph(t *testing.T) {
	dir := t.TempDir()
	digest, layer := fixture(t, dir)
	l, err := verifyLayout(dir, digest, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = verifyLayout(dir, layer, nil); err == nil {
		t.Fatal("accepted substituted index")
	}
	if _, err = verifyLayout(dir, digest, map[string]bool{layer[7:]: true}); err == nil {
		t.Fatal("accepted revoked layer")
	}
	write(t, filepath.Join(dir, "extra"), []byte("other"))
	var b bytes.Buffer
	if err = l.archive(&b, "local.invalid/sample:verified"); err != nil {
		t.Fatal(err)
	}
	r := tar.NewReader(&b)
	count := 0
	for {
		h, err := r.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		count++
		if h.Name == "index.json" {
			data, err := io.ReadAll(r)
			if err != nil || bytes.Contains(data, []byte("malicious")) || !bytes.Contains(data, []byte("local.invalid/sample:verified")) {
				t.Fatal("unexpected image tags")
			}
		} else if h.Name != "oci-layout" && !strings.HasPrefix(h.Name, "blobs/sha256/") {
			t.Fatal("foreign file loaded")
		}
	}
	if count != 8 {
		t.Fatal("missing or duplicate blobs")
	}
	file := filepath.Join(dir, blob(layer))
	write(t, file, []byte("tamperdata"))
	if _, err = verifyLayout(dir, digest, nil); err == nil {
		t.Fatal("accepted changed layer")
	}
	if err = l.archive(io.Discard, "local.invalid/sample:verified"); err == nil {
		t.Fatal("changed during transfer")
	}
	if err = os.Remove(file); err != nil {
		t.Fatal(err)
	}
	if _, err = verifyLayout(dir, digest, nil); err == nil || !strings.Contains(err.Error(), layer) {
		t.Fatal("missing layer not identified")
	}
}

func TestORASLocalCopy(t *testing.T) {
	oras, err := exec.LookPath("oras")
	if err != nil {
		t.Skip("ORAS not installed")
	}
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	t.Setenv("DOCKER_CONFIG", dir)
	digest, _ := fixture(t, filepath.Join(dir, "sample"))
	cmd := exec.Command(oras, "cp", "--from-oci-layout", "--to-oci-layout", "./sample@"+digest, "./export:kaede")
	cmd.Dir = dir
	if b, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("layout transfer: %v %s", err, b)
	}
	if _, err := verifyLayout(filepath.Join(dir, "export"), digest, nil); err != nil {
		t.Fatal(err)
	}
}
