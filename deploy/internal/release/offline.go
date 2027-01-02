package release

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"maps"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

// Independent prevents a transfer from supplying its own trust policy.
func Independent(path, dir string) error {
	resolve := func(name string) (string, error) {
		abs, err := filepath.Abs(name)
		if err != nil {
			return "", err
		}
		return filepath.EvalSymlinks(abs)
	}
	root, err := resolve(path)
	if err != nil {
		return err
	}
	base, err := resolve(dir)
	if err != nil {
		return err
	}
	if filepath.VolumeName(root) != filepath.VolumeName(base) {
		return nil
	}
	rel, err := filepath.Rel(base, root)
	if err != nil || filepath.IsLocal(rel) {
		return errors.New("provide an independent trusted root outside the release directory")
	}
	return nil
}

// IndependentMirrors keeps the registry destination under operator control,
// including when an upgrade reads two different release directories.
func IndependentMirrors(path string, dirs ...string) error {
	if path == "" {
		return nil
	}
	for _, dir := range dirs {
		if err := Independent(path, dir); err != nil {
			return errors.New("supply an operator-controlled --mirrors file outside the release and channel directories")
		}
	}
	return nil
}

var repository = regexp.MustCompile(`^([a-z0-9]([a-z0-9-]*[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:[1-9][0-9]{0,4})?(/[a-z0-9]+([._-][a-z0-9]+)*)+$`)

// Remap changes repositories only after verifying signatures and transition
// compatibility. Keep the signed tag (CNPG requires it) and immutable digest.
func Remap(path string, manifests ...*Manifest) error {
	if path == "" {
		return nil
	}
	raw, err := limitedFile(path, 1<<20)
	if err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	bad := errors.New("provide one distinct, fully qualified registry/repository per image role without tags or credentials")
	tok, err := dec.Token()
	if err != nil || tok != json.Delim('{') {
		return bad
	}
	repos := map[string]string{}
	used := map[string]bool{}
	for dec.More() {
		t, e := dec.Token()
		key, ok := t.(string)
		var repo string
		if e != nil || !ok || repos[key] != "" || dec.Decode(&repo) != nil || len(repo) > 255 || !repository.MatchString(repo) || used[repo] {
			return bad
		}
		host, _, _ := strings.Cut(repo, "/")
		if !strings.ContainsAny(host, ".:") && host != "localhost" {
			return bad
		}
		if _, p, ok := strings.Cut(host, ":"); ok {
			port, _ := strconv.Atoi(p)
			if port > 65535 {
				return bad
			}
		}
		repos[key] = repo
		used[repo] = true
	}
	if tok, err = dec.Token(); err != nil || tok != json.Delim('}') || dec.Decode(new(any)) != io.EOF {
		return bad
	}
	for _, m := range manifests {
		if len(repos) != len(m.Images) {
			return bad
		}
		for k := range m.Images {
			if repos[k] == "" {
				return bad
			}
		}
	}
	for _, m := range manifests {
		if m.mirroredFrom == nil {
			m.mirroredFrom = maps.Clone(m.Images)
		}
		for k, image := range m.Images {
			name, digest, _ := strings.Cut(image, "@")
			tag := ""
			if i := strings.LastIndex(name, ":"); i > strings.LastIndex(name, "/") {
				tag = name[i:]
			}
			m.Images[k] = repos[k] + tag + "@" + digest
		}
	}
	return nil
}
