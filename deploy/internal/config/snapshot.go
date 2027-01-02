package config

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"unicode/utf8"

	"github.com/CookieNom/KaedeChat/deploy/internal/catalog"
	"go.yaml.in/yaml/v3"
)

type Snapshot struct {
	Config                     *Config
	Secrets, Quarantine        map[string]string
	Revision                   string
	original                   [32]byte
	unsavedFile                bool
	garageAccess, garageSecret string
}

func random(n int) (string, error) {
	b := make([]byte, n)
	_, err := rand.Read(b)
	return hex.EncodeToString(b), err
}
func New(profile, domain string) (*Snapshot, error) {
	values := map[string]string{
		"KAEDE_EMAIL_BACKEND":      "disabled",
		"KAEDE_PUSH_RELAY_ENABLED": "false",
		"KAEDE_DOMAIN":             domain, "KAEDE_APP_URL": "https://" + domain,
		"KAEDE_ENVIRONMENT": "production", "KAEDE_MEDIA_STORAGE_BACKEND": "garage",
		"KAEDE_MEDIA_S3_REGION": "kaede", "KAEDE_MEDIA_S3_ENDPOINT": "http://garage:3900", "KAEDE_MEDIA_S3_ADDRESSING_STYLE": "path", "KAEDE_MEDIA_S3_CREATE_BUCKETS": "true", "KAEDE_MEDIA_PUBLIC_BASE_URL": "https://media." + domain,
	}
	// Only new Production installations opt into smaller per-process pools.
	// Existing installations retain their previous SQLAlchemy defaults.
	if profile == "production" {
		values["KAEDE_API_DB_POOL_SIZE"] = "3"
		values["KAEDE_API_DB_MAX_OVERFLOW"] = "2"
		values["KAEDE_GATEWAY_DB_POOL_SIZE"] = "3"
		values["KAEDE_GATEWAY_DB_MAX_OVERFLOW"] = "1"
	}
	if profile == "development" {
		values["KAEDE_ENVIRONMENT"] = "development"
	}
	for _, key := range []string{"KAEDE_SECRET_KEY", "KAEDE_GATEWAY_SECRET_KEY"} {
		var raw [32]byte
		if _, err := rand.Read(raw[:]); err != nil {
			return nil, err
		}
		values[key] = base64.RawURLEncoding.EncodeToString(raw[:])
	}
	for _, key := range strings.Fields("KAEDE_SAFETY_EVIDENCE_KEY KAEDE_EDGE_SECRET KAEDE_PROXY_SECRET POSTGRES_PASSWORD DRAGONFLY_PASSWORD GARAGE_RPC_SECRET GARAGE_ADMIN_TOKEN KAEDE_MEDIA_S3_SECRET_KEY") {
		v, err := random(32)
		if err != nil {
			return nil, err
		}
		values[key] = v
	}
	access, err := random(16)
	if err != nil {
		return nil, err
	}
	values["KAEDE_MEDIA_S3_ACCESS_KEY"] = "GK" + access
	values["KAEDE_DATABASE_URL"] = "postgresql+asyncpg://kaede:" + values["POSTGRES_PASSWORD"] + "@postgres:5432/kaede"
	values["KAEDE_DRAGONFLY_URL"] = "redis://:" + values["DRAGONFLY_PASSWORD"] + "@dragonfly:6379/0"
	s, err := fromValues(values, profile)
	if err != nil {
		return nil, err
	}
	s.garageAccess, s.garageSecret = values[s3Access], values[s3Secret]
	if profile != "community" {
		return s, err
	}
	// Only initialize new installations. Imports and restores keep even
	// implicit limits to avoid triggering eviction on their next write.
	if err := s.Config.SetFields(map[string]string{
		"federation.history.bulk_import":         "false",
		"federation.replicas.per_guild":          "2GiB",
		"federation.replicas.per_origin":         "5GiB",
		"federation.replicas.total":              "10GiB",
		"federation.remote_media.total":          "5GiB",
		"federation.remote_media.retention_days": "7",
	}); err != nil {
		return nil, err
	}
	return s, nil
}

var variable = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

func ImportLegacy(data []byte, profile string) (*Snapshot, error) {
	values, err := LegacyValues(data)
	if err != nil {
		return nil, err
	}
	return fromValues(values, profile)
}

// LegacyValues retains the exact resolved spellings used to derive legacy
// Secret names, even when the new configuration normalizes a scalar.
func LegacyValues(data []byte) (map[string]string, error) {
	if !utf8.Valid(data) || bytes.ContainsRune(data, 0) {
		return nil, errors.New("expected a UTF-8 environment file")
	}
	values := map[string]string{}
	for i, line := range strings.Split(strings.ReplaceAll(strings.ReplaceAll(string(data), "\r\n", "\n"), "\r", "\n"), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		key, v, ok := strings.Cut(line, "=")
		key = strings.TrimSpace(key)
		if _, exists := values[key]; exists || !ok || !variable.MatchString(key) {
			return nil, fmt.Errorf("line %d: invalid or duplicate assignment", i+1)
		}
		v = strings.TrimSpace(v)
		if len(v) >= 2 && (v[0] == '"' || v[0] == 39) && v[0] == v[len(v)-1] {
			v = v[1 : len(v)-1]
		}
		values[key] = v
	}
	return values, nil
}
func fromValues(values map[string]string, profile string) (*Snapshot, error) {
	doc := &yaml.Node{Kind: yaml.MappingNode, Tag: "!!map"}
	put(doc, "version", &yaml.Node{Kind: yaml.ScalarNode, Tag: "!!int", Value: "1"})
	put(doc, "profile", str(profile))
	s := &Snapshot{Secrets: map[string]string{}, Quarantine: map[string]string{}}
	keys := make([]string, 0, len(values))
	for k := range values {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		path, v := paths[k], values[k]
		n := str(v)
		if path == "" {
			s.Quarantine[k] = v
			continue
		}
		switch fields[path].kind {
		case "secret":
			if v == "" {
				s.Quarantine[k] = v
				continue
			}
			ref := catalog.SecretName(k)
			s.Secrets[ref] = v
			n.Value = ref
		case "integer", "number", "boolean":
			if fields[path].kind == "boolean" {
				switch strings.ToLower(v) {
				case "true", "1", "yes", "on":
					v = "true"
				case "false", "0", "no", "off":
					v = "false"
				}
			}
			val, err := decode([]byte(v))
			// Legacy assignments are literal. YAML must not consume part of
			// the value as a comment or document marker.
			if err != nil || val.Value != v {
				return nil, fmt.Errorf("invalid legacy setting %s", k)
			}
			if _, ok := scalar(val, fields[path].kind); !ok {
				return nil, fmt.Errorf("invalid legacy setting %s", k)
			}
			n = val
		case "size":
			n.Value = v + "B"
		}
		put(doc, path, n)
	}
	data, err := encode(doc)
	if err != nil {
		return nil, err
	}
	s.Config, err = Parse(data)
	if err != nil {
		return nil, err
	}
	return s, nil
}
func (s *Snapshot) SetSecret(key, value string) error {
	if catalog.Fields[key] != "secret" || value == "" || strings.ContainsRune(value, 0) {
		return errors.New("invalid credential")
	}
	ref := s.Config.Credentials[key]
	if ref == "" {
		ref = catalog.SecretName(key)
	}
	for k, v := range s.Config.Credentials {
		if v == ref && k != key {
			return errors.New("credential reference conflict")
		}
	}
	put(s.Config.doc, paths[key], str(ref))
	s.Config.Credentials[key] = ref
	s.Secrets[ref] = value
	return nil
}
func (s *Snapshot) Environment() (map[string]string, error) {
	if err := s.Config.Validate(); err != nil {
		return nil, err
	}
	env := map[string]string{}
	for k, v := range s.Config.Settings {
		env[k] = v
	}
	for k, ref := range s.Config.Credentials {
		value := s.Secrets[ref]
		if value == "" {
			return nil, fmt.Errorf("missing credential for %s", k)
		}
		env[k] = value
	}
	return env, nil
}
func Load(path string) (*Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return Parse(data)
}

func makeDir(path string) error {
	if err := privateDir(path); err != nil && !os.IsExist(err) {
		return err
	}
	return check(path, true)
}

var revision = regexp.MustCompile("^[a-f0-9]{32}$")

func lockInstallation(path string) (func(), error) {
	root := filepath.Join(filepath.Dir(path), ".kaede")
	for _, dir := range []string{root, filepath.Join(root, "state"), filepath.Join(root, "revisions")} {
		if err := check(dir, true); err != nil {
			return nil, err
		}
	}
	return lock(filepath.Join(root, "state", "operation.lock"))
}

func Open(path string) (*Snapshot, error) {
	root := filepath.Join(filepath.Dir(path), ".kaede")
	unlock, err := lockInstallation(path)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err = recoverEdit(root, path); err != nil {
		return nil, err
	}
	return openLocked(path)
}

// The settings file and saved revision pointer require two renames. A marker
// records the fully staged revision before either rename. Finish publication
// only when the working copy matches that revision exactly.
func recoverEdit(root, path string) error {
	marker := filepath.Join(root, "state", "pending")
	next, err := private(marker)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil || !revision.Match(next) {
		return errors.New("invalid pending revision")
	}
	pointer := filepath.Join(root, "state", "current")
	current, err := private(pointer)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	if bytes.Equal(current, next) {
		// Publication committed before cleanup. A missing root key in the
		// current revision must remain recoverable from its offline export.
		return os.Remove(marker)
	}
	base := filepath.Join(root, "revisions", string(next))
	if err = check(base, true); err != nil {
		return err
	}
	staged, err := private(filepath.Join(base, "kaede.yaml"))
	if err != nil {
		return err
	}
	working, err := private(path)
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	if bytes.Equal(staged, working) {
		// Keep the last good pointer and pending marker until all staged
		// credential files and protected migration data can be read.
		if _, err = readRevision(root, "", next); err != nil {
			return err
		}
		if err = atomic(pointer, next); err != nil {
			return err
		}
	}
	return os.Remove(marker)
}

func openLocked(path string) (*Snapshot, error) {
	root := filepath.Join(filepath.Dir(path), ".kaede")
	for _, dir := range []string{root, filepath.Join(root, "state"), filepath.Join(root, "revisions")} {
		if err := check(dir, true); err != nil {
			return nil, err
		}
	}
	current, err := private(filepath.Join(root, "state", "current"))
	if err != nil {
		return nil, err
	}
	return readRevision(root, path, current)
}

// SavedRevision reads the exact settings and secrets used by an installed
// release, independently of the operator's pending edits.
func SavedRevision(path, id string) (*Snapshot, error) {
	root := filepath.Join(filepath.Dir(path), ".kaede")
	for _, dir := range []string{root, filepath.Join(root, "revisions")} {
		if err := check(dir, true); err != nil {
			return nil, err
		}
	}
	return readRevision(root, "", []byte(id))
}

func readRevision(root, path string, current []byte) (*Snapshot, error) {
	return readWithRecovery(root, path, current, nil)
}

func readWithRecovery(root, path string, current []byte, recovery *rootRecovery) (*Snapshot, error) {
	if !revision.Match(current) {
		return nil, errors.New("invalid saved revision")
	}
	base := filepath.Join(root, "revisions", string(current))
	for _, dir := range []string{base, filepath.Join(base, "secrets")} {
		if err := check(dir, true); err != nil {
			return nil, err
		}
	}
	stored, err := private(filepath.Join(base, "kaede.yaml"))
	if err != nil {
		return nil, err
	}
	previous, err := Parse(stored)
	if err != nil {
		return nil, err
	}
	data := stored
	if path != "" {
		data, err = private(path)
		if err != nil {
			return nil, err
		}
	}
	c, err := Parse(data)
	if err != nil {
		return nil, err
	}
	if c.ClusterUID != previous.ClusterUID || (c.ClusterUID != "" && c.Settings["KAEDE_NAMESPACE"] != previous.Settings["KAEDE_NAMESPACE"]) {
		return nil, errors.New("cluster identity changes require a migration")
	}
	if c.Domain != previous.Domain || c.Profile != previous.Profile {
		return nil, errors.New("domain and profile changes require a migration")
	}
	s := &Snapshot{Config: c, Revision: string(current), Secrets: map[string]string{}, original: sha256.Sum256(data), unsavedFile: !bytes.Equal(stored, data)}
	for key, ref := range previous.Credentials {
		if c.Credentials[key] != ref {
			return nil, fmt.Errorf("credential reference changed for %s", key)
		}
		secret, err := private(filepath.Join(base, "secrets", ref))
		if recovery != nil && os.IsNotExist(err) && recovery.Credentials[key] != "" {
			recovery.missing = append(recovery.missing, key)
			secret, err = []byte(recovery.Credentials[key]), nil
		}
		if err != nil || len(secret) == 0 {
			return nil, fmt.Errorf("missing or unsafe credential for %s", key)
		}
		s.Secrets[ref] = string(secret)
	}
	// Base this on the saved backend even when the working YAML was edited.
	if previous.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "garage" {
		s.garageAccess, s.garageSecret = credential(s, s3Access), credential(s, s3Secret)
	}
	q, err := private(filepath.Join(base, "quarantine.json"))
	if err != nil || json.Unmarshal(q, &s.Quarantine) != nil {
		return nil, errors.New("invalid protected migration data")
	}
	if _, err = s.Environment(); err != nil {
		return nil, err
	}
	return s, nil
}

func atomic(path string, data []byte) error {
	if err := check(path, false); err != nil && !os.IsNotExist(err) {
		return err
	}
	f, err := stageFile(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(f.Name(), path)
}

var ErrChanged = errors.New("installation changed, reopen before saving")

func (s *Snapshot) Save(path string) error {
	return s.SaveChecked(path, nil)
}

// SaveChecked runs the editor's deployment checks under the publication lock.
// Import and restore write snapshots for a different, isolated installation.
func (s *Snapshot) SaveChecked(path string, checkEdit func(*Snapshot) error) error {
	return s.save(path, checkEdit, "")
}

// RecoverRevision preserves the live revision only for a fresh installation
// reconstructed from a verified management archive.
func (s *Snapshot) RecoverRevision(path, id string) error {
	if !revision.MatchString(id) || s.Revision != "" || s.original != ([32]byte{}) {
		return errors.New("require an unpublished snapshot and valid installed revision")
	}
	return s.save(path, nil, id)
}

func (s *Snapshot) save(path string, checkEdit func(*Snapshot) error, rev string) error {
	if _, err := s.Environment(); err != nil {
		return err
	}
	data, err := s.Config.YAML()
	if err != nil {
		return err
	}
	if _, err = Parse(data); err != nil {
		return err
	}
	schema, err := Schema()
	if err != nil {
		return err
	}
	root := filepath.Join(filepath.Dir(path), ".kaede")
	if filepath.Base(path) == "kaede.schema.json" {
		return errors.New("configuration path conflicts with editor schema")
	}
	for _, dir := range []string{root, filepath.Join(root, "state"), filepath.Join(root, "revisions")} {
		if err := makeDir(dir); err != nil {
			return err
		}
	}
	unlock, err := lock(filepath.Join(root, "state", "operation.lock"))
	if err != nil {
		return err
	}
	defer unlock()
	if err = recoverEdit(root, path); err != nil {
		return err
	}
	pointer := filepath.Join(root, "state", "current")
	if s.Revision == "" {
		for _, name := range []string{pointer, path} {
			if _, err = os.Lstat(name); !os.IsNotExist(err) {
				return errors.New("installation already exists")
			}
		}
	} else {
		previous, err := openLocked(path)
		if err != nil {
			return err
		}
		if previous.Revision != s.Revision || previous.original != s.original || previous.Config.Domain != s.Config.Domain || previous.Config.Profile != s.Config.Profile || previous.Config.ClusterUID != s.Config.ClusterUID || (s.Config.ClusterUID != "" && previous.Config.Settings["KAEDE_NAMESPACE"] != s.Config.Settings["KAEDE_NAMESPACE"]) {
			return ErrChanged
		}
		saved, err := private(filepath.Join(root, "revisions", s.Revision, "kaede.yaml"))
		if err != nil {
			return err
		}
		if bytes.Equal(data, saved) && equal(previous.Secrets, s.Secrets) && equal(previous.Quarantine, s.Quarantine) {
			// Even a formatting-only edit leaves the deployment byte check
			// unsatisfied until the working file matches the saved revision.
			if previous.unsavedFile {
				if checkEdit != nil {
					if err = checkEdit(s); err != nil {
						return err
					}
				}
				if err = atomic(path, saved); err != nil {
					return err
				}
				s.original = sha256.Sum256(saved)
				s.unsavedFile = false
			}
			return nil
		}
	}
	if checkEdit != nil {
		if err := checkEdit(s); err != nil {
			return err
		}
	}
	if rev == "" {
		rev, err = random(16)
		if err != nil {
			return err
		}
	}
	base := filepath.Join(root, "revisions", rev)
	if err = privateDir(base); err != nil {
		return err
	}
	if err = privateDir(filepath.Join(base, "secrets")); err != nil {
		return err
	}
	for _, ref := range s.Config.Credentials {
		if err = atomic(filepath.Join(base, "secrets", ref), []byte(s.Secrets[ref])); err != nil {
			return err
		}
	}
	q, err := json.Marshal(s.Quarantine)
	if err != nil {
		return err
	}
	if err = atomic(filepath.Join(base, "quarantine.json"), q); err != nil {
		return err
	}
	if err = atomic(filepath.Join(base, "kaede.yaml"), data); err != nil {
		return err
	}
	if err = atomic(filepath.Join(filepath.Dir(path), "kaede.schema.json"), schema); err != nil {
		return err
	}
	if err = publishRevision(root, path, rev, data); err != nil {
		return err
	}
	s.Revision = rev
	s.original = sha256.Sum256(data)
	s.unsavedFile = false
	return nil
}
func equal(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if x, ok := b[k]; !ok || v != x {
			return false
		}
	}
	return true
}

func publishRevision(root, path, rev string, data []byte) error {
	pointer := filepath.Join(root, "state", "current")
	var err error
	marker := filepath.Join(root, "state", "pending")
	if err = atomic(marker, []byte(rev)); err != nil {
		return err
	}
	if err = atomic(path, data); err != nil {
		return err
	}
	if err = atomic(pointer, []byte(rev)); err != nil {
		return err
	}
	if err = os.Remove(marker); err != nil {
		return err
	}
	return nil
}

// DiscardEdits reselects the exact deployed revision without copying secrets
// or deleting revisions. Never cross an interrupted deployment or restore.
func DiscardEdits(path string, dry bool) (*Snapshot, error) {
	var target *Snapshot
	err := WithSnapshot(path, func(current *Snapshot) error {
		pending, err := ReadDeployment(path, true)
		if err != nil {
			return err
		}
		if pending != nil {
			return ErrRecovery
		}
		installed, err := ReadDeployment(path, false)
		if err != nil {
			return err
		}
		if installed == nil {
			return errors.New("no deployed settings to restore")
		}
		target, err = SavedRevision(path, installed.Revision)
		if err != nil {
			return err
		}
		a, b := current.Config, target.Config
		if installed.Profile != b.Profile || a.Profile != b.Profile || a.Domain != b.Domain || a.ClusterUID != b.ClusterUID || (b.ClusterUID != "" && a.Settings["KAEDE_NAMESPACE"] != b.Settings["KAEDE_NAMESPACE"]) {
			return errors.New("deployed installation identity differs from these settings")
		}
		if err = target.ValidateFeatures(); err != nil {
			return err
		}
		if dry || current.Revision == target.Revision {
			return nil
		}
		root := filepath.Join(filepath.Dir(path), ".kaede")
		data, err := private(filepath.Join(root, "revisions", target.Revision, "kaede.yaml"))
		if err != nil || sha256.Sum256(data) != target.original {
			return ErrChanged
		}
		return publishRevision(root, path, target.Revision, data)
	})
	return target, err
}
