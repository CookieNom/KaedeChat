package release

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	deploy "github.com/CookieNom/KaedeChat/deploy"
)

// Set by the release build on each native platform.
var rendererSHA256 string

// Manifest is the signed contract between server-release.yml and kaedectl.
// Versions are stable server tags without the server-v prefix.
type Manifest struct {
	installedOnly bool
	mirroredFrom  map[string]string
	// Derived from authenticated bytes only.
	Revoked           map[string]bool          `json:"-"`
	Digest            string                   `json:"-"`
	ChannelDigest     string                   `json:"-"`
	Format            int                      `json:"format"`
	Version           string                   `json:"version"`
	Source            string                   `json:"source"`
	RendererSHA256    string                   `json:"renderer_sha256,omitempty"`
	MinimumInstaller  string                   `json:"minimum_installer"`
	MinimumUpgrade    string                   `json:"minimum_upgrade"`
	QueueProtocol     int                      `json:"queue_protocol"`
	Images            map[string]string        `json:"images"`
	Artifacts         map[string]string        `json:"artifacts"`
	SettingsSHA256    string                   `json:"settings_sha256"`
	MigrationSHA256   string                   `json:"migration_sha256"`
	SetupRestorePaths map[string]MigrationPath `json:"setup_restore_paths,omitempty"`
	MaintenancePaths  map[string]MigrationPath `json:"maintenance_paths,omitempty"`
	Paths             []MigrationPath          `json:"paths"`
}

type Policy struct {
	ResumeSHA256  string // Only from a saved online transition checkpoint.
	metadataOnly  bool
	installedOnly bool
	Installer     string
	TrustedRoot   string
	Revoked       map[string]bool
}

var stable = regexp.MustCompile(`^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$`)
var sha256hex = regexp.MustCompile(`^[a-f0-9]{64}$`)
var source = regexp.MustCompile(`^[a-f0-9]{40}$`)
var artifact = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]*$`)
var imageRef = regexp.MustCompile(`^[a-z0-9][a-z0-9.:/_-]*@sha256:([0-9a-f]{64})$`)

func atLeast(version, minimum string) bool {
	if !stable.MatchString(version) || !stable.MatchString(minimum) {
		return false
	}
	var a, b [3]int
	fmt.Sscanf(version, "%d.%d.%d", &a[0], &a[1], &a[2])
	fmt.Sscanf(minimum, "%d.%d.%d", &b[0], &b[1], &b[2])
	for i := range a {
		if a[i] != b[i] {
			return a[i] > b[i]
		}
	}
	return true
}

func uniqueRevisions(revisions []string) bool {
	ids := map[string]bool{}
	for _, id := range revisions {
		if !artifact.MatchString(id) || ids[id] {
			return false
		}
		ids[id] = true
	}
	return true
}
func (m Manifest) Check(policy Policy) error {
	if m.Format != 1 || !source.MatchString(m.Source) || !atLeast(m.Version, m.MinimumUpgrade) || !stable.MatchString(m.MinimumInstaller) || (!policy.metadataOnly && !policy.installedOnly && !atLeast(policy.Installer, m.MinimumInstaller)) {
		return errors.New("unsupported release or installer version")
	}
	if m.RendererSHA256 != "" && !sha256hex.MatchString(m.RendererSHA256) {
		return errors.New("invalid renderer fingerprint")
	}
	if !policy.metadataOnly && !policy.installedOnly && rendererSHA256 != m.RendererSHA256 {
		return errors.New("use the kaedectl binary supplied with this server release")
	}
	if !sha256hex.MatchString(m.MigrationSHA256) || !sha256hex.MatchString(m.SettingsSHA256) || m.Artifacts["kaede.schema.json"] != m.SettingsSHA256 {
		return errors.New("missing migration or settings metadata")
	}
	if m.Images["backend"] == "" || m.Images["frontend"] == "" || m.Images["clamav"] == "" {
		return errors.New("missing application images")
	}
	for key, image := range m.Images {
		matches := imageRef.FindStringSubmatch(image)
		if !artifact.MatchString(key) || len(matches) != 2 || policy.Revoked[matches[1]] {
			return errors.New("unpinned or withdrawn release image")
		}
	}
	for name, digest := range m.Artifacts {
		if !artifact.MatchString(name) || !sha256hex.MatchString(digest) || policy.Revoked[digest] {
			return errors.New("invalid or withdrawn release asset")
		}
	}
	for revision, path := range m.SetupRestorePaths {
		if !source.MatchString(revision) || m.QueueProtocol != 1 || !sha256hex.MatchString(path.Baseline) || path.Target != m.MigrationSHA256 || len(path.Revisions) == 0 || !uniqueRevisions(path.Revisions) {
			return errors.New("invalid setup restore path")
		}
	}
	for digest, path := range m.MaintenancePaths {
		if !sha256hex.MatchString(digest) || !sha256hex.MatchString(path.Baseline) || path.Target != m.MigrationSHA256 || path.Revisions == nil || !uniqueRevisions(path.Revisions) {
			return errors.New("invalid maintenance path")
		}
	}
	seen := map[string]bool{}
	for _, p := range m.Paths {
		if !sha256hex.MatchString(p.Baseline) || seen[p.Baseline] || p.Target != m.MigrationSHA256 || p.Revisions == nil {
			return errors.New("inconsistent migration paths")
		}
		seen[p.Baseline] = true
		if !uniqueRevisions(p.Revisions) {
			return errors.New("invalid migration chain")
		}
	}
	return nil
}

// VerifyInstalled authenticates signed metadata for comparison with an
// existing deployment only. The caller must match its inventory before
// changing anything. This manifest cannot authorize a target or an asset.
func VerifyInstalled(ctx context.Context, path, version string, policy Policy) (*Manifest, error) {
	policy.installedOnly = true
	return Verify(ctx, path, version, policy)
}

// VerifyPolicySource checks a previous release's pins without requiring its
// renderer. Admission must still reject every withdrawn image and artifact.
func VerifyPolicySource(ctx context.Context, path, version string, policy Policy) (*Manifest, error) {
	policy.metadataOnly = true
	m, err := Verify(ctx, path, version, policy)
	if err != nil {
		return nil, err
	}
	m.installedOnly = true
	return m, nil
}

// Verify reads the manifest exactly once and supplies those same bytes to the
// verifier. The signer and expected tag are independent of untrusted metadata.
func Verify(ctx context.Context, path, version string, policy Policy) (*Manifest, error) {
	if !stable.MatchString(version) {
		return nil, errors.New("expected a stable server version")
	}
	if policy.TrustedRoot != "" {
		if err := Independent(policy.TrustedRoot, filepath.Dir(path)); err != nil {
			return nil, err
		}
	}
	channel, err := signedBytes(ctx, filepath.Join(filepath.Dir(path), "channel.json"), version, policy.TrustedRoot)
	if err != nil {
		return nil, err
	}
	raw, err := signedBytes(ctx, path, version, policy.TrustedRoot)
	if err != nil {
		return nil, err
	}
	return checkChannel(channel, raw, version, policy)
}

func checkChannel(channel, raw []byte, version string, policy Policy) (*Manifest, error) {
	var index struct {
		Format  int      `json:"format"`
		Version string   `json:"version"`
		Source  string   `json:"source"`
		Digest  string   `json:"manifest_sha256"`
		Revoked []string `json:"revoked"`
	}
	dec := json.NewDecoder(bytes.NewReader(channel))
	dec.DisallowUnknownFields()
	if dec.Decode(&index) != nil || dec.Decode(new(any)) != io.EOF || index.Format != 1 || index.Version != version || index.Revoked == nil || index.Digest != hash(raw) {
		return nil, errors.New("channel does not match the expected release")
	}
	var known []string
	data, err := deploy.Assets.ReadFile("revoked.json")
	if err != nil || json.Unmarshal(data, &known) != nil {
		return nil, errors.New("invalid embedded revocations")
	}
	deny := map[string]bool{}
	for k, v := range policy.Revoked {
		deny[k] = v
	}
	for _, d := range append(known, index.Revoked...) {
		if !sha256hex.MatchString(d) {
			return nil, errors.New("invalid revocation")
		}
		deny[d] = true
	}
	if !policy.installedOnly && (deny[index.Digest] || deny[hash(channel)]) {
		return nil, errors.New("withdrawn release")
	}
	policy.Revoked = deny
	if policy.installedOnly {
		policy.Revoked = nil
	}
	m, err := decodeManifest(raw, version, policy)
	if err != nil {
		return nil, err
	}
	if m.Source != index.Source || m.Artifacts["migrations.json"] != m.MigrationSHA256 {
		return nil, errors.New("release source or migration baseline mismatch")
	}
	m.installedOnly = policy.installedOnly
	m.Revoked, m.Digest, m.ChannelDigest = deny, index.Digest, hash(channel)
	return m, nil
}

func signedBytes(ctx context.Context, path, version, root string) ([]byte, error) {
	raw, err := limitedFile(path, 8<<20)
	if err != nil {
		return nil, err
	}
	bundle, err := limitedFile(path+".sigstore.json", 2<<20)
	if err != nil {
		return nil, err
	}
	dir, err := os.MkdirTemp("", "kaede-verify-*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)
	blob := filepath.Join(dir, "release.json")
	if err = os.WriteFile(blob, raw, 0600); err != nil {
		return nil, err
	}
	if err = os.WriteFile(blob+".bundle", bundle, 0600); err != nil {
		return nil, err
	}
	if err = VerifyFile(ctx, blob, blob+".bundle", version, root); err != nil {
		return nil, err
	}
	return raw, nil
}

// VerifyFile checks a detached asset signature under the same workflow and
// tag as the signed channel. Use a private copy when consuming metadata.
func VerifyFile(ctx context.Context, blob, bundle, version, root string) error {
	if !stable.MatchString(version) {
		return errors.New("invalid release version")
	}
	identity := "https://github.com/CookieNom/KaedeChat/.github/workflows/server-release.yml@refs/tags/server-v" + version
	return verifyGitHubBlob(ctx, blob, bundle, identity, root)
}

func verifyGitHubBlob(ctx context.Context, blob, bundle, identity, root string) error {
	ctx, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	args := []string{"verify-blob", "--bundle", bundle, "--certificate-identity", identity, "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com"}
	if root != "" {
		args = append(args, "--trusted-root", root)
	}
	cmd := exec.CommandContext(ctx, "cosign", append(args, blob)...)
	if err := cmd.Run(); err != nil {
		return errors.New("release signature verification failed, check cosign and the expected server version")
	}
	return nil
}

func limitedFile(path string, limit int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil || int64(len(data)) > limit || len(data) == 0 {
		return nil, errors.New("invalid release metadata size")
	}
	return data, nil
}

func decodeManifest(raw []byte, version string, policy Policy) (*Manifest, error) {
	var m Manifest
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if dec.Decode(&m) != nil || dec.Decode(new(any)) != io.EOF || m.Version != version {
		return nil, errors.New("unexpected server release manifest")
	}
	if err := m.Check(policy); err != nil {
		return nil, err
	}
	return &m, nil
}

// MigrationCommand passes only revisions named by the verified release to
// Alembic. The database runner independently checks its actual pending heads.
func (m Manifest) MigrationCommand(previous []byte) ([]string, error) {
	for _, p := range m.Paths {
		if p.Baseline == hash(previous) && p.Target == m.MigrationSHA256 && p.Revisions != nil {
			return []string{"alembic", "-x", "online=true", "-x", "approved=" + strings.Join(p.Revisions, ","), "upgrade", "head"}, nil
		}
	}
	return nil, errors.New("no signed migration path from this installation")
}

func (m Manifest) UpgradePath(installed string, previous, report []byte) error {
	if !atLeast(installed, m.MinimumUpgrade) || atLeast(installed, m.Version) {
		return errors.New("unsupported upgrade source or downgrade")
	}
	for _, p := range m.Paths {
		if p.Baseline == hash(previous) {
			return p.CheckOnline(previous, report)
		}
	}
	return errors.New("no signed migration path from this installation")
}

func (m Manifest) VerifyAsset(name string, content []byte) error {
	if m.installedOnly || !artifact.MatchString(name) || !strings.EqualFold(m.Artifacts[name], hash(content)) {
		return errors.New("missing asset or checksum mismatch")
	}
	return nil
}

// Withdrawn includes the channel, manifest, images and signed assets.
func (m Manifest) Withdrawn(deny map[string]bool) bool {
	if deny[m.Digest] || deny[m.ChannelDigest] {
		return true
	}
	for _, image := range m.Images {
		if _, digest, ok := strings.Cut(image, "@sha256:"); ok && deny[digest] {
			return true
		}
	}
	for _, digest := range m.Artifacts {
		if deny[digest] {
			return true
		}
	}
	return false
}

// Transition requires an explicit online path in the newer release, even when
// two releases contain the same migration set. A downgrade can only undo a
// compatible application rollout and must never run a database downgrade.
func Transition(installed, candidate *Manifest, rollback bool) error {
	return transition(installed, candidate, rollback, false)
}

// TransitionWithReporterChange is for targets that do not run the Kubernetes
// sidecar or will check its precise StatefulSet diff under maintenance.
func TransitionWithReporterChange(installed, candidate *Manifest, rollback bool) error {
	return transition(installed, candidate, rollback, true)
}

func transition(installed, candidate *Manifest, rollback, reporter bool) error {
	if candidate.installedOnly || candidate.Withdrawn(installed.Revoked) || candidate.Withdrawn(candidate.Revoked) {
		return errors.New("transition target is withdrawn or verified for comparison only")
	}
	older, newer := installed, candidate
	if rollback {
		older, newer = candidate, installed
	}
	if _, review := newer.MaintenancePaths[older.Digest]; review {
		return errors.New("release pair requires explicit maintenance and does not support application rollback")
	}
	if !atLeast(older.Version, newer.MinimumUpgrade) || atLeast(older.Version, newer.Version) {
		return errors.New("unsupported release direction or source version")
	}
	if older.QueueProtocol < 1 || older.QueueProtocol != newer.QueueProtocol {
		return errors.New("queued payload compatibility not established")
	}
	if older.SettingsSHA256 != newer.SettingsSHA256 {
		return errors.New("settings schema change requires review")
	}
	for _, pair := range [][2]*Manifest{{older, newer}, {newer, older}} {
		for k, image := range pair[0].Images {
			if k != "backend" && k != "frontend" && k != "clamav" && !(reporter && k == "capacity") && pair[1].Images[k] != image {
				return errors.New("data or infrastructure image changes require maintenance")
			}
		}
	}
	for _, path := range newer.Paths {
		if path.Baseline == older.MigrationSHA256 && path.Target == newer.MigrationSHA256 && path.Revisions != nil {
			return nil
		}
	}
	return errors.New("no verified compatible migration path")
}

func (m *Manifest) Baseline(manifest string) ([]byte, error) {
	raw, err := limitedFile(filepath.Join(filepath.Dir(manifest), "migrations.json"), 8<<20)
	if err != nil || hash(raw) != m.MigrationSHA256 || !json.Valid(raw) {
		return nil, errors.New("missing or corrupt migration baseline")
	}
	return raw, nil
}
