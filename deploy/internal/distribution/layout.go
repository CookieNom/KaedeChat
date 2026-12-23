// Package distribution transfers signed release assets and multi-platform
// OCI images without granting the transport any signing authority.
package distribution

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

type descriptor struct {
	MediaType   string            `json:"mediaType"`
	Digest      string            `json:"digest"`
	Size        int64             `json:"size"`
	Annotations map[string]string `json:"annotations,omitempty"`
	Platform    *struct {
		OS           string `json:"os"`
		Architecture string `json:"architecture"`
	} `json:"platform,omitempty"`
	URLs []string `json:"urls,omitempty"`
	Data string   `json:"data,omitempty"`
}

type document struct {
	Version   int          `json:"schemaVersion"`
	Manifests []descriptor `json:"manifests,omitempty"`
	Config    *descriptor  `json:"config,omitempty"`
	Layers    []descriptor `json:"layers,omitempty"`
}

type layout struct {
	path  string
	root  descriptor
	blobs map[string]int64
}

var digestRE = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)
var malformed = errors.New("invalid OCI layout, digest or descriptor")

const maxMetadata = 16 << 20
const refName = "org.opencontainers.image.ref.name"

func checkFile(path string, onlyDir bool) (int64, error) {
	fi, err := os.Lstat(path)
	if err != nil || (onlyDir && !fi.IsDir()) || (!onlyDir && !fi.Mode().IsRegular()) {
		return 0, malformed
	}
	return fi.Size(), nil
}

func metadata(dir, name string, v any) error {
	path := filepath.Join(dir, name)
	n, err := checkFile(path, false)
	if err != nil || n > maxMetadata {
		return malformed
	}
	data, err := os.ReadFile(path)
	if err != nil || json.Unmarshal(data, v) != nil {
		return malformed
	}
	return nil
}

// stream hashes exactly the bytes copied, including large OCI layers.
func stream(path string, n int64, digest string, out io.Writer) error {
	size, err := checkFile(path, false)
	if err != nil || size != n {
		return malformed
	}
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	h := sha256.New()
	count, err := io.Copy(io.MultiWriter(out, h), file)
	if err != nil || count != n || fmt.Sprintf("%x", h.Sum(nil)) != digest {
		return errors.New("missing or corrupt sha256:" + digest)
	}
	return nil
}

func blob(digest string) string { return "blobs/sha256/" + strings.TrimPrefix(digest, "sha256:") }

func verifyLayout(path, digest string, revoked map[string]bool) (*layout, error) {
	for _, p := range []string{path, filepath.Join(path, "blobs"), filepath.Join(path, "blobs", "sha256")} {
		if _, err := checkFile(p, true); err != nil {
			return nil, malformed
		}
	}
	var version struct {
		Version string `json:"imageLayoutVersion"`
	}
	var idx document
	if metadata(path, "oci-layout", &version) != nil || version.Version != "1.0.0" || metadata(path, "index.json", &idx) != nil || idx.Version != 2 {
		return nil, malformed
	}
	// ORAS indexes untagged platform manifests alongside the tagged root.
	// Bind the root to the signed digest regardless of insertion order.
	l := &layout{path: path, blobs: map[string]int64{}}
	for _, d := range idx.Manifests {
		if d.Digest == digest {
			if l.root.Digest != "" {
				return nil, malformed
			}
			l.root = d
		}
	}
	var visit func(descriptor, int, bool) error
	visit = func(d descriptor, depth int, manifest bool) error {
		if depth > 8 || !digestRE.MatchString(d.Digest) || d.Size < 0 || len(d.URLs) != 0 || d.Data != "" || revoked[strings.TrimPrefix(d.Digest, "sha256:")] {
			return malformed
		}
		if size, ok := l.blobs[d.Digest]; ok {
			if size != d.Size {
				return malformed
			}
			if !manifest {
				return nil
			}
		}
		if manifest && d.Size > maxMetadata {
			return malformed
		}
		var buf bytes.Buffer
		var dst io.Writer = io.Discard
		if manifest {
			dst = &buf
		}
		if err := stream(filepath.Join(path, blob(d.Digest)), d.Size, d.Digest[7:], dst); err != nil {
			return fmt.Errorf("verify %s: %w", d.Digest, err)
		}
		l.blobs[d.Digest] = d.Size
		if !manifest {
			return nil
		}
		var doc document
		if json.Unmarshal(buf.Bytes(), &doc) != nil || doc.Version != 2 {
			return malformed
		}
		switch d.MediaType {
		case "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json":
			platforms := map[string]bool{}
			for _, sub := range doc.Manifests {
				if sub.Platform != nil && sub.Platform.OS == "linux" {
					platforms[sub.Platform.Architecture] = true
				}
				if err := visit(sub, depth+1, true); err != nil {
					return err
				}
			}
			if len(doc.Manifests) == 0 || depth == 0 && (!platforms["amd64"] || !platforms["arm64"]) {
				return errors.New("missing Linux amd64 or arm64 image")
			}
		case "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json":
			if depth == 0 || doc.Config == nil || doc.Layers == nil {
				return malformed
			}
			if err := visit(*doc.Config, depth+1, false); err != nil {
				return err
			}
			for _, layer := range doc.Layers {
				if err := visit(layer, depth+1, false); err != nil {
					return err
				}
			}
		default:
			return malformed
		}
		return nil
	}
	if err := visit(l.root, 0, true); err != nil {
		return nil, err
	}
	for _, d := range idx.Manifests {
		if n, ok := l.blobs[d.Digest]; !ok || n != d.Size || len(d.URLs) != 0 || d.Data != "" {
			return nil, malformed
		}
	}
	return l, nil
}

// archive reconstructs the OCI entrypoint. Never load arbitrary extra files
// or repository tags supplied by removable media into a Docker daemon.
func (l *layout) archive(out io.Writer, tag string) error {
	w := tar.NewWriter(out)
	header := func(name string, n int64) error { return w.WriteHeader(&tar.Header{Name: name, Size: n, Mode: 0600}) }
	root := descriptor{Digest: l.root.Digest, Size: l.root.Size, MediaType: l.root.MediaType, Annotations: map[string]string{refName: tag, "io.containerd.image.name": tag}}
	idx, _ := json.Marshal(document{Version: 2, Manifests: []descriptor{root}})
	for _, file := range []struct {
		name string
		data []byte
	}{{"oci-layout", []byte(`{"imageLayoutVersion":"1.0.0"}`)}, {"index.json", idx}} {
		if err := header(file.name, int64(len(file.data))); err != nil {
			return err
		}
		if _, err := w.Write(file.data); err != nil {
			return err
		}
	}
	for _, d := range sortedKeys(l.blobs) {
		name := blob(d)
		n := l.blobs[d]
		if err := header(name, n); err != nil {
			return err
		}
		if err := stream(filepath.Join(l.path, name), n, d[7:], w); err != nil {
			return err
		}
	}
	return w.Close()
}

func sortedKeys[T any](m map[string]T) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}
