package release

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const repo = "CookieNom/KaedeChat"

// Stable accepts only signed server version syntax. Exclude local builds and
// adopted checkouts before any remote discovery.
func Stable(version string) bool { return stable.MatchString(version) }

// A tag is a discovery hint, never authority to install. A malformed or
// unverifiable latest release must not silently select an older candidate.
func newest(tags []string) (string, error) {
	best := ""
	for _, tag := range tags {
		v, ok := strings.CutPrefix(tag, "server-v")
		if ok && stable.MatchString(v) && (best == "" || atLeast(v, best)) {
			best = v
		}
	}
	if best == "" {
		return "", errors.New("no stable server release found")
	}
	return best, nil
}

func download(ctx context.Context, url string) ([]byte, error) {
	client := &http.Client{Timeout: 45 * time.Second, CheckRedirect: func(req *http.Request, via []*http.Request) error {
		if len(via) > 4 || req.URL.Scheme != "https" {
			return errors.New("invalid asset redirect")
		}
		return nil
	}}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, errors.New("release download failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("release metadata unavailable (%d)", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, (8<<20)+1))
	if err != nil || len(data) == 0 || len(data) > 8<<20 {
		return nil, errors.New("invalid metadata response")
	}
	return data, nil
}

// Mirror is either an operator-supplied offline directory, or empty for
// public releases. Never use URLs or paths provided by the listing.
type Mirror string

func (m Mirror) Latest(ctx context.Context) (string, error) {
	var tags []string
	if m != "" {
		entries, err := os.ReadDir(string(m))
		if err != nil {
			return "", err
		}
		for _, e := range entries {
			if e.IsDir() {
				tags = append(tags, e.Name())
			}
		}
		return newest(tags)
	}
	for page := 1; page <= 100; page++ {
		raw, err := download(ctx, fmt.Sprintf("https://api.github.com/repos/%s/releases?per_page=100&page=%d", repo, page))
		if err != nil {
			return "", err
		}
		var batch []struct {
			Tag               string `json:"tag_name"`
			Draft, Prerelease bool
		}
		if json.Unmarshal(raw, &batch) != nil || batch == nil {
			return "", errors.New("invalid release listing")
		}
		for _, e := range batch {
			if !e.Draft && !e.Prerelease {
				tags = append(tags, e.Tag)
			}
		}
		if len(batch) < 100 {
			return newest(tags)
		}
	}
	return "", errors.New("incomplete release listing")
}

// FetchInstalled retrieves the signed baseline for an existing installation.
func (m Mirror) FetchInstalled(ctx context.Context, dir, version string, policy Policy) (*Manifest, string, error) {
	policy.installedOnly = true
	return m.Fetch(ctx, dir, version, policy)
}

// FetchMetadata permits discovery and notifications across installer
// changes. A transition rechecks the candidate with the actual installer.
func (m Mirror) FetchMetadata(ctx context.Context, dir, version, root string) (*Manifest, string, error) {
	return m.Fetch(ctx, dir, version, Policy{metadataOnly: true, TrustedRoot: root})
}

func (m Mirror) Fetch(ctx context.Context, dir, version string, policy Policy) (*Manifest, string, error) {
	if !stable.MatchString(version) {
		return nil, "", errors.New("expected installed stable server version")
	}
	tag := "server-v" + version
	dest := filepath.Join(dir, tag)
	if err := os.Mkdir(dest, 0700); err != nil {
		return nil, "", err
	}
	for _, name := range []string{"release.json", "release.json.sigstore.json", "channel.json", "channel.json.sigstore.json", "migrations.json"} {
		var raw []byte
		var err error
		if m != "" {
			raw, err = limitedFile(filepath.Join(string(m), tag, name), 8<<20)
		} else {
			raw, err = download(ctx, "https://github.com/"+repo+"/releases/download/"+tag+"/"+name)
		}
		if err != nil {
			return nil, "", err
		}
		if err = os.WriteFile(filepath.Join(dest, name), raw, 0600); err != nil {
			return nil, "", err
		}
	}
	path := filepath.Join(dest, "release.json")
	manifest, err := Verify(ctx, path, version, policy)
	if err != nil {
		return nil, "", err
	}
	_, err = manifest.Baseline(path)
	return manifest, path, err
}

// Observe is called under the installation lock. A deliberate application
// rollback cannot also roll back the security state of the release channel.
func Observe(configPath, installed string, m *Manifest) error {
	return observe(configPath, installed, m, forwardChannel, true)
}

// CheckDeployment applies saved withdrawals even when the signed files came
// from an offline cache. Only the already selected version may run below the
// update floor, for example after a rollback. Persist under the installation lock.
func CheckDeployment(path, installed string, m *Manifest, persist bool) error {
	mode := forwardChannel
	if installed != "" {
		if installed != m.Version {
			return errors.New("use upgrade or rollback to change the installed version")
		}
		mode = resumeChannel
	}
	return observe(path, m.Version, m, mode, persist)
}

// TransitionPin binds both verified manifests and their signed channels in
// order. Neither a replacement under the same tag nor a different direction
// can use an interrupted switch's approval.
func TransitionPin(installed, candidate *Manifest, rollback bool) string {
	return hash([]byte(fmt.Sprintf("%t:%s:%s:%s:%s", rollback, installed.Digest, installed.ChannelDigest, candidate.Digest, candidate.ChannelDigest)))
}

type channelMode int

const (
	forwardChannel channelMode = iota
	sourceChannel
	resumeChannel
)

// ObserveTransition combines withdrawals from both authenticated releases
// and local state. A rollback can target an older trusted release without
// lowering the minimum version for future automatic updates.
func ObserveTransition(path string, installed, candidate *Manifest, rollback bool, policy Policy) error {
	return checkTransition(path, installed, candidate, rollback, policy, true)
}

// PreviewTransition validates the same channel floor without advancing it.
func PreviewTransition(path string, installed, candidate *Manifest, rollback bool, policy Policy) error {
	return checkTransition(path, installed, candidate, rollback, policy, false)
}

func checkTransition(path string, installed, candidate *Manifest, rollback bool, policy Policy, persist bool) error {
	newer, other := candidate, installed
	mode := forwardChannel
	if policy.ResumeSHA256 != "" {
		if policy.ResumeSHA256 != TransitionPin(installed, candidate, rollback) {
			return errors.New("signed release files differ from the interrupted switch")
		}
		mode = resumeChannel
	}
	if rollback {
		newer, other = installed, candidate
		mode = sourceChannel
	}
	if newer.Revoked == nil || candidate.installedOnly {
		return errors.New("comparison metadata cannot authorize a transition")
	}
	for digest, revoked := range policy.Revoked {
		if revoked {
			newer.Revoked[digest] = true
		}
	}
	for digest := range other.Revoked {
		newer.Revoked[digest] = true
	}
	if err := observe(path, installed.Version, newer, mode, persist); err != nil {
		return err
	}
	policy.Revoked = newer.Revoked
	if candidate.Withdrawn(policy.Revoked) || candidate.Check(policy) != nil {
		return errors.New("transition includes a withdrawn release or artifact")
	}
	return nil
}

// ChannelState is the installation's highest observed release and cumulative
// withdrawals. A missing state is valid for installations predating tracking.
type ChannelState struct {
	Version string          `json:"version"`
	Digest  string          `json:"digest"`
	Revoked map[string]bool `json:"revoked"`
}

func channelPath(configPath string) string {
	return filepath.Join(filepath.Dir(configPath), ".kaede", "state", "channel.json")
}

func (s *ChannelState) Validate() error {
	if s == nil {
		return nil
	}
	if !Stable(s.Version) || !sha256hex.MatchString(s.Digest) || s.Revoked == nil {
		return errors.New("invalid saved release channel")
	}
	for digest, denied := range s.Revoked {
		if !sha256hex.MatchString(digest) || !denied {
			return errors.New("invalid saved revocation")
		}
	}
	return nil
}

func ReadChannel(configPath string) (*ChannelState, error) {
	raw, err := os.ReadFile(channelPath(configPath))
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var seen ChannelState
	if json.Unmarshal(raw, &seen) != nil {
		return nil, errors.New("invalid saved release channel")
	}
	return &seen, seen.Validate()
}

// CheckRecovery permits an older installed version after a rollback, but
// never a withdrawn image or a changed manifest under the saved version.
func (s *ChannelState) CheckRecovery(m *Manifest) error {
	if s != nil && m != nil && (m.Withdrawn(s.Revoked) || m.Version == s.Version && m.Digest != s.Digest) {
		return errors.New("withdrawn or conflicting recovery release")
	}
	return nil
}

// Restore seeds a new, locked installation from a verified recovery set.
func (s *ChannelState) Restore(configPath string) error {
	if s == nil {
		return nil
	}
	if err := s.Validate(); err != nil {
		return err
	}
	if _, err := os.Lstat(channelPath(configPath)); !os.IsNotExist(err) {
		return errors.New("cannot replace existing release channel")
	}
	return s.save(configPath)
}

// RecordInstalled restores management of an already running, inventory-matched
// source. It can be withdrawn because no workload is started or changed.
func RecordInstalled(path string, m *Manifest) error {
	return observe(path, m.Version, m, sourceChannel, true)
}

func observe(configPath, installed string, m *Manifest, mode channelMode, persist bool) error {
	seen, err := ReadChannel(configPath)
	if err != nil {
		return err
	}
	if seen == nil {
		seen = &ChannelState{}
	} else if (mode == forwardChannel && !atLeast(m.Version, seen.Version)) ||
		(m.Version == seen.Version && seen.Digest != m.Digest) {
		return errors.New("stale or conflicting signed channel")
	}
	if !atLeast(m.Version, installed) || !sha256hex.MatchString(m.Digest) || m.Revoked == nil {
		return errors.New("release older than installation or unverifiable channel")
	}
	for revoked := range seen.Revoked {
		m.Revoked[revoked] = true
	}
	deny := m.Revoked
	if mode == sourceChannel {
		// Keep the withdrawals for every subsequent destination check.
		deny = nil
	} else if m.installedOnly || m.Withdrawn(deny) {
		return errors.New("withdrawn release")
	}
	if err = m.Check(Policy{metadataOnly: true, Revoked: deny}); err != nil {
		return err
	}
	if !persist {
		return nil
	}
	if seen.Version == "" || atLeast(m.Version, seen.Version) {
		seen.Version, seen.Digest = m.Version, m.Digest
	}
	seen.Revoked = m.Revoked
	return seen.save(configPath)
}

func (seen *ChannelState) save(configPath string) error {
	path := channelPath(configPath)
	f, err := os.CreateTemp(filepath.Dir(path), ".channel-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	err = json.NewEncoder(f).Encode(seen)
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err != nil || closeErr != nil {
		return errors.New("cannot persist release channel")
	}
	return os.Rename(f.Name(), path)
}
