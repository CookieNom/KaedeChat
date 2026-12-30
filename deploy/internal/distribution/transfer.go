package distribution

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func asset(src, dst, name string, max int64) error {
	path := filepath.Join(src, name)
	n, err := checkFile(path, false)
	if err != nil || n <= 0 || n > max {
		return fmt.Errorf("missing or invalid asset %s", name)
	}
	if src == dst {
		return nil
	}
	in, err := os.Open(path)
	if err != nil {
		return err
	}
	defer in.Close()
	out, err := os.OpenFile(filepath.Join(dst, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	count, err := io.Copy(out, io.LimitReader(in, n))
	closed := out.Close()
	if count != n || err != nil {
		return fmt.Errorf("copy failed for %s", name)
	}
	return closed
}

type Options struct {
	Policy       release.Policy
	IncludeInfra bool
	VerifyOnly   bool
	Docker       bool
}

func assets(ctx context.Context, src, dst, version string, opts Options) (*release.Manifest, error) {
	policy := opts.Policy
	if policy.TrustedRoot != "" {
		if err := release.Independent(policy.TrustedRoot, src); err != nil {
			return nil, err
		}
	}
	for _, name := range []string{"release.json", "channel.json", "release.json.sigstore.json", "channel.json.sigstore.json"} {
		if err := asset(src, dst, name, 8<<20); err != nil {
			return nil, err
		}
	}
	m, err := release.Verify(ctx, filepath.Join(dst, "release.json"), version, policy)
	if err != nil {
		return nil, err
	}
	for _, name := range append(sortedKeys(m.Artifacts), "SHA256SUMS") {
		if !opts.IncludeInfra && (strings.HasPrefix(name, "pulumi-") || strings.HasPrefix(name, "kaedectl-infra-")) {
			// Count only selected assets in the transfer receipt. Keep every
			// signed byte of release.json intact for subsequent verification.
			delete(m.Artifacts, name)
			continue
		}
		if !filepath.IsLocal(name) {
			return nil, errors.New("unsafe asset name")
		}
		if err = asset(src, dst, name, 2<<30); err != nil {
			return nil, err
		}
		if err = asset(src, dst, name+".sigstore.json", 2<<20); err != nil {
			return nil, err
		}
		path := filepath.Join(dst, name)
		if digest := m.Artifacts[name]; digest != "" {
			size, e := checkFile(path, false)
			if e != nil || stream(path, size, digest, io.Discard) != nil {
				return nil, fmt.Errorf("checksum failed for %s", name)
			}
		}
		if err = release.VerifyFile(ctx, path, path+".sigstore.json", version, policy.TrustedRoot); err != nil {
			return nil, fmt.Errorf("%s: %w", name, err)
		}
	}
	return m, nil
}

// canonical strips any upstream tag before resolving by immutable digest.
func canonical(ref string) (repo, digest string) {
	repo, digest, _ = strings.Cut(ref, "@")
	if i := strings.LastIndex(repo, ":"); i > strings.LastIndex(repo, "/") {
		repo = repo[:i]
	}
	if host, _, ok := strings.Cut(repo, "/"); !ok {
		repo = "docker.io/library/" + repo
	} else if !strings.ContainsAny(host, ".:") && host != "localhost" {
		repo = "docker.io/" + repo
	}
	return
}

func Export(ctx context.Context, manifest, dir, version, mirrors string, opts Options) (*release.Manifest, error) {
	if filepath.Base(manifest) != "release.json" {
		return nil, errors.New("select release.json")
	}
	if err := release.IndependentMirrors(mirrors, filepath.Dir(manifest)); err != nil {
		return nil, err
	}
	dir = filepath.Clean(dir)
	if _, err := os.Lstat(dir); !os.IsNotExist(err) {
		return nil, errors.New("select a new bundle directory")
	}
	stage, err := os.MkdirTemp(filepath.Dir(dir), ".kaede-export-*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(stage)
	m, err := assets(ctx, filepath.Dir(manifest), stage, version, opts)
	if err != nil {
		return nil, err
	}
	if err = release.Remap(mirrors, m); err != nil {
		return nil, err
	}
	if err = os.Mkdir(filepath.Join(stage, "images"), 0700); err != nil {
		return nil, err
	}
	for _, role := range sortedKeys(m.Images) {
		repo, digest := canonical(m.Images[role])
		cmd := exec.CommandContext(ctx, "oras", "cp", "--to-oci-layout", repo+"@"+digest, "./images/"+role+":kaede")
		cmd.Dir = stage
		if cmd.Run() != nil {
			return nil, fmt.Errorf("ORAS export failed for %s at %s", role, digest)
		}
		if _, err = verifyLayout(filepath.Join(stage, "images", role), digest, m.Revoked); err != nil {
			return nil, fmt.Errorf("%s: %w", role, err)
		}
	}
	if err = os.Rename(stage, dir); err != nil {
		return nil, err
	}
	return m, nil
}

func Import(ctx context.Context, dir, version, mirrors string, opts Options) (*release.Manifest, error) {
	verify, docker := opts.VerifyOnly, opts.Docker
	if opts.Policy.TrustedRoot == "" {
		return nil, errors.New("select --trusted-root outside the offline bundle")
	}
	if verify && docker || !verify && docker == (mirrors != "") {
		return nil, errors.New("choose --verify-only, --docker or --mirrors")
	}
	if target := os.Getenv("DOCKER_CONTEXT"); docker && (os.Getenv("DOCKER_HOST") != "" || target != "" && target != "default") {
		return nil, errors.New("Community uses the default Docker context, unset DOCKER_HOST and DOCKER_CONTEXT before importing")
	}
	if err := release.IndependentMirrors(mirrors, dir); err != nil {
		return nil, err
	}
	m, err := assets(ctx, dir, dir, version, opts)
	if err != nil {
		return nil, err
	}
	if err = release.Remap(mirrors, m); err != nil {
		return nil, err
	}
	if _, err = checkFile(filepath.Join(dir, "images"), true); err != nil {
		return nil, err
	}
	layouts := map[string]*layout{}
	var problems []error
	for _, role := range sortedKeys(m.Images) {
		_, digest := canonical(m.Images[role])
		l, e := verifyLayout(filepath.Join(dir, "images", role), digest, m.Revoked)
		if e != nil {
			problems = append(problems, fmt.Errorf("%s at %s: %w", role, digest, e))
			continue
		}
		layouts[role] = l
	}
	if len(problems) != 0 {
		return nil, errors.Join(problems...)
	}
	if verify {
		return m, nil
	}
	for _, role := range sortedKeys(layouts) {
		repo, digest := canonical(m.Images[role])
		tag := repo + ":kaede-" + digest[7:]
		if docker {
			err = layouts[role].load(ctx, tag, repo+"@"+digest)
		} else {
			err = push(ctx, dir, role, tag, digest)
		}
		if err != nil {
			return nil, fmt.Errorf("%s at %s: %w", role, digest, err)
		}
	}
	return m, nil
}

func push(ctx context.Context, dir, role, tag, digest string) error {
	cmd := exec.CommandContext(ctx, "oras", "cp", "--from-oci-layout", "./images/"+role+"@"+digest, tag)
	cmd.Dir = dir
	if cmd.Run() != nil {
		return errors.New("ORAS mirror copy failed")
	}
	raw, err := exec.CommandContext(ctx, "oras", "manifest", "fetch", "--descriptor", tag).Output()
	var d descriptor
	if err != nil || json.Unmarshal(raw, &d) != nil || d.Digest != digest {
		return errors.New("mirror did not preserve the signed index digest")
	}
	return nil
}

func (l *layout) load(ctx context.Context, tag, pin string) error {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
	defer cancel()
	cmd := compose.DockerCommand(ctx, "image", "load", "--quiet")
	w, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	if err = cmd.Start(); err != nil {
		return errors.New("Docker image store unavailable")
	}
	err = l.archive(w, tag)
	w.Close()
	if cmd.Wait() != nil || err != nil {
		return errors.New("Docker could not load the OCI archive, use the containerd image store or a registry mirror")
	}
	if compose.DockerCommand(ctx, "image", "inspect", pin).Run() != nil {
		return errors.New("Docker did not retain the signed digest, use the containerd image store or a registry mirror")
	}
	return nil
}
