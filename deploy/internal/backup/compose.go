package backup

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"

	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/adoption"
	"github.com/CookieNom/KaedeChat/deploy/internal/backupstream"
	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
	"go.yaml.in/yaml/v3"
)

//go:embed transfer.py
var helper string

//go:embed rotate_application.py
var rotateApplication string

func transferScript(step string) string {
	if step == "rotate-application" {
		return rotateApplication
	}
	return helper
}

type project struct {
	*compose.Project
	context.Context
}

func (p project) run(step string, input io.Reader, output io.Writer, args ...string) error {
	cmd := p.Command(p.Context, args...)
	cmd.Stdin = input
	cmd.Stdout = output
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("recovery step %s failed, inspect the isolated project %s", step, p.Name)
	}
	return nil
}
func (p project) transfer(step string, input io.Reader, output io.Writer) error {
	args := []string{"run", "--no-deps", "--rm", "-T", "--quiet-pull"}
	switch step {
	case "save-broker":
		args = append(args, "--volume", p.Name+"_dragonfly-data:/broker:ro", "--user", "0:0", "--cap-add", "DAC_OVERRIDE")
	case "load-broker", "empty-broker":
		args = append(args, "--volume", p.Name+"_dragonfly-data:/broker", "--user", "0:0", "--cap-add", "DAC_OVERRIDE")
	}
	return p.run(step, input, output, append(args, "api", "python", "-c", transferScript(step), step)...)
}
func bytesSource(data []byte) producer {
	return func(w io.Writer) error { _, err := w.Write(data); return err }
}
func (p project) running() ([]string, error) {
	return p.RecoveryServices(p.Context)
}

// Older Compose versions support up --wait but not start --wait. Start
// the existing containers only, then verify their health before reopening
// the edge. Compose ps has used both JSON arrays and newline-delimited rows.
func (p project) restart(services []string) error {
	ctx, cancel := context.WithTimeout(p.Context, 5*time.Minute)
	defer cancel()
	p.Context = ctx
	if err := p.run("resume", nil, nil, append([]string{"start"}, services...)...); err != nil {
		return err
	}
	for {
		wait, err := p.CheckRestart(ctx, services)
		if !wait {
			return err
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("timed out waiting for restarted services: %w", err)
		case <-time.After(time.Second):
		}
	}
}

// Compose may still report a running container immediately after stop
// succeeds. Confirm the entire group has stopped before advancing. Never
// retry the mutation or suppress an active helper or an inspection error.
func (p project) stopServices(group []string) error {
	if len(group) == 0 {
		return nil
	}
	if err := p.run("stop writers", nil, nil, append([]string{"stop", "--timeout", "180"}, group...)...); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(p.Context, 10*time.Second)
	defer cancel()
	for {
		active, err := p.RecoveryServices(ctx)
		if err != nil {
			return err
		}
		if !slices.ContainsFunc(group, func(name string) bool { return slices.Contains(active, name) }) {
			return nil
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("services still running after Compose stop: %w", ctx.Err())
		case <-time.After(250 * time.Millisecond):
		}
	}
}

func (p project) withStoppedWriters(stay bool, receipt *Receipt, before func([]string) error, capture func(adapter) error) (result error) {
	return p.withWriterHandoff(stay, receipt, before, capture, nil)
}

func (p project) withWriterHandoff(stay bool, receipt *Receipt, before func([]string) error, capture func(adapter) error, handoff func() error) (result error) {
	services, err := p.running()
	if err != nil {
		return err
	}
	if !stay && !slices.Contains(services, "api") {
		return errors.New("API already stopped, recover the installation before retrying or explicitly use --stay-stopped")
	}
	if !stay {
		for _, name := range []string{"caddy", "limits", "tls"} {
			if slices.Contains(p.Services, name) && !slices.Contains(services, name) {
				return fmt.Errorf("edge service %s already stopped, check the source fence before recovery", name)
			}
		}
	}
	var writers, edge []string
	for _, name := range services {
		switch name {
		case "postgres", "dragonfly", "garage", "meilisearch", "clamav", "prometheus", "grafana", "loki":
		case "caddy", "tls", "limits":
			edge = append(edge, name)
		default:
			writers = append(writers, name)
		}
	}
	if before != nil {
		if err := before(slices.Concat(writers, edge)); err != nil {
			return err
		}
	}
	// A stop can partially succeed. Restore only the previously active groups
	// we attempted, including on capture failure or caller cancellation.
	handedOff := false
	var attempted [][]string
	if !stay {
		defer func() {
			if handedOff {
				return
			}
			ctx, cancel := context.WithTimeout(context.WithoutCancel(p.Context), 11*time.Minute)
			defer cancel()
			p.Context = ctx
			if _, err := p.running(); err != nil {
				receipt.RestartWarnings = append(receipt.RestartWarnings, "Restart deferred: "+err.Error())
				if result != nil {
					result = errors.Join(result, err)
				}
				return
			}
			for i := len(attempted) - 1; i >= 0; i-- {
				if err := p.restart(attempted[i]); err != nil {
					receipt.RestartWarnings = append(receipt.RestartWarnings, fmt.Sprintf("Restart group %s: %v", strings.Join(attempted[i], ", "), err))
					if result != nil {
						result = errors.Join(result, err)
					}
				}
			}
			// Restart only previously active groups, but compare the result
			// against the whole release. An earlier outage can otherwise
			// disappear from the next receipt and backup check.
			if err := p.CheckServices(ctx); err != nil {
				receipt.RestartWarnings = append(receipt.RestartWarnings, err.Error())
			}
		}()
	}
	for _, group := range [][]string{edge, writers} {
		if len(group) > 0 {
			attempted = append(attempted, group)
			if err = p.stopServices(group); err != nil {
				return err
			}
		}
	}
	if err = p.checkStopped(); err != nil {
		return err
	}
	if err = capture(p); err != nil {
		return err
	}
	if handoff != nil {
		if err = p.checkStopped(); err != nil {
			return err
		}
		// Once execution enters the maintenance checkpoint the handoff
		// must fence its own writers. A failed verification can still restart.
		handedOff = true
		err = handoff()
		if err != nil && !errors.Is(err, config.ErrRecovery) {
			handedOff = false
		}
		return err
	}
	return nil
}
func (p project) checkStopped() error {
	active, err := p.running()
	if err != nil {
		return err
	}
	for _, service := range active {
		if !slices.Contains([]string{"postgres", "dragonfly", "garage", "meilisearch", "clamav", "prometheus", "grafana", "loki"}, service) {
			return errors.New("a writer or public endpoint is still running")
		}
	}
	if !slices.Contains(active, "postgres") || !slices.Contains(active, "dragonfly") {
		return errors.New("database or broker unavailable")
	}
	return nil
}

type adapter interface {
	transfer(string, io.Reader, io.Writer) error
	database(io.Reader, io.Writer, ...string) error
	checkStopped() error
}

func (p project) database(in io.Reader, out io.Writer, args ...string) error {
	if args[0] == "pg_dump" {
		return backupstream.Receive(out, func(w io.Writer) error {
			return p.run("pg_dump", nil, w, append([]string{"exec", "-T", "postgres"}, backupstream.Dump(args)...)...)
		})
	}
	return p.run(args[0], in, out, append([]string{"exec", "-T", "postgres"}, args...)...)
}

func captureTransfer(p adapter, step string, out io.Writer) error {
	return backupstream.Receive(out, func(w io.Writer) error { return p.transfer(step, nil, w) })
}

type cluster struct {
	*kubernetes.Client
	context.Context
}

func (c cluster) transfer(mode string, in io.Reader, out io.Writer) error {
	if err := c.RecoveryExec(c.Context, false, in, out, "python", "-c", transferScript(mode), mode); err != nil {
		return fmt.Errorf("%s: %w", mode, err)
	}
	return nil
}
func (c cluster) database(in io.Reader, out io.Writer, args ...string) error {
	return c.RecoveryExec(c.Context, true, in, out, args...)
}
func (c cluster) checkStopped() error { return c.CheckQuiesced(c.Context) }

func Create(ctx context.Context, path, destination, recipient string, offsite Offsite, stayStopped bool, client *kubernetes.Client) (Receipt, error) {
	return CreateWithHandoff(ctx, path, destination, recipient, offsite, stayStopped, client, nil)
}

// Handoff must verify a fresh archive of the expected installation before
// starting any migration or image replacement.
type Handoff struct {
	Before   config.Deployment
	Identity string
	Prepare  func(context.Context) error
	Apply    func(context.Context, Receipt, *kubernetes.Client) error
}

// CreateWithHandoff runs handoff under the same installation lock and
// Kubernetes lease, before any stopped writer is allowed to restart.
func CreateWithHandoff(ctx context.Context, path, destination, recipient string, offsite Offsite, stayStopped bool, client *kubernetes.Client, transition *Handoff) (Receipt, error) {
	var receipt Receipt
	lock := config.WithSnapshot
	if transition == nil && !stayStopped {
		lock = config.WithDeployedSnapshot
	}
	err := lock(path, func(s *config.Snapshot) error {
		var err error
		receipt, err = createLocked(ctx, s, path, destination, recipient, offsite, stayStopped, client, transition)
		return err
	})
	return receipt, err
}

// MaintainCommunity shares ordinary backup recovery until a verified
// archive is available. Subsequent failures must keep old writers fenced.
func MaintainCommunity(ctx context.Context, s *config.Snapshot, path, destination, recipient, identity string, m compose.Maintenance) error {
	if recipient == "" {
		recipient = s.Config.BackupRecipient
	}
	if recipient == "" {
		return errors.New("missing backup recipient")
	}
	if err := CheckIdentity(path, recipient, identity); err != nil {
		return err
	}
	_, err := createLocked(ctx, s, path, destination, recipient, Offsite{}, false, nil, &Handoff{
		Before: m.Before, Identity: identity, Prepare: m.Prepare,
		Apply: func(op context.Context, _ Receipt, _ *kubernetes.Client) error { return m.Apply(op, path) },
	})
	return err
}

// Maintain runs under the caller's configuration lock. The lease spans
// preflight, writer shutdown, capture, recovery verification and rollout.
func Maintain(ctx context.Context, s *config.Snapshot, path, destination, recipient, identity string, client *kubernetes.Client, m kubernetes.Maintenance) error {
	if client == nil || m.Before.Project != client.Identity() || m.Before.Profile != "production" {
		return errors.New("select the installed Production cluster")
	}
	if recipient == "" {
		recipient = s.Config.BackupRecipient
	}
	if recipient == "" {
		return errors.New("missing backup recipient")
	}
	if err := CheckIdentity(path, recipient, identity); err != nil {
		return err
	}
	_, err := createLocked(ctx, s, path, destination, recipient, Offsite{}, true, client, &Handoff{
		Before: m.Before, Identity: identity,
		Prepare: func(op context.Context) error { return client.PrepareMaintenance(op, m) },
		Apply: func(op context.Context, _ Receipt, pinned *kubernetes.Client) error {
			return pinned.ResumeMaintenance(op, m, path)
		},
	})
	return err
}

func (state Status) finish(path string, receipt *Receipt, offsite Offsite, result error) error {
	state.PreviousStart, state.PreviousCopied = nil, false
	state.RestartWarnings = receipt.RestartWarnings
	if receipt.SHA256 != "" {
		if info, e := os.Lstat(receipt.Path); e == nil && info.Mode().IsRegular() {
			state.LastArchiveBytes = uint64(info.Size())
		}
	}
	state.State = "failed"
	if result == nil {
		state.SHA256 = receipt.SHA256
		state.State = "complete"
		now := time.Now().UTC()
		state.Completed = &now
		if offsite.Directory != "" || offsite.Identity != "" {
			if offsite.ReceiptKey == "" {
				offsite.ReceiptKey, result = ReceiptPublicKey(path)
			}
			if result == nil {
				result = offsite.copy(*receipt, path)
			}
			if result == nil {
				receipt.ReceiptKey = offsite.ReceiptKey
			}
			state.Copied = result == nil
			if result != nil {
				state.State = "copy_failed"
			} else if offsite.KeepLocal > 0 {
				if result = offsite.rotateLocal(receipt.Path); result != nil {
					state.State = "retention_failed"
				}
			}
		}
	}
	return errors.Join(result, state.record(path))
}

func createLocked(ctx context.Context, s *config.Snapshot, path, destination, recipient string, offsite Offsite, stayStopped bool, client *kubernetes.Client, transition *Handoff) (Receipt, error) {
	var receipt Receipt
	err := func() (result error) {
		prior := Health(path)
		state := Status{State: "running", Started: time.Now().UTC(), LastArchiveBytes: prior.LastArchiveBytes}
		// Starting another attempt must not clear an alert after a failure.
		if prior.State == "complete" && len(prior.RestartWarnings) == 0 {
			state.PreviousStart, state.PreviousCopied = &prior.Started, prior.Copied
		}
		if err := state.record(path); err != nil {
			return err
		}
		defer func() { result = state.finish(path, &receipt, offsite, result) }()
		d, err := config.ReadDeployment(path, false)
		if err != nil || d == nil || d.Profile != s.Config.Profile || s.Revision != d.Revision {
			return errors.New("select the matching deployed revision")
		}
		var prepare func(context.Context) error
		var handoff func(context.Context, Receipt, *kubernetes.Client) error
		if transition != nil {
			if transition.Before != *d || transition.Identity == "" || transition.Prepare == nil || transition.Apply == nil {
				return errors.New("invalid backup handoff or changed installation")
			}
			handoff = transition.Apply
		}
		if pending, e := config.ReadDeployment(path, true); e != nil || pending != nil {
			return errors.New("finish interrupted operations before backup")
		}
		if err = validate(s); err != nil {
			return err
		}
		if recipient == "" {
			recipient = s.Config.BackupRecipient
		}
		if _, err = age.ParseX25519Recipient(recipient); err != nil {
			return errors.New("configure backup.recipient or pass --recipient")
		}
		info, err := os.Lstat(filepath.Dir(destination))
		if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
			return errors.New("select a private 0700 backup directory")
		}
		probe, err := os.CreateTemp(filepath.Dir(destination), ".probe-*")
		if err != nil {
			return err
		}
		probe.Close()
		if err = os.Remove(probe.Name()); err != nil {
			return err
		}
		if _, err = os.Lstat(destination); !os.IsNotExist(err) {
			return errors.New("backup destination must be new")
		}
		yamlData, err := s.Config.YAML()
		if err != nil {
			return err
		}
		creds, err := json.Marshal(credentials{s.Secrets, s.Quarantine})
		if err != nil {
			return err
		}
		// Reject a clearly undersized destination before stopping any service.
		// The first archive has no history, so also account for the known
		// plaintext inputs and the operator's expected dataset size.
		minimum := max(state.LastArchiveBytes, s.Config.BackupMinimumFree, uint64(len(yamlData)+len(creds)))
		if err = checkSpace(filepath.Dir(destination), minimum); err != nil {
			return err
		}
		manifest := Manifest{StayStopped: stayStopped && transition == nil, Domain: s.Config.Domain, Deployment: *d}
		if transition == nil {
			manifest.Channel, err = release.ReadChannel(path)
			if err != nil {
				return err
			}
		} else {
			// The handoff can observe a newer signed channel before capture.
			prepare = func(op context.Context) error {
				if e := transition.Prepare(op); e != nil {
					return e
				}
				var e error
				manifest.Channel, e = release.ReadChannel(path)
				return e
			}
		}
		capture := func(p adapter) error {
			if err = p.transfer("drain", nil, nil); err != nil {
				return err
			}
			manifest.Created = time.Now().UTC()
			receipt, err = publish(destination, recipient, manifest, map[string]producer{
				"kaede.yaml": bytesSource(yamlData), "credentials.json": bytesSource(creds),
				"postgres.dump": func(w io.Writer) error {
					return p.database(nil, w, "pg_dump", "-U", "kaede", "-d", "kaede", "--format=custom", "--no-owner", "--no-acl")
				},
				"dragonfly.tar": func(w io.Writer) error { return captureTransfer(p, "save-broker", w) },
				"objects.bin": func(w io.Writer) error {
					if err := captureTransfer(p, "objects", w); err != nil {
						return err
					}
					return p.checkStopped()
				},
			})
			if err != nil {
				return err
			}
			if transition != nil {
				check, e := Verify(receipt.Path, transition.Identity)
				if e != nil || check.SHA256 != receipt.SHA256 || check.Manifest.Deployment != transition.Before {
					return errors.New("fresh recovery set failed verification before handoff")
				}
			}
			return nil
		}
		if client != nil {
			target := client.Target()
			if d.Profile != "production" || d.Project != client.Identity() || s.Config.ClusterUID != "" && (s.Config.ClusterUID != target.ClusterUID || s.Config.Settings["KAEDE_NAMESPACE"] != target.Namespace) {
				return errors.New("backup target differs from the pinned deployment")
			}
			revision, digest, secrets := s.Revision, d.Digest, s.Secrets
			if adoption.Adopted(d) {
				if _, err := adoption.Check(ctx, path, d, client); err != nil {
					return err
				}
				record, err := adoption.Read(path)
				if err != nil {
					return err
				}
				manifest.SetupMigrationSHA256 = fmt.Sprintf("%x", sha256.Sum256([]byte(record.Release["migration_manifest"])))
				raw, err := config.LegacyValues(record.Environment)
				if err != nil {
					return err
				}
				if _, ok := raw["KAEDE_MEDIA_STORAGE_BACKEND"]; !ok {
					raw["KAEDE_MEDIA_STORAGE_BACKEND"] = "garage"
				}
				if _, ok := raw["KAEDE_MEDIA_S3_ENDPOINT"]; !ok {
					raw["KAEDE_MEDIA_S3_ENDPOINT"] = "http://garage:3900"
				}
				secrets = catalog.LegacyEnvironment("api", raw)
				revision, digest = record.Release["revision"], record.Release["inventory"]
			} else {
				client, secrets, err = client.CaptureTarget(ctx, s, transition != nil && !stayStopped)
				if err != nil {
					return err
				}
			}
			var afterCapture func(context.Context) error
			if handoff != nil {
				afterCapture = func(op context.Context) error { return handoff(op, receipt, client) }
			}
			return client.WithStoppedWriters(ctx, path, revision, digest, secrets, stayStopped, prepare, func(op context.Context) error {
				return capture(cluster{client, op})
			}, afterCapture)
		}
		if d.Profile != "community" || handoff != nil && (prepare == nil || stayStopped) {
			return errors.New("Production requires --cluster")
		}
		target, err := compose.Installed(path, *d)
		if err != nil {
			return err
		}
		manifest.PublicTLS, manifest.EdgePort, err = target.InstalledEdge()
		if err != nil {
			return err
		}
		p := project{target, ctx}
		var apply func() error
		if handoff != nil {
			if err = prepare(ctx); err != nil {
				return err
			}
			apply = func() error { return handoff(ctx, receipt, nil) }
		}
		// The next scheduled attempt replaces backup.json. Preserve the active
		// set independently until an ordinary backup has restored service.
		recorded := false
		err = p.withWriterHandoff(stayStopped, &receipt, func(names []string) error {
			state.ActiveBeforeStop = names
			if err := state.record(path); err != nil {
				return err
			}
			if transition == nil {
				if err := saveFence(path, *d, names); err != nil {
					return err
				}
				recorded = true
			}
			return nil
		}, capture, apply)
		if recorded && !stayStopped && len(receipt.RestartWarnings) == 0 {
			if cleanup := os.Remove(fencePath(path)); cleanup != nil {
				receipt.RestartWarnings = append(receipt.RestartWarnings, "Could not clear Community backup restart record. Check service status.")
			}
		}
		return err
	}()
	return receipt, err
}

// Isolate builds a separate model. No public ports, egress, arbitrary host
// paths, workers, scheduler, bootstrap command or production edge survive.
func isolate(p *compose.Project) error {
	var data []byte
	if err := recoveryModel(p, &data); err != nil {
		return err
	}
	file, err := config.CreatePrivate(p.File)
	if err != nil {
		return err
	}
	_, err = file.Write(data)
	return errors.Join(err, file.Close())
}

func recoveryModel(p *compose.Project, model *[]byte) error {
	// Keep the standalone drill model outside the immutable release. All
	// paths remain relative so the whole installation can move as one.
	releaseDir := filepath.Dir(p.File)
	stateDir := filepath.Join(filepath.Dir(filepath.Dir(releaseDir)), "state")
	relative := func(value any) (string, error) {
		name, ok := value.(string)
		if !ok || filepath.IsAbs(name) {
			return "", errors.New("unexpected recovery mount")
		}
		path, err := filepath.Rel(stateDir, filepath.Join(releaseDir, name))
		return filepath.ToSlash(path), err
	}
	var doc map[string]any
	if err := yaml.Unmarshal(p.YAML, &doc); err != nil {
		return err
	}
	services := doc["services"].(map[string]any)
	for _, v := range doc["secrets"].(map[string]any) {
		ref := v.(map[string]any)
		path, err := relative(ref["file"])
		if err != nil {
			return err
		}
		ref["file"] = path
	}
	for name, value := range services {
		if !slices.Contains([]string{"postgres", "dragonfly", "garage", "storage-init", "api"}, name) {
			delete(services, name)
			continue
		}
		service := value.(map[string]any)
		delete(service, "ports")
		service["restart"] = "no"
		if name == "api" {
			delete(service, "volumes")
			service["networks"] = []string{"db", "broker", "storage"}
			service["profiles"] = []string{"recovery"}
			service["command"] = []string{"false"}
		}
		for section, key := range map[string]string{"env_file": "path", "volumes": "source"} {
			mounts, _ := service[section].([]any)
			for _, entry := range mounts {
				mount, ok := entry.(map[string]any)
				if !ok || section == "volumes" && mount["type"] != "bind" {
					continue
				}
				path, err := relative(mount[key])
				if err != nil {
					return err
				}
				mount[key] = path
			}
		}
	}
	networks := doc["networks"].(map[string]any)
	for name, network := range networks {
		if !slices.Contains([]string{"db", "broker", "storage"}, name) {
			delete(networks, name)
			continue
		}
		network.(map[string]any)["internal"] = true
	}
	data, err := yaml.Marshal(doc)
	if err != nil {
		return err
	}
	p.File = filepath.Join(stateDir, "recovery.yaml")
	*model = data
	return nil
}

type restoreChanges struct {
	migration              *release.MigrationPath
	previousEvidenceKey    string
	previousApplicationKey string
}

func (p project) load(dir string, stopped bool, changes restoreChanges) error {
	if err := p.run("database startup", nil, nil, "up", "-d", "--wait", "--wait-timeout", "180", "--no-deps", "postgres", "garage"); err != nil {
		return err
	}
	if err := p.run("bucket initialization", nil, nil, "run", "--no-deps", "--rm", "-T", "storage-init"); err != nil {
		return err
	}
	if err := p.run("broker preparation", nil, nil, "create", "dragonfly"); err != nil {
		return err
	}
	return load(dir, p, stopped, changes, func() error { return p.run("broker startup", nil, nil, "start", "dragonfly") })
}

func load(dir string, p adapter, stopped bool, changes restoreChanges, startBroker func() error) error {
	open := func(name string) (*os.File, error) { return os.Open(filepath.Join(dir, name)) }
	db, err := open("postgres.dump")
	if err != nil {
		return err
	}
	defer db.Close()
	if err = p.database(db, nil, "pg_restore", "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl", "-U", "kaede", "-d", "kaede"); err != nil {
		return err
	}
	if changes.migration != nil {
		plan, err := json.Marshal(changes.migration)
		if err != nil {
			return err
		}
		if err = p.transfer("migrate-setup", bytes.NewReader(plan), nil); err != nil {
			return err
		}
	}
	if changes.previousApplicationKey != "" {
		if err = p.transfer("rotate-application", strings.NewReader(changes.previousApplicationKey), nil); err != nil {
			return err
		}
	}
	// The archive contains the SQL cursor but not the derived index. A
	// surviving external index can have the right schema and newer data.
	// Queue the reset only on this copy. Workers run after cutover.
	const resetSearch = `UPDATE search_index_state SET reset_required=true,
		backfill_completed=false, backfill_after_id=NULL, backfill_after_domain=NULL,
		updated_at=now() WHERE id=1 AND enabled`
	if err = p.database(nil, nil, "psql", "-X", "-U", "kaede", "-d", "kaede", "-v", "ON_ERROR_STOP=1", "-c", resetSearch); err != nil {
		return fmt.Errorf("queue restored search rebuild: %w", err)
	}
	broker, err := open("dragonfly.tar")
	if err != nil {
		return err
	}
	defer broker.Close()
	var queues bytes.Buffer
	header, err := tar.NewReader(broker).Next()
	if err != nil {
		return err
	}
	if _, err = broker.Seek(0, io.SeekStart); err != nil {
		return err
	}
	logical := header.Name == "logical-v1.json"
	if logical {
		err = p.transfer("empty-broker", nil, nil)
	} else {
		err = p.transfer("load-broker", broker, &queues)
	}
	if err != nil {
		return err
	}
	if err = startBroker(); err != nil {
		return err
	}
	if logical {
		err = p.transfer("restore-broker", broker, nil)
	} else {
		err = p.transfer("finalize-broker", &queues, nil)
	}
	if err != nil {
		return err
	}
	objects, err := open("objects.bin")
	if err != nil {
		return err
	}
	defer objects.Close()
	step, input := "load-objects", io.Reader(objects)
	if changes.previousEvidenceKey != "" {
		// Fixed-width input, never a process argument or a target file.
		step = "rekey-objects"
		input = io.MultiReader(strings.NewReader(changes.previousEvidenceKey), objects)
	}
	if err = p.transfer(step, input, nil); err != nil {
		return err
	}
	if !stopped {
		return p.transfer("verify-recovery", nil, nil)
	}
	return p.transfer("verify", nil, nil)
}

type RestorePolicy struct {
	Signed            *release.Manifest
	MigrateSetup      bool
	RotateBundled     bool
	RotateEvidence    bool
	RotateApplication bool
}

func (p RestorePolicy) migration(m Manifest, version string) (*release.MigrationPath, error) {
	source := m.Deployment.Version
	target := p.Signed
	if p.MigrateSetup {
		if target == nil || target.Version != version || target.Digest == "" || target.QueueProtocol != 1 || m.Deployment.Profile != "production" || !strings.HasPrefix(source, "setup-") {
			return nil, errors.New("setup migration requires an adopted Production archive and a signed target")
		}
		path, ok := target.SetupRestorePaths[strings.TrimPrefix(source, "setup-")]
		if !ok || m.SetupMigrationSHA256 == "" || path.Baseline != m.SetupMigrationSHA256 || path.Target != target.MigrationSHA256 || len(path.Revisions) == 0 {
			return nil, errors.New("no signed isolated migration path for this setup revision and schema")
		}
		return &path, nil
	}
	if source == version || target != nil && target.Version == version && (source == "setup-"+target.Source || source == "setup-signed-"+version) {
		return nil, nil
	}
	return nil, errors.New("recovery release mismatch")
}

// Restore never attaches to an existing project and deliberately leaves the
// recovered data services isolated until a separate, supervised cutover.
func Restore(ctx context.Context, path, identity, expected, version string, opt compose.Options, client *kubernetes.Client, policy RestorePolicy) (string, error) {
	parent := filepath.Dir(opt.ConfigPath)
	if _, e := os.Lstat(parent); !os.IsNotExist(e) {
		return "", errors.New("restore requires a new installation directory")
	}
	work, err := os.MkdirTemp(filepath.Dir(parent), ".kaede-recovery-*")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(work)
	archive, err := readSet(path, identity, work)
	if err != nil {
		return "", err
	}
	if expected == "" || archive.SHA256 != expected || !slices.Contains([]string{"community", "production"}, archive.Manifest.Deployment.Profile) {
		return "", errors.New("recovery checksum or source profile mismatch")
	}
	if err := archive.Manifest.Channel.CheckRecovery(policy.Signed); err != nil {
		return "", err
	}
	migration, err := policy.migration(archive.Manifest, version)
	if err != nil {
		return "", err
	}
	if migration != nil && (opt.AllowLocalImages || opt.Images["backend"] != policy.Signed.Images["backend"]) {
		return "", errors.New("setup migration requires the signed backend image")
	}
	s := archive.snapshot
	profile, uid, ns := "community", "", ""
	if client != nil {
		profile, uid, ns = "production", client.Target().ClusterUID, client.Target().Namespace
	}
	if err = s.Retarget(profile, uid, ns); err != nil {
		return "", err
	}
	changes := restoreChanges{migration: migration}
	if policy.RotateApplication {
		changes.previousApplicationKey, err = s.ReplaceApplicationKey()
		if err != nil {
			return "", err
		}
	}
	if policy.RotateEvidence {
		changes.previousEvidenceKey, err = s.ReplaceEvidenceKey()
		if err != nil {
			return "", err
		}
	}
	if policy.RotateBundled {
		if err = s.RefreshBundledCredentials(); err != nil {
			return "", err
		}
	}
	if client == nil {
		if err = restoreEdge(s, archive.Manifest, opt); err != nil {
			return "", err
		}
		opt.EdgePort = 0
	}
	return restorePrepared(ctx, s, work, version, opt, client, archive.Receipt, changes, nil)
}

// MoveCommunity holds the source lock while preparing an isolated target.
// Only capture the final archive once storage and the recovery helper are
// ready. Never change the source snapshot when translating the target.
func MoveCommunity(ctx context.Context, path, archive, recipient, identity string, signed *release.Manifest, opt compose.Options, client *kubernetes.Client) (Receipt, error) {
	var receipt Receipt
	if client == nil {
		return receipt, errors.New("select a pinned Kubernetes target")
	}
	err := config.WithSnapshot(path, func(source *config.Snapshot) error {
		version := "local"
		if signed != nil {
			version, opt.Images = signed.Version, signed.Images
		} else if !opt.AllowLocalImages {
			return errors.New("select a signed Community release")
		}
		d, err := config.ReadDeployment(path, false)
		if err != nil || d == nil || d.Profile != "community" || d.Version != version || d.Revision != source.Revision || source.Modified() {
			return errors.New("select the unchanged deployed Community revision")
		}
		if pending, e := config.ReadDeployment(path, true); e != nil || pending != nil {
			return errors.New("finish interrupted operations before moving")
		}
		if signed != nil {
			if err := release.CheckDeployment(path, d.Version, signed, true); err != nil {
				return err
			}
		}
		if err = validate(source); err != nil {
			return err
		}
		if recipient == "" {
			recipient = source.Config.BackupRecipient
		}
		if recipient == "" {
			return errors.New("configure a backup recipient before moving")
		}
		if err = CheckIdentity(path, recipient, identity); err != nil {
			return err
		}
		t := client.Target()
		target := &config.Snapshot{Config: source.Config, Secrets: source.Secrets, Quarantine: source.Quarantine}
		if err = target.Retarget("production", t.ClusterUID, t.Namespace); err != nil {
			return err
		}
		work, err := os.MkdirTemp(filepath.Dir(filepath.Dir(opt.ConfigPath)), ".kaede-move-*")
		if err != nil {
			return err
		}
		defer os.RemoveAll(work)
		attempted := false
		_, err = restorePrepared(ctx, target, work, version, opt, client, Receipt{}, restoreChanges{}, func(op context.Context) (Receipt, error) {
			attempted = true
			var e error
			receipt, e = createLocked(op, source, path, archive, recipient, Offsite{}, true, nil, nil)
			if e != nil {
				return receipt, e
			}
			set, e := readSet(archive, identity, work)
			if e != nil {
				return receipt, e
			}
			if set.SHA256 != receipt.SHA256 || !set.Manifest.StayStopped || set.Manifest.Deployment != *d {
				return receipt, errors.New("final archive does not match the locked source")
			}
			return receipt, nil
		})
		if err != nil {
			if attempted {
				return fmt.Errorf("final capture began and Community writers may be stopped. Keep the target isolated and check source and archive status. To abandon the move after fencing the destination, use kaedectl backup resume-community --destination-fenced --yes: %w", err)
			}
			return fmt.Errorf("target preparation failed before stopping Community writers. Inspect the new directory and namespace before retrying: %w", err)
		}
		return err
	})
	return receipt, err
}

func restorePrepared(ctx context.Context, s *config.Snapshot, work, version string, opt compose.Options, client *kubernetes.Client, archive Receipt, changes restoreChanges, capture func(context.Context) (Receipt, error)) (string, error) {
	parent := filepath.Dir(opt.ConfigPath)
	profile, ns := s.Config.Profile, s.Config.Settings["KAEDE_NAMESPACE"]
	var err error
	if err = os.Mkdir(parent, 0700); err != nil {
		return "", err
	}
	if err = s.Save(opt.ConfigPath); err != nil {
		return "", err
	}
	var projectName string
	err = config.WithSnapshot(opt.ConfigPath, func(restored *config.Snapshot) error {
		if err := archive.Manifest.Channel.Restore(opt.ConfigPath); err != nil {
			return err
		}
		if client != nil {
			projectName = ns
			result, err := render.KubernetesWithFiles(restored, render.Options{Bundled: client.Target().Bundled, Namespace: ns, Backend: opt.Images["backend"], Frontend: opt.Images["frontend"], Images: opt.Images})
			if err != nil {
				return err
			}
			items := result["items"].([]kubernetes.Object)
			digest, err := kubernetes.Fingerprint(items)
			if err != nil {
				return err
			}
			d := config.Deployment{Revision: restored.Revision, Version: version, Digest: digest, Project: client.Identity(), Profile: profile, Phase: "isolated-restore", ArchiveSHA256: archive.SHA256}
			if err = config.SaveInventory(opt.ConfigPath, digest, items); err != nil {
				return err
			}
			if err = d.Record(opt.ConfigPath); err != nil {
				return err
			}
			if capture != nil {
				if err = client.CheckWorkerCapacity(ctx, restored.Config, items); err != nil {
					return err
				}
			}
			if err = client.NewRecoveryNamespace(ctx, items, func(op context.Context, start func() error) error {
				if capture != nil {
					if e := client.CheckImages(op, items, opt.Images); e != nil {
						return e
					}
					final, e := capture(op)
					if e != nil {
						return e
					}
					archive = final
					if e = final.Manifest.Channel.Restore(opt.ConfigPath); e != nil {
						return e
					}
					d.ArchiveSHA256 = final.SHA256
					if e = d.Record(opt.ConfigPath); e != nil {
						return e
					}
				}
				target := cluster{client, op}
				if e := load(work, target, archive.Manifest.StayStopped, changes, start); e != nil {
					return e
				}
				proof, e := recoveryProof(target, archive.Manifest.StayStopped)
				d.RecoverySHA256 = proof
				return e
			}); err != nil {
				return err
			}
			if d.NamespaceUID, err = client.NamespaceUID(ctx); err != nil {
				return err
			}
			d.Phase = "isolated-verified"
			return d.Record(opt.ConfigPath)
		}
		opt.PublicTLS = restored.Config.PublicTLS
		target, err := compose.Stage(restored, opt)
		if err != nil {
			return err
		}
		if err = isolate(target); err != nil {
			return err
		}
		projectName = target.Name
		p := project{target, ctx}
		d := config.Deployment{Revision: restored.Revision, Project: target.Name, Version: version, Digest: target.Digest, Profile: "community", Phase: "isolated-restore", ArchiveSHA256: archive.SHA256}
		if err = d.Record(opt.ConfigPath); err != nil {
			return err
		}
		if err = p.load(work, archive.Manifest.StayStopped, changes); err != nil {
			return err
		}
		if d.RecoverySHA256, err = recoveryProof(p, archive.Manifest.StayStopped); err != nil {
			return err
		}
		d.Phase = "isolated-verified"
		return d.Record(opt.ConfigPath)
	})
	return projectName, err
}

func restoreEdge(s *config.Snapshot, m Manifest, opt compose.Options) error {
	if opt.PublicTLS && opt.EdgePort != 0 {
		return errors.New("choose public TLS or a loopback port")
	}
	tls, port := m.PublicTLS || s.Config.PublicTLS, m.EdgePort
	if opt.PublicTLS {
		tls, port = true, 0
	}
	if opt.EdgePort != 0 {
		tls, port = false, opt.EdgePort
	}
	if tls && port != 0 || port != 0 && (port < 1024 || port > 65535) {
		return errors.New("invalid Community recovery listener")
	}
	if tls != s.Config.PublicTLS {
		if err := s.Config.Set("network.public_tls", strconv.FormatBool(tls)); err != nil {
			return err
		}
	}
	if port != 0 {
		return s.Config.Set("settings.KAEDE_CADDY_HOST_PORT", strconv.Itoa(port))
	}
	return nil
}
