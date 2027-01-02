package config

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
)

// WithSnapshot holds the editor lock for the whole operation, including the
// final state publication. Code inside the callback must not reopen the file.
func WithSnapshot(path string, work func(*Snapshot) error) error {
	return withInstallation(path, false, work)
}

// WithDeployedSnapshot is for ordinary backups only. Never let pending
// credentials or a draft recipient enter the recovery set.
func WithDeployedSnapshot(path string, work func(*Snapshot) error) error {
	return withInstallation(path, true, work)
}

// OperationIdle is a point-in-time diagnostic only. Never use it to authorize
// a change. A failed probe cannot distinguish a busy lock from an I/O error.
func OperationIdle(path string) bool {
	unlock, err := lockInstallation(path)
	if err != nil {
		return false
	}
	unlock()
	return true
}

func withInstallation(path string, deployed bool, work func(*Snapshot) error) error {
	root := filepath.Join(filepath.Dir(path), ".kaede")
	for _, dir := range []string{root, filepath.Join(root, "state"), filepath.Join(root, "revisions")} {
		if err := check(dir, true); err != nil {
			return err
		}
	}
	unlock, err := lock(filepath.Join(root, "state", "operation.lock"))
	if err != nil {
		return err
	}
	defer unlock()
	if deployed {
		// An ordinary backup must neither publish nor depend on an
		// interrupted editor transaction. The rollout journal still fences it.
		if op, e := ReadDeployment(path, true); e != nil || op != nil {
			return ErrRecovery
		}
		d, e := ReadDeployment(path, false)
		if e != nil || d == nil {
			return errors.New("backup requires an installed release")
		}
		if e = check(path, false); e != nil {
			return e
		}
		installed, e := SavedRevision(path, d.Revision)
		if e != nil {
			return e
		}
		if installed.Config.Profile != d.Profile {
			return errors.New("backup profile differs from deployment")
		}
		return work(installed)
	}
	if err = recoverEdit(root, path); err != nil {
		return err
	}
	s, err := openLocked(path)
	if err != nil {
		return err
	}
	saved, err := private(filepath.Join(root, "revisions", s.Revision, "kaede.yaml"))
	if err != nil {
		return err
	}
	data, err := private(path)
	if err != nil || !bytes.Equal(saved, data) {
		return errors.New("review the edited configuration and run kaedectl config save --yes before deployment")
	}
	return work(s)
}

type Deployment struct {
	// Canonical references only, never authentication material or secret values.
	Infisical      string `json:"infisical_mapping,omitempty"`
	Revision       string `json:"revision"`
	Version        string `json:"version"`
	Profile        string `json:"profile"`
	Project        string `json:"project"`
	Digest         string `json:"digest"`
	Phase          string `json:"phase,omitempty"`
	HandoffSHA256  string `json:"handoff_sha256,omitempty"`
	ArchiveSHA256  string `json:"archive_sha256,omitempty"`
	RecoverySHA256 string `json:"recovery_sha256,omitempty"`
	NamespaceUID   string `json:"namespace_uid,omitempty"`
	// Only for an in-progress online release switch. A resume must
	// reverify the archive admitted before the first mutation.
	OnlineBackupSHA256  string `json:"online_backup_sha256,omitempty"`
	OnlineReleaseSHA256 string `json:"online_release_sha256,omitempty"`
	OnlineStartedNS     int64  `json:"online_started_ns,omitempty"`
}

// CheckInstall permits only an exact retry of an installation checkpoint.
// Restore deliberately shares the target inventory with an ordinary install.
func (d Deployment) CheckInstall(target Deployment) error {
	if d.ArchiveSHA256 != "" || d.Phase == "isolated-restore" || d.Phase == "isolated-verified" {
		return errors.New("restore is isolated, ordinary deployment is disabled")
	}
	switch d.Phase {
	case "":
	case "kubernetes":
		if d.Profile == "community" {
			return ErrRecovery
		}
	case "preflight", "storage", "storage-init", "migrate", "application", "edge":
		if d.Profile != "community" {
			return ErrRecovery
		}
	default:
		return ErrRecovery
	}
	d.Phase, target.Phase = "", ""
	if d != target {
		return errors.New("deployment target or inventory changed, reconcile the previous release first")
	}
	return nil
}

func stateFile(path string, pending bool) string {
	name := "deployed.json"
	if pending {
		name = "operation.json"
	}
	return filepath.Join(filepath.Dir(path), ".kaede", "state", name)
}

// SaveProjectIdentity is called under the installation lock before any
// volumes are created. Publish only a complete, synced project name.
func SaveProjectIdentity(path, name string) error {
	id := filepath.Join(filepath.Dir(stateFile(path, false)), "project")
	if _, err := os.Lstat(id); !os.IsNotExist(err) {
		return errors.New("cannot replace an existing Compose project identity")
	}
	return atomic(id, []byte(name))
}

// Keep journal metadata out of deployment comparisons and backup manifests.
// A new attempt at the same target must never match an earlier completion.
type deploymentRecord struct {
	Deployment
	Attempt    string `json:"attempt,omitempty"`
	Completed  string `json:"completed_checkpoint_sha256,omitempty"`
	checkpoint string
}

func readRecord(path string, pending bool) (*deploymentRecord, error) {
	raw, err := private(stateFile(path, pending))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var d deploymentRecord
	if json.Unmarshal(raw, &d) != nil || !revision.MatchString(d.Revision) || d.Version == "" || d.Profile == "" || pending != (d.Phase != "") {
		return nil, errors.New("invalid deployment record")
	}
	if pending && d.Attempt != "" {
		sum := sha256.Sum256(raw)
		d.checkpoint = hex.EncodeToString(sum[:])
	}
	if !pending && (d.OnlineBackupSHA256 != "" || d.OnlineReleaseSHA256 != "" || d.OnlineStartedNS != 0) {
		return nil, errors.New("unexpected online checkpoint in installed deployment")
	}
	return &d, nil
}

func ReadDeployment(path string, pending bool) (*Deployment, error) {
	d, err := readRecord(path, pending)
	if err != nil || d == nil {
		return nil, err
	}
	if pending && d.checkpoint != "" {
		installed, err := readRecord(path, false)
		if err != nil {
			return nil, err
		}
		if installed != nil && installed.Completed == d.checkpoint {
			return nil, nil
		}
	}
	return &d.Deployment, nil
}

func (d Deployment) Record(path string) error {
	record := deploymentRecord{Deployment: d}
	if d.Phase != "" {
		attempt, err := random(16)
		if err != nil {
			return err
		}
		record.Attempt = attempt
	} else {
		record.OnlineBackupSHA256, record.OnlineStartedNS = "", 0
		record.OnlineReleaseSHA256 = ""
		pending, err := readRecord(path, true)
		if err != nil {
			return err
		}
		if pending != nil {
			record.Completed = pending.checkpoint
		}
	}
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	if err = atomic(stateFile(path, d.Phase != ""), data); err != nil {
		return err
	}
	if d.Phase == "" {
		err = os.Remove(stateFile(path, true))
		// Publication commits the exact checkpoint. A failed cleanup
		// must not cause the caller to fence an already committed rollout.
		if os.IsNotExist(err) || record.Completed != "" {
			return nil
		}
	}
	return err
}

func (s *Snapshot) Modified() bool {
	data, err := s.Config.YAML()
	return s.unsavedFile || err != nil || sha256.Sum256(data) != s.original
}

// ReadPrivate rejects links and verifies the operator's access controls.
func ReadPrivate(path string) ([]byte, error) { return private(path) }

// Errors used by unattended callers. A rollback is only complete once the
// original release is also durably recorded.
var (
	ErrPreflight = errors.New("preflight failed")
	ErrRestored  = errors.New("previous release restored")
	ErrRecovery  = errors.New("manual recovery required")
)

func Restored(cause, record error) error {
	if record != nil {
		return errors.Join(cause, ErrRecovery, record)
	}
	return errors.Join(cause, ErrRestored)
}

// An ordinary Kubernetes backup borrows the deployment journal until its
// original replicas are ready. Never journal pod templates or credentials.
type backupOperation struct {
	Deployment
	Restart json.RawMessage `json:"restart"`
}

// BeginBackupRestart runs under the installation lock, before the first scale.
func BeginBackupRestart(path, project string, restart json.RawMessage) error {
	d, err := ReadDeployment(path, false)
	if err != nil || d == nil || d.Profile != "production" || d.Project != project {
		return errors.New("backup target differs from installed release")
	}
	if pending, err := ReadDeployment(path, true); err != nil || pending != nil {
		return ErrRecovery
	}
	d.Phase = "backup"
	data, err := json.Marshal(backupOperation{*d, restart})
	if err != nil {
		return err
	}
	return atomic(stateFile(path, true), data)
}

// FinishBackupRestart is called only under the installation lock, after
// confirming the workloads have recovered under the deployment lease.
func FinishBackupRestart(path string) error {
	d, err := ReadDeployment(path, false)
	op, e := ReadDeployment(path, true)
	if err != nil || e != nil || d == nil || op == nil || d.Profile != "production" {
		return ErrRecovery
	}
	d.Phase = "backup"
	if *op != *d {
		return ErrRecovery
	}
	return os.Remove(stateFile(path, true))
}

// WithBackupRestart never reads a draft configuration and never resumes a
// move, installation, maintenance transition or a different installed release.
func WithBackupRestart(path, project string, restore func(json.RawMessage) error) error {
	unlock, err := lockInstallation(path)
	if err != nil {
		return err
	}
	defer unlock()
	d, err := ReadDeployment(path, false)
	raw, e := private(stateFile(path, true))
	var op backupOperation
	if err != nil || d == nil || d.Profile != "production" || d.Project != project || e != nil || json.Unmarshal(raw, &op) != nil || len(op.Restart) == 0 {
		return errors.New("no matching interrupted Kubernetes backup for this target")
	}
	d.Phase = "backup"
	if *d != op.Deployment {
		return ErrRecovery
	}
	if err := restore(op.Restart); err != nil {
		return err
	}
	return FinishBackupRestart(path)
}
