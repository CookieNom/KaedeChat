package compose

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func Installed(path string, d config.Deployment) (*Project, error) {
	if d.Profile != "community" || !projectName.MatchString(d.Project) || !revision.MatchString(d.Revision) || !regexp.MustCompile("^[a-f0-9]{64}$").MatchString(d.Digest) {
		return nil, errors.New("invalid saved Compose release")
	}
	root := filepath.Join(filepath.Dir(path), ".kaede")
	id, err := readFile(filepath.Join(root, "state", "project"))
	if err != nil || string(id) != d.Project {
		return nil, errors.New("project identity changed")
	}
	return staged(path, d)
}

// Raw env_file values preserve literal credential bytes starting with 2.30.
func CheckVersion(ctx context.Context) error {
	op, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	cmd := DockerCommand(op, "compose", "version", "--short")
	raw, err := cmd.Output()
	if err != nil {
		return errors.Join(config.ErrPreflight, errors.New("Docker Compose 2.30.0 or newer required, check docker compose version --short"))
	}
	match := regexp.MustCompile(`^v?([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})(?:[-+][A-Za-z0-9.+_~-]+)?$`).FindStringSubmatch(strings.TrimSpace(string(raw)))
	if match == nil {
		return errors.Join(config.ErrPreflight, errors.New("unrecognized Docker Compose version, install 2.30.0 or newer"))
	}
	major, _ := strconv.Atoi(match[1])
	minor, _ := strconv.Atoi(match[2])
	if major < 2 || major == 2 && minor < 30 {
		return errors.Join(config.ErrPreflight, fmt.Errorf("Docker Compose %s.%s.%s is too old for raw environment files, install 2.30.0 or newer", match[1], match[2], match[3]))
	}
	return nil
}

func (p *Project) run(ctx context.Context, phase string, args ...string) error {
	op, cancel := context.WithTimeout(ctx, 15*time.Minute)
	defer cancel()
	cmd := p.Command(op, args...)
	var err error
	if phase == "startup" || phase == "validation" || phase == "pull" {
		// Detached Compose writes daemon errors to stderr. Output retains
		// bounded stderr on failure. Never echo the raw diagnostic.
		_, err = cmd.Output()
	} else {
		err = cmd.Run()
	}
	if err != nil {
		return p.failure(phase, err)
	}
	return nil
}

func (p *Project) failure(phase string, err error) error {
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		message := bytes.ToLower(exit.Stderr)
		has := func(s string) bool { return bytes.Contains(message, []byte(s)) }
		switch {
		case has("all predefined address pools have been fully subnetted"):
			return fmt.Errorf("Docker has no default subnets left for %s. For a fresh installation use --subnet-pool with an unused private range. Keep the same network settings when retrying an interrupted deployment", p.Name)
		case has("permission denied") && (has("docker.sock") || has("docker daemon")):
			return errors.New("access to the Docker daemon was denied, check socket permissions with docker info as the installer user")
		case has("cannot connect to the docker daemon") || has("failed to connect to the docker api"):
			return errors.New("Docker daemon unavailable, check docker --context default info")
		case has("port is already allocated") || has("address already in use"):
			return errors.New("Docker could not bind a host port, check the configured listeners and running containers")
		case has("no space left on device"):
			return errors.New("Docker ran out of space, check free space and inodes on its storage filesystem")
		case phase == "pull" && (has("denied") || has("unauthorized")):
			return errors.New("image pull denied, check registry access for the installer user")
		}
	}
	return fmt.Errorf("Compose %s failed for project %s", phase, p.Name)
}

// Check exact references locally before contacting the registry. Compose may
// complete only part of a pull, so verify the resulting cache even on success.
func (p *Project) prepareImages(ctx context.Context) error {
	m, err := p.model()
	if err != nil {
		return err
	}
	images := map[string]bool{}
	for _, svc := range m.Services {
		if svc["pull_policy"] == "never" {
			continue // development images
		}
		ref, _ := svc["image"].(string)
		if !pinned.MatchString(ref) {
			return errors.New("expected pinned Compose image")
		}
		images[ref] = true
	}
	missing := func() []string {
		op, cancel := context.WithTimeout(ctx, time.Minute)
		defer cancel()
		var unavailable []string
		for _, ref := range keys(images) {
			cmd := DockerCommand(op, "image", "inspect", "--format", "{{.Id}}", ref)
			if cmd.Run() != nil {
				_, digest, _ := strings.Cut(ref, "@")
				unavailable = append(unavailable, digest)
			}
		}
		return unavailable
	}
	if len(missing()) == 0 {
		return nil
	}
	err = p.run(ctx, "pull", "--profile", "jobs", "pull", "--policy", "missing")
	if refs := missing(); len(refs) > 0 {
		return errors.Join(err, fmt.Errorf("could not verify local Docker images: %s", strings.Join(refs, ", ")))
	}
	return err
}

func (p *Project) Check(ctx context.Context) (err error) {
	defer func() {
		if err != nil {
			err = errors.Join(config.ErrPreflight, err)
		}
	}()
	if err := p.run(ctx, "validation", "--profile", "jobs", "config", "--quiet"); err != nil {
		return err
	}
	if err := p.prepareImages(ctx); err != nil {
		return err
	}
	return p.run(ctx, "preflight", "run", "--no-deps", "--rm", "-T", "preflight")
}

func (p *Project) Probe(ctx context.Context, command string) (json.RawMessage, error) {
	data, _, err := p.probe(ctx, command)
	return data, err
}

// The service address can select the same healthy scanner repeatedly.
// Check each scaled container by its Compose DNS name before the service.
// A nonzero index identifies the replica that needs attention.
func (p *Project) probe(ctx context.Context, command string) (json.RawMessage, int, error) {
	op, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()
	switch command {
	case "scanner-status":
		m, err := p.model()
		if err != nil {
			return nil, 0, err
		}
		if count, _ := m.Services["clamav"]["scale"].(int); count > 1 {
			for i := 1; i <= count; i++ {
				host := p.Name + "-clamav-" + strconv.Itoa(i)
				data, err := p.diagnostic(op, command, "-e", "KAEDE_MEDIA_CLAMAV_HOST="+host)
				var state struct {
					Ready      bool
					Signatures string
				}
				if err != nil || json.Unmarshal(data, &state) != nil || !state.Ready || state.Signatures != "fresh" {
					return data, i, fmt.Errorf("clamav replica %d failed readiness", i)
				}
			}
		}
	case "replica-usage", "worker-status", "search-status", "monitoring-status":
	default:
		return nil, 0, errors.New("unknown diagnostic")
	}
	data, err := p.diagnostic(op, command)
	return data, 0, err
}

func (p *Project) diagnostic(ctx context.Context, command string, options ...string) (json.RawMessage, error) {
	args := append([]string{"exec", "-T"}, options...)
	result, err := p.Command(ctx, append(args, "api", "kaede", command)...).Output()
	// Health commands may return useful JSON with a failing exit status.
	if !json.Valid(result) || len(result) > 8<<20 {
		return nil, fmt.Errorf("%s unavailable", command)
	}
	return json.RawMessage(result), err
}

func (p *Project) start(ctx context.Context, services ...string) error {
	args := []string{"up", "-d", "--wait", "--wait-timeout", "300", "--no-deps"}
	for _, s := range services {
		if slices.Contains(p.Services, s) {
			args = append(args, s)
		}
	}
	if len(args) == 6 {
		return errors.New("empty service group")
	}
	return p.run(ctx, "startup", args...)
}

// CheckInstall allows corrected inputs only before a first install starts
// storage. Install also checks the daemon before accepting a new revision.
func (p *Project) CheckInstall(pending, target config.Deployment) error {
	if pending.Phase == "preflight" && pending.Profile == "community" &&
		pending.Project == p.Name && target.Project == p.Name &&
		pending.ArchiveSHA256 == "" && pending.RecoverySHA256 == "" {
		pending.Revision, pending.Digest = target.Revision, target.Digest
	}
	return pending.CheckInstall(target)
}

// Install initializes a fresh project.
func (p *Project) Install(ctx context.Context, path string, d config.Deployment) error {
	previous, err := config.ReadDeployment(path, false)
	if err != nil {
		return err
	}
	pending, err := config.ReadDeployment(path, true)
	if err != nil {
		return err
	}
	correcting := false
	if pending != nil {
		if err := pending.CheckInstall(d); err != nil {
			if previous == nil && p.CheckInstall(*pending, d) == nil {
				correcting = true
			} else {
				return err
			}
		}
	}
	if previous != nil {
		if *previous != d {
			return errors.New("existing deployment requires upgrade and backup checks")
		}
		// Only verify the live application. Never turn a second init into a reset.
		if err = p.CheckServices(ctx); err != nil {
			return err
		}
		if err = p.run(ctx, "readiness", "exec", "-T", "api", "python", "-c", apiReady); err != nil {
			return err
		}
		if err = p.requireHealthy(ctx); err != nil {
			return err
		}
		if pending != nil {
			return d.Record(path)
		}
		return nil
	}
	if pending == nil || correcting {
		out, err := p.Command(ctx, "ps", "--all", "--quiet").Output()
		if err != nil {
			return p.failure("project inspection", err)
		}
		if len(out) != 0 {
			return errors.New("could not establish an empty Compose project")
		}
	}
	if correcting {
		// Older installers rewrote the checkpoint on every retry, even
		// after volumes had been created. Never repurpose those volumes.
		cmd := DockerCommand(ctx, "volume", "ls", "--quiet", "--filter", "label=com.docker.compose.project="+p.Name)
		out, err := cmd.Output()
		if err != nil || len(out) != 0 {
			return errors.New("cannot correct initial preflight without confirming the Compose project has no volumes")
		}
	}
	checkpoint := func(phase string) error { d.Phase = phase; return d.Record(path) }
	if pending == nil || correcting {
		if err = checkpoint("preflight"); err != nil {
			return err
		}
	}
	if err = p.Check(ctx); err != nil {
		return err
	}
	if err = checkpoint("storage"); err != nil {
		return err
	}
	if err = p.start(ctx, "postgres", "dragonfly", "garage", "meilisearch", "clamav", "capacity"); err != nil {
		return err
	}
	for _, job := range []string{"storage-init", "migrate"} {
		if err = checkpoint(job); err != nil {
			return err
		}
		if err = p.run(ctx, job, "run", "--no-deps", "--rm", "-T", job); err != nil {
			return err
		}
	}
	if err = checkpoint("application"); err != nil {
		return err
	}
	if err = p.activate(ctx, func() error { return checkpoint("edge") }); err != nil {
		return err
	}
	return checkpoint("")
}

// Cutover preserves the restored volumes and never runs bootstrap, storage
// initialization or migrations. Recheck the data after switching restart
// policies and before starting anything that can consume the restored queues.
func (p *Project) Cutover(ctx context.Context, path string, d config.Deployment, verify func(bool) error) error {
	if d.Phase != "isolated-verified" || d.Project != p.Name || d.Digest != p.Digest || verify == nil {
		return errors.New("expected a verified isolated restore")
	}
	if err := verify(false); err != nil {
		return err
	}
	if err := p.Check(ctx); err != nil {
		return err
	}
	// ClamAV has no application credentials or recovery data mounts.
	// Wait for its signatures before making the cutover irreversible.
	stopScanner := func(cause error) error {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Minute)
		defer cancel()
		return errors.Join(cause, p.run(cleanup, "stop scanner", "stop", "--timeout", "30", "clamav"))
	}
	if err := p.start(ctx, "clamav"); err != nil {
		return stopScanner(err)
	}
	if err := p.checkPublishedPorts(); err != nil {
		return stopScanner(err)
	}
	d.Phase = "cutover"
	if err := d.Record(path); err != nil {
		return stopScanner(err)
	}
	if err := p.start(ctx, "postgres", "dragonfly", "garage"); err != nil {
		return err
	}
	if err := verify(true); err != nil {
		return err
	}
	if err := p.start(ctx, "meilisearch", "capacity"); err != nil {
		return err
	}
	err := p.activate(ctx, nil)
	if err == nil {
		d.Phase, d.ArchiveSHA256, d.RecoverySHA256 = "", "", ""
		err = d.Record(path)
	}
	if err != nil {
		// Once consumers have started, the source can no longer safely
		// resume. Stop new traffic and consumers, retaining all data.
		return errors.Join(err, config.ErrRecovery, p.fenceApplication(ctx))
	}
	return nil
}

func (p *Project) fenceApplication(ctx context.Context) error {
	var err error
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Minute)
	defer cancel()
	var edge, writers []string
	for _, name := range p.Services {
		switch name {
		case "caddy", "limits", "tls":
			edge = append(edge, name)
		case "postgres", "garage", "dragonfly", "storage-init", "migrate", "preflight":
		default:
			writers = append(writers, name)
		}
	}
	for _, group := range [][]string{edge, writers} {
		if len(group) > 0 {
			err = errors.Join(err, p.run(cleanup, "fence application", append([]string{"stop", "--timeout", "120"}, group...)...))
		}
	}
	return err
}

func (p *Project) activate(ctx context.Context, beforeEdge func() error) error {
	var err error
	var app []string
	for _, name := range p.Services {
		switch name {
		case "preflight", "migrate", "storage-init", "postgres", "dragonfly", "garage", "meilisearch", "clamav", "capacity", "caddy", "tls", "limits":
			continue
		}
		app = append(app, name)
	}
	if err = p.start(ctx, app...); err != nil {
		return err
	}
	if err = p.run(ctx, "readiness", "exec", "-T", "api", "python", "-c", apiReady); err != nil {
		return err
	}
	if err = p.requireHealthy(ctx); err != nil {
		return err
	}
	if beforeEdge != nil {
		if err = beforeEdge(); err != nil {
			return err
		}
	}
	return p.start(ctx, "caddy", "limits", "tls")
}

const apiReady = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready',timeout=5).read()"

func (p *Project) Ready(ctx context.Context) bool {
	op, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	return p.Command(op, "exec", "-T", "api", "python", "-c", apiReady).Run() == nil
}

// The bundled scanner may finish fetching signatures before clamd has
// created its socket. A stale in-memory database then needs one reload.
func (p *Project) requireHealthy(ctx context.Context) error {
	op, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	checks := []string{"worker-status", "scanner-status"}
	if slices.Contains(p.Services, "prometheus") {
		checks = append(checks, "monitoring-status")
	}
	for _, check := range checks {
		reloaded := make(map[int]bool)
		for {
			data, replica, err := p.probe(op, check)
			if err == nil {
				break
			}
			if check == "scanner-status" && !reloaded[replica] {
				var state struct{ Signatures string }
				if json.Unmarshal(data, &state) == nil && state.Signatures == "stale" {
					args := []string{"exec", "-T"}
					if replica > 0 {
						args = append(args, "--index", strconv.Itoa(replica))
					}
					if err := p.run(op, "scanner reload", append(args, "clamav", "clamdscan", "--reload")...); err != nil {
						return err
					}
					reloaded[replica] = true
					continue
				}
			}
			select {
			case <-op.Done():
				return fmt.Errorf("%s failed readiness checks, inspect the service before retrying", check)
			case <-time.After(5 * time.Second):
			}
		}
	}
	return nil
}

func (p *Project) PreviewReplicas(ctx context.Context, draft *config.Config) (json.RawMessage, error) {
	args, err := draft.ReplicaPreviewArgs()
	if err != nil {
		return nil, err
	}
	data, err := p.Command(ctx, append([]string{"exec", "-T", "api", "kaede"}, args...)...).Output()
	return data, err
}

// Probe generated host bindings just before committing to cutover. Use
// loopback even for wildcard ports to avoid exposing a test listener.
// Docker remains authoritative for privileged and non-loopback binds.
func (p *Project) checkPublishedPorts() error {
	m, err := p.model()
	if err != nil {
		return err
	}
	for name, svc := range m.Services {
		ports, _ := svc["ports"].([]any)
		for _, published := range ports {
			mapping, _ := published.(string)
			spec, protocol, _ := strings.Cut(mapping, "/")
			port, _, ok := strings.Cut(strings.TrimPrefix(spec, "127.0.0.1:"), ":")
			if !ok {
				return errors.New("unknown Compose port mapping")
			}
			address := net.JoinHostPort("127.0.0.1", port)
			if protocol == "udp" {
				conn, e := net.ListenPacket("udp4", address)
				err = e
				if e == nil {
					defer conn.Close()
				}
			} else {
				protocol = "tcp"
				listener, e := net.Listen("tcp4", address)
				err = e
				if e == nil {
					defer listener.Close()
				}
			}
			if err != nil && !((port == "80" || port == "443") && errors.Is(err, syscall.EACCES)) {
				return fmt.Errorf("cannot reserve %s port %s/%s, release the source listener before retrying cutover: %w", name, port, protocol, err)
			}
		}
	}
	return nil
}
