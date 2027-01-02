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
	"io"
	"os"
	"path/filepath"
	"slices"
	"sort"

	"filippo.io/age"
)

type SecretChange struct {
	Key         string   `json:"key"`
	Roles       []string `json:"affected_roles"`
	Maintenance bool     `json:"maintenance"`
}

func (s *Snapshot) PrepareSecret(key, file string, rotate bool) (*Snapshot, SecretChange, error) {
	var change SecretChange
	if key == "external-broker" && rotate {
		return s.rotateBroker(file)
	}
	if key == "media-s3" && rotate {
		return s.rotateS3(file)
	}
	if slices.Contains(s3Keys, key) {
		if s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "s3" {
			return nil, change, errors.New("rotate external storage credentials together with secrets rotate media-s3")
		}
		return nil, change, errors.New("replace bundled Garage credentials on an isolated destination with restore --rotate-bundled-credentials")
	}
	switch key {
	case "POSTGRES_PASSWORD", "DRAGONFLY_PASSWORD", "KAEDE_DRAGONFLY_URL", "KAEDE_DATABASE_URL", "GARAGE_RPC_SECRET", "GARAGE_ADMIN_TOKEN":
		return nil, change, errors.New("replace bundled credentials on an isolated destination with restore --rotate-bundled-credentials. For external HA brokers use secrets rotate external-broker")
	case "KAEDE_SAFETY_EVIDENCE_KEY":
		return nil, change, errors.New("rotate preserved evidence on an isolated destination with restore --rotate-evidence-key")
	case "KAEDE_SECRET_KEY":
		return nil, change, errors.New("rotate stored application secrets on an isolated destination with restore --rotate-application-key")
	case "GRAFANA_ADMIN_PASSWORD":
		return nil, change, errors.New("changing the initial password cannot reset an existing Grafana account")
	}
	old := s.Secrets[s.Config.Credentials[key]]
	if rotate && old == "" {
		return nil, change, errors.New("credential is absent, use secrets generate or config credential")
	}
	if !rotate && old != "" {
		return nil, change, errors.New("credential exists, use secrets rotate")
	}
	draft, err := s.Copy()
	if err != nil {
		return nil, change, err
	}
	var extra []string
	switch key {
	case adminToken, affiliate, relayFCM, relayAPNS, "KAEDE_PUSH_FCM_SERVICE_ACCOUNT_B64":
		if !rotate || file == "" {
			return nil, change, errors.New("use rotate with a private replacement file")
		}
		if err = draft.readProviderCredential(key, file); err != nil {
			return nil, change, err
		}
	case "KAEDE_PROXY_SECRET", "KAEDE_EDGE_SECRET", "KAEDE_GATEWAY_SECRET_KEY", "KAEDE_PHOTODNA_SCANNER_TOKEN", "KAEDE_SEARCH_MASTER_KEY", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET":
		if file != "" {
			return nil, change, errors.New("internal credentials use generated randomness")
		}
		if !rotate && (key == "KAEDE_GATEWAY_SECRET_KEY" || key == "KAEDE_PROXY_SECRET" || key == "KAEDE_EDGE_SECRET") {
			return nil, change, errors.New("recover missing installation keys from backup")
		}
		var buf [32]byte
		if _, err = rand.Read(buf[:]); err != nil {
			return nil, change, err
		}
		value := base64.RawURLEncoding.EncodeToString(buf[:])
		if err = draft.SetSecret(key, value); err != nil {
			return nil, change, err
		}
		switch key {
		case "KAEDE_EDGE_SECRET":
			extra = []string{"public edge", "caddy"}
		case "KAEDE_PROXY_SECRET":
			extra = []string{"caddy"}
		case "KAEDE_SEARCH_MASTER_KEY":
			extra = []string{"meilisearch"}
		case "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET":
			extra = []string{"livekit"}
		}
		change.Maintenance = rotate
	default:
		if file == "" || !rotate {
			return nil, change, errors.New("use a replacement integration credential from --file")
		}
		if err = draft.SupplyCredential(key, file); err != nil {
			return nil, change, err
		}
	}
	if draft.Secrets[draft.Config.Credentials[key]] == old {
		return nil, change, errors.New("replacement is unchanged")
	}
	if err = draft.ValidateFeatures(); err != nil {
		return nil, change, err
	}
	change.Key = key
	change.Roles = append(ChangedServices(s, draft), extra...)
	sort.Strings(change.Roles)
	change.Roles = slices.Compact(change.Roles)
	return draft, change, nil
}

var rootKeys = []string{"KAEDE_SECRET_KEY", "KAEDE_GATEWAY_SECRET_KEY", "KAEDE_SAFETY_EVIDENCE_KEY"}

type rootMaterial struct {
	Version     int               `json:"version"`
	Domain      string            `json:"domain"`
	Revision    string            `json:"revision"`
	Credentials map[string]string `json:"credentials"`
}

// ExportRoot writes a new age ciphertext using the already saved public
// recipient. It never accepts an arbitrary destination recipient on the CLI.
func (s *Snapshot) ExportRoot(dest string) (string, error) {
	if s.Modified() || s.Revision == "" {
		return "", errors.New("export requires a saved configuration revision")
	}
	recipient, err := age.ParseX25519Recipient(s.Config.BackupRecipient)
	if err != nil {
		return "", errors.New("configure a public backup recipient before exporting")
	}
	material := rootMaterial{Version: 1, Domain: s.Config.Domain, Revision: s.Revision, Credentials: map[string]string{}}
	for _, key := range rootKeys {
		value := s.Secrets[s.Config.Credentials[key]]
		if value == "" {
			return "", fmt.Errorf("recover missing %s before exporting", key)
		}
		material.Credentials[key] = value
	}
	f, err := CreatePrivate(dest)
	if err != nil {
		return "", errors.New("provide a new private destination for the encrypted recovery keys")
	}
	complete := false
	defer func() {
		if !complete {
			f.Close()
			os.Remove(dest)
		}
	}()
	digest := sha256.New()
	enc, err := age.Encrypt(io.MultiWriter(f, digest), recipient)
	if err != nil {
		return "", err
	}
	if err = json.NewEncoder(enc).Encode(material); err != nil {
		return "", err
	}
	if err = enc.Close(); err != nil {
		return "", err
	}
	if err = f.Sync(); err != nil {
		return "", err
	}
	if err = f.Close(); err != nil {
		return "", err
	}
	complete = true
	return fmt.Sprintf("%x", digest.Sum(nil)), nil
}

type rootRecovery struct {
	rootMaterial
	missing []string
}

// RecoverRoot verifies the entire current revision before creating any missing
// root file. The trusted digest authenticates the export independently of age,
// since anyone who knows the public recipient can encrypt a replacement.
func RecoverRoot(path, archive, identity, digest string, apply bool) ([]string, error) {
	ciphertext, err := private(archive)
	if err != nil || fmt.Sprintf("%x", sha256.Sum256(ciphertext)) != digest {
		return nil, errors.New("root export is unavailable or differs from the trusted digest")
	}
	raw, err := private(identity)
	if err != nil {
		return nil, errors.New("provide the matching private recovery identity")
	}
	keys, err := age.ParseIdentities(bytes.NewReader(raw))
	if err != nil {
		return nil, errors.New("invalid offline identity")
	}
	reader, err := age.Decrypt(bytes.NewReader(ciphertext), keys...)
	if err != nil {
		return nil, errors.New("cannot decrypt root export")
	}
	plain, err := io.ReadAll(io.LimitReader(reader, 65537))
	var recovery rootRecovery
	if err != nil || len(plain) > 65536 || json.Unmarshal(plain, &recovery.rootMaterial) != nil || recovery.Version != 1 || len(recovery.Credentials) != len(rootKeys) {
		return nil, errors.New("invalid encrypted root material")
	}
	unlock, err := lockInstallation(path)
	if err != nil {
		return nil, err
	}
	defer unlock()
	root := filepath.Join(filepath.Dir(path), ".kaede")
	current, err := private(filepath.Join(root, "state", "current"))
	if err != nil || string(current) != recovery.Revision {
		return nil, errors.New("root export is for a different revision")
	}
	// The final marker removal can be interrupted after publication. A
	// preview must not clean it up or finish an unrelated pending edit.
	pending, err := private(filepath.Join(root, "state", "pending"))
	if !os.IsNotExist(err) && (err != nil || !bytes.Equal(pending, current)) {
		return nil, errors.New("resolve the interrupted edit before root recovery")
	}
	s, err := readWithRecovery(root, path, current, &recovery)
	if err != nil {
		return nil, err
	}
	if s.Modified() || s.Config.Domain != recovery.Domain || !slices.ContainsFunc(keys, func(key age.Identity) bool {
		id, ok := key.(*age.X25519Identity)
		return ok && id.Recipient().String() == s.Config.BackupRecipient
	}) {
		return nil, errors.New("root recovery requires the unchanged settings and saved recipient")
	}
	for _, key := range rootKeys {
		value := recovery.Credentials[key]
		if value == "" || s.Secrets[s.Config.Credentials[key]] != value {
			return nil, errors.New("root export conflicts with existing credentials")
		}
	}
	sort.Strings(recovery.missing)
	if apply {
		for _, key := range recovery.missing {
			dest := filepath.Join(root, "revisions", s.Revision, "secrets", s.Config.Credentials[key])
			if err = writeMissingRoot(dest, recovery.Credentials[key]); err != nil {
				return nil, errors.New("root file creation failed, check the offline copy before retrying")
			}
		}
		if _, err = openLocked(path); err != nil {
			return nil, err
		}
	}
	return recovery.missing, nil
}

func writeMissingRoot(path, value string) error {
	f, err := CreatePrivate(path)
	if err != nil {
		return err
	}
	if _, err = f.WriteString(value); err == nil {
		err = f.Sync()
	}
	if err = errors.Join(err, f.Close()); err != nil {
		os.Remove(path)
	}
	return err
}

// ReplaceEvidenceKey prepares only the unsaved copy read from an archive.
// Return the previous key for the isolated transfer process, never for logs.
func (s *Snapshot) ReplaceEvidenceKey() (string, error) {
	const key = "KAEDE_SAFETY_EVIDENCE_KEY"
	previous := credential(s, key)
	if s.Revision != "" || s.original != ([32]byte{}) || len(previous) != 64 {
		return "", errors.New("evidence key replacement requires an isolated recovery snapshot")
	}
	if _, err := hex.DecodeString(previous); err != nil {
		return "", errors.New("invalid recovery evidence key")
	}
	value, err := random(32)
	if err != nil {
		return "", err
	}
	if err = s.SetSecret(key, value); err != nil {
		return "", err
	}
	return previous, nil
}

// ReplaceApplicationKey only changes the unsaved copy read from an archive.
// Pass the old key to the destination re-encryption process over stdin.
func (s *Snapshot) ReplaceApplicationKey() (string, error) {
	const key = "KAEDE_SECRET_KEY"
	previous := credential(s, key)
	if s.Revision != "" || s.original != ([32]byte{}) {
		return "", errors.New("application key replacement requires an isolated recovery snapshot")
	}
	encoding := base64.RawURLEncoding
	if len(previous) == 44 {
		encoding = base64.URLEncoding
	}
	if decoded, err := encoding.DecodeString(previous); err != nil || len(decoded) != 32 || len(previous) != encoding.EncodedLen(32) {
		return "", errors.New("invalid recovery application key")
	}
	var raw [32]byte
	if _, err := rand.Read(raw[:]); err != nil {
		return "", err
	}
	if err := s.SetSecret(key, base64.RawURLEncoding.EncodeToString(raw[:])); err != nil {
		return "", err
	}
	return previous, nil
}
