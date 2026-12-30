// Package compose renders self-contained Community installations.
package compose

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"go.yaml.in/yaml/v3"
)

type Options struct {
	SubnetPool       string
	ConfigPath       string
	Images           map[string]string
	PublicTLS        bool
	EdgePort         int
	DockerGateway    string
	AllowLocalImages bool
}
type Project struct {
	Name, File, Digest                      string
	Services                                []string
	YAML                                    []byte
	configPath, revisionID, auxiliaryDigest string
}
type object = map[string]any
type settings = map[string]string
type builder struct {
	Options
	s                                             *config.Snapshot
	root                                          string
	values                                        settings
	services, volumes, networks, secrets, configs object
	files                                         map[string][]byte
	err                                           error
}

var pinned = regexp.MustCompile(`^[a-z0-9][a-z0-9.:/_-]*@sha256:[a-f0-9]{64}$`)
var revision = regexp.MustCompile("^[0-9a-f]{32}$")
var projectName = regexp.MustCompile("^kaede-[0-9a-f]{24}$")

func (b *builder) image(key string) string {
	image := b.Images[key]
	if image == "" || strings.ContainsAny(image, "$ \t\r\n") || (!b.AllowLocalImages && !pinned.MatchString(image)) {
		b.err = fmt.Errorf("missing or unpinned release image for %s", key)
	}
	return image
}
func (b *builder) asset(path string) string {
	data, err := deploy.Assets.ReadFile(path)
	if err != nil {
		b.err = err
	}
	return strings.ReplaceAll(string(data), "\r\n", "\n")
}
func (b *builder) service(name, image string) object {
	svc, ok := b.services[name].(object)
	if !ok {
		svc = object{"restart": "unless-stopped"}
		b.services[name] = svc
	}
	svc["logging"] = object{"driver": "local", "options": object{"max-size": "10m", "max-file": "3"}}
	svc["image"] = b.image(image)
	if b.AllowLocalImages {
		svc["pull_policy"] = "never"
	}
	return svc
}
func (b *builder) network(svc object, names ...string) {
	for _, name := range names {
		b.networks[name] = object{"internal": !strings.HasPrefix(name, "out-")}
	}
	svc["networks"] = names
}
func (b *builder) file(svc object, name, target string, data []byte) {
	b.files[name] = data
	bind(svc, "./"+name, target)
}
func bind(svc object, src, target string) {
	volumes, _ := svc["volumes"].([]any)
	svc["volumes"] = append(volumes, object{"type": "bind", "source": src, "target": target, "read_only": true, "bind": object{"create_host_path": false}})
}
func (b *builder) volume(svc object, name, target string) {
	b.volumes[name] = object{}
	volumes, _ := svc["volumes"].([]any)
	svc["volumes"] = append(volumes, name+":"+target)
}
func (b *builder) secret(svc object, ref string) string {
	if b.s.Secrets[ref] == "" {
		b.err = errors.New("missing required service credential")
		return ""
	}
	b.secrets[ref] = object{"file": "../../revisions/" + b.s.Revision + "/secrets/" + ref}
	keys, _ := svc["secrets"].([]string)
	if !slices.Contains(keys, ref) {
		keys = append(keys, ref)
		sort.Strings(keys)
		svc["secrets"] = keys
	}
	return "/run/secrets/" + ref
}

// Include vendor environment files and generated configs in staging
// integrity. Only the Compose model is expected to vary for online edits.
func filesDigest(files map[string][]byte, auxiliaryOnly bool) string {
	h := sha256.New()
	for _, k := range keys(files) {
		if auxiliaryOnly && k == "compose.yaml" {
			continue
		}
		fmt.Fprintf(h, "%s:%x\n", k, sha256.Sum256(files[k]))
	}
	return hex.EncodeToString(h.Sum(nil))
}

func keys[V any](m map[string]V) []string {
	var result []string
	for k := range m {
		result = append(result, k)
	}
	sort.Strings(result)
	return result
}
func escape(v string) string { return strings.ReplaceAll(v, "$", "$$") }
func (b *builder) setting(k, def string) string {
	if v, ok := b.values[k]; ok {
		return v
	}
	return def
}

// Plan never writes to disk or invokes Docker. It requires a saved, unmodified
// revision so preview and deployment cannot combine mismatched credentials.
func Plan(s *config.Snapshot, opt Options) (*Project, error) {
	p, _, err := build(s, opt)
	return p, err
}
func build(s *config.Snapshot, opt Options) (*Project, *builder, error) {
	if s.Config.Profile != "community" || !revision.MatchString(s.Revision) || opt.ConfigPath == "" {
		return nil, nil, errors.New("Community requires a saved configuration")
	}
	path, err := filepath.Abs(opt.ConfigPath)
	if err != nil {
		return nil, nil, err
	}
	root := filepath.Join(filepath.Dir(path), ".kaede")
	saved, err := os.ReadFile(filepath.Join(root, "revisions", s.Revision, "kaede.yaml"))
	if err != nil {
		return nil, nil, err
	}
	data, err := s.Config.YAML()
	if err != nil || !bytes.Equal(saved, data) {
		return nil, nil, errors.New("save pending settings before rendering")
	}
	if _, err = s.Environment(); err != nil {
		return nil, nil, err
	}
	b := &builder{Options: opt, s: s, root: root, values: maps.Clone(s.Config.Settings), networks: object{}, secrets: object{}, configs: object{}, files: map[string][]byte{}}
	var doc object
	if err = yaml.Unmarshal([]byte(b.asset("compose/compose.yaml")), &doc); err != nil {
		return nil, nil, err
	}
	b.services = doc["services"].(object)
	b.volumes = doc["volumes"].(object)
	doc["networks"] = b.networks
	doc["secrets"] = b.secrets
	doc["configs"] = b.configs
	b.infrastructure()
	b.application()
	b.edge()
	if b.err != nil {
		return nil, nil, b.err
	}
	if opt.SubnetPool != "" {
		if err := assignNetworks(b.networks, opt.SubnetPool); err != nil {
			return nil, nil, err
		}
	}
	out, err := yaml.Marshal(doc)
	if err != nil {
		return nil, nil, err
	}
	b.files["compose.yaml"] = out
	digest := filesDigest(b.files, false)
	p := &Project{configPath: path, revisionID: s.Revision, auxiliaryDigest: filesDigest(b.files, true), File: filepath.Join(root, "releases", s.Revision+"-"+digest, "compose.yaml"), Digest: digest, Services: keys(b.services), YAML: out}
	id := filepath.Join(root, "state", "project")
	if existing, err := readFile(id); err == nil {
		if !projectName.Match(existing) {
			return nil, nil, errors.New("invalid .kaede/state/project identity, recover the original name before deployment")
		}
		p.Name = string(existing)
	} else if !os.IsNotExist(err) {
		return nil, nil, err
	}
	// A partial copy must never select fresh volumes for an existing
	// installation, even during a retry of the very first deployment.
	if p.Name == "" {
		for _, pending := range []bool{false, true} {
			d, err := config.ReadDeployment(path, pending)
			if err != nil || d != nil {
				return nil, nil, errors.New("missing Compose project identity, recover the original installation state")
			}
		}
	}
	return p, b, nil
}

// Prepare stages content-addressed files and creates an installation identity
// exactly once. It never changes a deployed release or contacts a daemon.
func Prepare(s *config.Snapshot, opt Options) (*Project, error) {
	var project *Project
	err := config.WithSnapshot(opt.ConfigPath, func(current *config.Snapshot) error {
		if current.Revision != s.Revision || !maps.Equal(current.Secrets, s.Secrets) {
			return errors.New("settings changed before staging")
		}
		var err error
		project, err = Stage(current, opt)
		return err
	})
	return project, err
}

// Stage must be called under config.WithSnapshot for a deployment.
func Stage(current *config.Snapshot, opt Options) (*Project, error) {
	p, b, err := build(current, opt)
	if err != nil {
		return nil, err
	}
	dest := filepath.Dir(p.File)
	parent := filepath.Dir(dest)
	if err = os.Mkdir(parent, 0700); err != nil && !os.IsExist(err) {
		return nil, err
	}
	if err = privateDir(parent); err != nil {
		return nil, err
	}
	if p.Name == "" {
		var random [12]byte
		if _, err = rand.Read(random[:]); err != nil {
			return nil, err
		}
		p.Name = "kaede-" + hex.EncodeToString(random[:])
		if err = config.SaveProjectIdentity(opt.ConfigPath, p.Name); err != nil {
			return nil, err
		}
	}
	return stageRelease(p, b.files)
}

func stageRelease(p *Project, files map[string][]byte) (*Project, error) {
	dest := filepath.Dir(p.File)
	parent := filepath.Dir(dest)
	var err error
	if err = privateDir(dest); err == nil {
		for k, expected := range files {
			actual, e := readFile(filepath.Join(dest, k))
			if e != nil || !bytes.Equal(actual, expected) {
				return nil, errors.New("staged Compose assets changed")
			}
		}
		return p, nil
	} else if !os.IsNotExist(err) {
		return nil, err
	}
	tmp, err := os.MkdirTemp(parent, ".prepare-*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(tmp)
	for k, v := range files {
		if err = os.WriteFile(filepath.Join(tmp, k), v, 0600); err != nil {
			return nil, err
		}
	}
	if err = os.Rename(tmp, dest); err != nil {
		return nil, err
	}
	return p, nil
}
func privateDir(path string) error {
	f, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !f.IsDir() || f.Mode().Perm() != 0700 || !owned(f) {
		return errors.New("unsafe release directory")
	}
	return nil
}
func readFile(path string) ([]byte, error) {
	f, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !f.Mode().IsRegular() || f.Mode().Perm() != 0600 || !owned(f) {
		return nil, errors.New("unsafe project file")
	}
	return os.ReadFile(path)
}

// Command never inherits shell-provided Compose files, profiles, overrides
// or a remote daemon address. Keep raw Docker output out of diagnostics.
func (p *Project) Command(ctx context.Context, args ...string) *exec.Cmd {
	base := []string{"compose", "--env-file", os.DevNull, "--project-name", p.Name, "--file", p.File}
	cmd := DockerCommand(ctx, append(base, args...)...)
	cmd.Dir = filepath.Dir(p.File)
	return cmd
}

// DockerCommand targets the same local image store for import and rollout.
func DockerCommand(ctx context.Context, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, "docker", args...)
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), "HOME=" + os.Getenv("HOME"), "COMPOSE_DISABLE_ENV_FILE=1", "DOCKER_CONTEXT=default"}
	return cmd
}
