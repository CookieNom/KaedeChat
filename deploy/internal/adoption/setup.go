// Package adoption takes ownership of verified legacy deployments without
// changing their workloads, storage, credential references or updater files.
package adoption

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

const prefix = "setup-"

func Adopted(d *config.Deployment) bool { return d != nil && strings.HasPrefix(d.Version, prefix) }

type Setup struct {
	StorageClass string `json:"storage_class"`
	StorageSize  string `json:"storage_size"`
	Pull         string `json:"image_pull_secret"`
}
type Record struct {
	Layout    *render.SetupLayout `json:",omitempty"`
	Setup     Setup
	Release   map[string]string
	Baseline  kubernetes.Baseline
	Inventory string
	// Private protected copy, needed to reproduce original generated Secret names.
	Environment []byte
}
type Preview struct {
	Nginx       *NginxReview `json:"nginx,omitempty"`
	Domain      string       `json:"domain"`
	Namespace   string       `json:"namespace"`
	Revision    string       `json:"revision"`
	Inventory   string       `json:"inventory"`
	Services    []string     `json:"unchanged_workloads"`
	Settings    []string     `json:"settings"`
	Credentials []string     `json:"credential_references"`
	Quarantined int          `json:"quarantined"`
	BoundClaims int          `json:"bound_claims"`
	Adopted     bool         `json:"adopted"`
}

func baselinePath(path string) string {
	return filepath.Join(filepath.Dir(path), ".kaede", "state", "setup.json")
}
func private(path string) ([]byte, error) {
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 32<<20 {
		return nil, errors.New("missing or unsafe private setup file, require 0600")
	}
	return config.ReadPrivate(path)
}
func Read(path string) (Record, error) {
	var record Record
	data, err := private(baselinePath(path))
	if err != nil || json.Unmarshal(data, &record) != nil || record.Inventory == "" {
		return Record{}, errors.New("missing private setup baseline")
	}
	return record, nil
}

// Check the deployed source, rather than assuming that HEAD was rolled out.
func sourceBaseline(root string, record map[string]string) error {
	current, err := exec.Command("git", "-C", root, "rev-parse", "HEAD").Output()
	if err != nil || strings.TrimSpace(string(current)) != record["revision"] {
		return errors.New("use the exact clean checkout of the running Git revision")
	}
	if err = exec.Command("git", "-C", root, "diff", "--quiet", "HEAD", "--", "backend", "frontend", "deploy").Run(); err != nil {
		return errors.New("deployed checkout has local changes")
	}
	names := []string{}
	err = filepath.WalkDir(filepath.Join(root, "backend", "migrations"), func(name string, file os.DirEntry, e error) error {
		if e != nil {
			return e
		}
		if !file.IsDir() && filepath.Ext(name) == ".py" {
			if !file.Type().IsRegular() {
				return errors.New("unsafe migration source")
			}
			relative, e := filepath.Rel(root, name)
			if e != nil {
				return e
			}
			names = append(names, filepath.ToSlash(relative))
		}
		return nil
	})
	if err != nil {
		return err
	}
	sort.Strings(names)
	var expected map[string]string
	if len(names) == 0 || json.Unmarshal([]byte(record["migration_manifest"]), &expected) != nil || len(expected) != len(names) {
		return errors.New("legacy migration baseline is missing or incomplete")
	}
	schema := sha256.New()
	for _, name := range names {
		data, e := os.ReadFile(filepath.Join(root, name))
		if e != nil || expected[name] != fmt.Sprintf("%x", sha256.Sum256(data)) {
			return errors.New("migration file differs from the deployed revision")
		}
		schema.Write([]byte(name))
		schema.Write(data)
	}
	if record["schema"] != fmt.Sprintf("%x", schema.Sum(nil)) {
		return errors.New("source schema differs from running release")
	}
	return nil
}

// Read only pinned, tracked data from the verified revision. Never run
// Python from the operator checkout or copy its current working files.
func setupLayout(root, revision string) (*render.SetupLayout, error) {
	read := func(name string) (string, error) {
		b, err := exec.Command("git", "-C", root, "show", revision+":deploy/"+name).Output()
		return string(b), err
	}
	stack, err := read("kubernetes/stack.py")
	if err != nil {
		return nil, errors.New("cannot verify legacy renderer")
	}
	switch fmt.Sprintf("%x", sha256.Sum256([]byte(stack))) {
	case "13fffa04a4cec7afbdf367b7170cf510e9f229b52a9200fa6c55d98cf3cc7491", // fbbde11f
		"b6c41e11a00da30c5478eb642d9974dab666c0797aadc304eb4fdf46d1d102e8": // 74cbda8d
	default:
		return nil, nil
	}
	caddy, err := read("Caddyfile")
	if err != nil {
		return nil, err
	}
	alerts, err := read("observability/alerts.yml")
	if err != nil {
		return nil, err
	}
	prometheus, err := read("observability/prometheus.yml")
	if err != nil {
		return nil, err
	}
	keys, err := read("kubernetes/environment-keys.json")
	if err != nil {
		return nil, err
	}
	return &render.SetupLayout{Caddyfile: caddy, Alerts: alerts, Prometheus: prometheus, EnvironmentKeys: keys}, nil
}

func port(values map[string]string, key string, fallback int) (int, error) {
	if values[key] == "" {
		return fallback, nil
	}
	n, err := strconv.Atoi(values[key])
	if err != nil || n < 1 || n > 65535 {
		return 0, errors.New("invalid legacy port")
	}
	return n, nil
}

func (r Record) Items(namespace string) ([]kubernetes.Object, error) {
	env, err := config.LegacyValues(r.Environment)
	if err != nil {
		return nil, err
	}
	edge, err := port(env, "KAEDE_CADDY_HOST_PORT", 18081)
	if err != nil {
		return nil, err
	}
	api, err := port(env, "KAEDE_API_HOST_PORT", 18082)
	if err != nil {
		return nil, err
	}
	// Legacy releases predate the separate scanner build. Preserve their
	// existing StatefulSet until the operator explicitly upgrades it.
	scanner := r.Release["clamav"]
	if scanner == "" && r.Layout == nil {
		scanner = render.LegacyScanner
	}
	list, err := render.Kubernetes(env, render.Options{Setup: r.Layout, Namespace: namespace, Backend: r.Release["backend"], Frontend: r.Release["frontend"], ClamAV: scanner, EdgePort: edge, APIPort: api, StorageSize: r.Setup.StorageSize, StorageClass: r.Setup.StorageClass, ImagePullSecret: r.Setup.Pull})
	if err != nil {
		return nil, err
	}
	items := list["items"].([]kubernetes.Object)
	if original := r.Release["legacy_job_image"]; original != "" {
		for _, item := range items {
			if item["kind"] == "Job" {
				containers := item["spec"].(map[string]any)["template"].(map[string]any)["spec"].(map[string]any)["containers"].([]map[string]any)
				for _, ctr := range containers {
					if ctr["image"] == r.Release["backend"] {
						ctr["image"] = original
					}
				}
			}
		}
	}
	return items, nil
}
func services(items []kubernetes.Object) []string {
	names := []string{}
	for _, item := range items {
		if item["kind"] == "Deployment" || item["kind"] == "StatefulSet" {
			names = append(names, item["metadata"].(kubernetes.Object)["name"].(string))
		}
	}
	sort.Strings(names)
	return names
}
func matches(a, b kubernetes.Baseline) bool {
	return maps.Equal(a.Images, b.Images) && maps.Equal(a.Bindings, b.Bindings)
}

func Check(ctx context.Context, path string, d *config.Deployment, c *kubernetes.Client) ([]string, error) {
	if !Adopted(d) || c == nil || d.Project != c.Identity() {
		return nil, errors.New("select the adopted cluster and namespace with --cluster")
	}
	saved, err := Read(path)
	if err != nil {
		return nil, err
	}
	live, err := c.Release(ctx)
	if err != nil || !maps.Equal(live, saved.Release) {
		return nil, errors.New("adopted release changed, reconcile under maintenance")
	}
	items, err := saved.Items(c.Target().Namespace)
	if err != nil {
		return nil, err
	}
	hash, err := kubernetes.Fingerprint(items)
	if err != nil || hash != saved.Inventory || d.Digest != hash {
		return nil, errors.New("adopted inventory differs from its baseline")
	}
	current, err := c.InspectLegacy(ctx, items, live)
	if err != nil {
		return nil, err
	}
	if !matches(saved.Baseline, current) {
		return nil, errors.New("adopted image identities or volume bindings changed")
	}
	return services(items), nil
}

// Bind operator review to the full private input and observed storage,
// including quarantined settings that don't affect rendered workloads.
func (r Record) review(identity string) (string, error) {
	h := sha256.New()
	if err := json.NewEncoder(h).Encode([]any{identity, r}); err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", h.Sum(nil)), nil
}

func inspect(ctx context.Context, root string) (Preview, Record, *config.Snapshot, *kubernetes.Client, error) {
	var report Preview
	var record Record
	pinned := filepath.Join(root, ".kaede-kubernetes.json")
	cfg, err := os.ReadFile(pinned)
	if err != nil || json.Unmarshal(cfg, &record.Setup) != nil {
		return report, record, nil, nil, errors.New("setup cluster configuration missing")
	}
	c, err := kubernetes.OpenTarget(ctx, pinned)
	if err != nil {
		return report, record, nil, nil, err
	}
	target := c.Target()
	if slices.Contains([]string{"default", "kube-system", "kube-node-lease", "kube-public"}, target.Namespace) {
		return report, record, nil, nil, errors.New("legacy namespace must be dedicated")
	}
	record.Release, err = c.Release(ctx)
	if err != nil || record.Release == nil || record.Release["inventory"] != "" {
		return report, record, nil, nil, errors.New("require a complete manage.py release baseline")
	}
	if err = sourceBaseline(root, record.Release); err != nil {
		return report, record, nil, nil, err
	}
	record.Layout, err = setupLayout(root, record.Release["revision"])
	if err != nil {
		return report, record, nil, nil, err
	}
	record.Environment, err = private(filepath.Join(root, ".env"))
	if err != nil {
		return report, record, nil, nil, err
	}
	snapshot, err := config.ImportLegacy(record.Environment, "production")
	if err != nil {
		return report, record, nil, nil, err
	}
	if err = snapshot.PinCluster(target.ClusterUID, target.Namespace); err != nil {
		return report, record, nil, nil, err
	}
	if err = snapshot.ValidateFeatures(); err != nil {
		return report, record, nil, nil, err
	}
	for _, key := range strings.Fields("KAEDE_SECRET_KEY KAEDE_GATEWAY_SECRET_KEY KAEDE_SAFETY_EVIDENCE_KEY KAEDE_MEDIA_S3_ACCESS_KEY KAEDE_MEDIA_S3_SECRET_KEY KAEDE_DATABASE_URL KAEDE_DRAGONFLY_URL") {
		if snapshot.Secrets[snapshot.Config.Credentials[key]] == "" {
			return report, record, nil, nil, fmt.Errorf("missing durable credential %s, do not regenerate it", key)
		}
	}
	items, err := record.Items(target.Namespace)
	if err != nil {
		return report, record, nil, nil, err
	}
	record.Baseline, err = c.InspectLegacy(ctx, items, record.Release)
	if err != nil {
		return report, record, nil, nil, err
	}
	record.Inventory, err = kubernetes.Fingerprint(items)
	if err != nil {
		return report, record, nil, nil, err
	}
	review, err := record.review(c.Identity())
	if err != nil {
		return report, record, nil, nil, err
	}
	report = Preview{Domain: snapshot.Config.Domain, Namespace: target.Namespace, Revision: record.Release["revision"], Inventory: review, Services: services(items), Quarantined: len(snapshot.Quarantine), BoundClaims: len(record.Baseline.Bindings)}
	for name := range snapshot.Config.Settings {
		report.Settings = append(report.Settings, name)
	}
	for name, ref := range snapshot.Config.Credentials {
		report.Credentials = append(report.Credentials, name+" -> "+ref)
	}
	sort.Strings(report.Settings)
	sort.Strings(report.Credentials)
	return report, record, snapshot, c, nil
}

func FromSetup(ctx context.Context, source, path, expected string, commit bool) (Preview, error) {
	first, _, _, client, err := inspect(ctx, source)
	if err != nil {
		return first, err
	}
	prior, e := config.ReadDeployment(path, false)
	if e != nil {
		return first, e
	}
	if prior != nil {
		saved, e := Read(path)
		reviewed, digestErr := saved.review(client.Identity())
		if !Adopted(prior) || e != nil || digestErr != nil || reviewed != first.Inventory {
			return first, errors.New("management destination already occupied")
		}
		_, err = Check(ctx, path, prior, client)
		first.Adopted = err == nil
		return first, err
	}
	if !commit {
		return first, nil
	}
	if expected != first.Inventory {
		return first, errors.New("supply the reviewed inventory fingerprint with --reviewed")
	}
	err = withLegacyLocks(source, func() error {
		if exec.CommandContext(ctx, "systemctl", "--user", "is-active", "--quiet", "kaede-auto-update.timer").Run() == nil {
			return errors.New("pause the old update timer before adoption")
		}
		if data, e := exec.CommandContext(ctx, "crontab", "-l").Output(); e == nil {
			for _, line := range strings.Split(string(data), "\n") {
				if !strings.HasPrefix(strings.TrimSpace(line), "#") && strings.Contains(line, "auto-update.sh") && strings.Contains(line, source) {
					return errors.New("pause the old cron job before adoption")
				}
			}
		}
		return client.WithLease(ctx, func(op context.Context) error {
			fresh, record, s, live, e := inspect(op, source)
			if e != nil {
				return e
			}
			if live.Identity() != client.Identity() || fresh.Inventory != expected || fresh.Revision != first.Revision {
				return errors.New("source changed since preview")
			}
			// Publish the verified baseline and its credentials as one
			// directory. An interrupted adoption leaves no partial target.
			parent := filepath.Dir(path)
			if _, e = os.Lstat(parent); !os.IsNotExist(e) {
				return errors.New("choose a nonexistent installation directory for adoption")
			}
			temp, e := os.MkdirTemp(filepath.Dir(parent), ".kaede-adoption-*")
			if e != nil {
				return e
			}
			defer os.RemoveAll(temp)
			staged := filepath.Join(temp, filepath.Base(path))
			if e = s.Save(staged); e != nil {
				return e
			}
			if e = SaveSigned(staged, record); e != nil {
				return e
			}
			d := config.Deployment{Revision: s.Revision, Version: prefix + fresh.Revision, Digest: record.Inventory, Project: client.Identity(), Profile: "production"}
			if e = d.Record(staged); e != nil {
				return e
			}
			return os.Rename(temp, parent)
		})
	})
	first.Adopted = err == nil
	return first, err
}

// SaveSigned updates the private baseline without exposing legacy settings.
func SaveSigned(path string, record Record) error {
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	dir := filepath.Dir(baselinePath(path))
	f, err := os.CreateTemp(dir, ".handoff-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil || closeErr != nil {
		return errors.New("cannot write signed handoff baseline")
	}
	return os.Rename(f.Name(), baselinePath(path))
}
