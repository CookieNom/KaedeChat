package backup

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

const k3sServer = "/var/lib/rancher/k3s/server"

type K3sReceipt struct {
	Path      string `json:"archive"`
	SHA256    string `json:"sha256"`
	Datastore string `json:"datastore"`
}

// Snapshot only the default managed K3s layout. Never discover credentials
// through a kubeconfig, the operator's environment or an SSH agent.
func BackupK3s(ctx context.Context, path, recipient string) (K3sReceipt, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
	defer cancel()
	return backupServer(ctx, k3sServer, path, recipient)
}

func backupServer(ctx context.Context, server, path, recipient string) (K3sReceipt, error) {
	var result K3sReceipt
	key, err := age.ParseX25519Recipient(recipient)
	if err != nil {
		return result, errors.New("provide the offline age recipient")
	}
	if !filepath.IsAbs(path) || filepath.Ext(path) != ".age" {
		return result, errors.New("select a new absolute .age path on the offsite mount")
	}
	if _, err = os.Lstat(path); !os.IsNotExist(err) {
		return result, errors.New("select an unused archive path")
	}
	db := filepath.Join(server, "db")
	off := Offsite{Directory: filepath.Dir(path)}
	device, id, err := off.check(db)
	if err != nil {
		return result, err
	}
	off.Identity = id
	tokenPath := filepath.Join(server, "token")
	token, err := config.ReadPrivate(tokenPath)
	if err != nil || !bytes.HasPrefix(token, []byte("K10")) || len(token) > 4096 {
		return result, errors.New("cannot read the private K3s server token")
	}
	stage, err := os.MkdirTemp(server, ".kaede-snapshot-")
	if err != nil {
		return result, err
	}
	defer os.RemoveAll(stage)
	source, kind, err := snapshotServer(ctx, db, stage)
	if err != nil {
		return result, err
	}
	file, err := os.CreateTemp(off.Directory, ".kaede-control-*")
	if err != nil {
		return result, err
	}
	defer os.Remove(file.Name())
	defer file.Close()
	if actual, _, e := fileIdentity(file); e != nil || actual != device {
		return result, errors.New("offsite filesystem changed")
	}
	hash := sha256.New()
	if err = sealServer(io.MultiWriter(file, hash), key, token, source, kind); err != nil {
		return result, err
	}
	if after, e := config.ReadPrivate(tokenPath); e != nil || !bytes.Equal(after, token) {
		return result, errors.New("K3s server token changed during snapshot")
	}
	if err = file.Sync(); err != nil {
		return result, err
	}
	if err = file.Close(); err != nil {
		return result, err
	}
	info, digest, err := regularDigest(file.Name())
	if err != nil || digest != hex.EncodeToString(hash.Sum(nil)) {
		return result, errors.New("cannot verify offsite snapshot")
	}
	if _, _, err = off.check(db); err != nil {
		return result, err
	}
	if err = os.Link(file.Name(), path); err != nil {
		return result, err
	}
	published, err := os.Lstat(path)
	if err != nil || !os.SameFile(info, published) {
		return result, errors.New("cannot confirm published control plane backup")
	}
	if _, _, err = off.check(db); err != nil {
		return result, err
	}
	return K3sReceipt{path, digest, kind}, nil
}

func snapshotServer(ctx context.Context, db, stage string) (string, string, error) {
	sqlite := filepath.Join(db, "state.db")
	sql, sqlErr := os.Lstat(sqlite)
	etcd, etcdErr := os.Lstat(filepath.Join(db, "etcd", "member"))
	switch {
	case sqlErr == nil && sql.Mode().IsRegular() && os.IsNotExist(etcdErr):
		cmd := exec.CommandContext(ctx, "/usr/bin/sqlite3", "-init", "/dev/null", "-readonly", sqlite, ".timeout 10000", ".backup state.db")
		cmd.Dir = stage
		if cmd.Run() != nil {
			return "", "", errors.New("SQLite backup failed, check /usr/bin/sqlite3 and disk space")
		}
		snapshot := filepath.Join(stage, "state.db")
		out, err := exec.CommandContext(ctx, "/usr/bin/sqlite3", "-init", "/dev/null", "-readonly", snapshot, "PRAGMA quick_check; SELECT EXISTS(SELECT 1 FROM kine);").Output()
		if err != nil || string(out) != "ok\n1\n" {
			return "", "", errors.New("invalid SQLite snapshot")
		}
		return snapshot, "sqlite", nil
	case etcdErr == nil && etcd.IsDir() && os.IsNotExist(sqlErr):
		cmd := exec.CommandContext(ctx, "/usr/local/bin/k3s", "etcd-snapshot", "save", "--name", "kaede", "--dir", stage, "--s3=false", "--snapshot-compress=false")
		cmd.Env = []string{"PATH=/usr/local/bin:/usr/bin:/bin"}
		if cmd.Run() != nil {
			return "", "", errors.New("local K3s etcd snapshot failed")
		}
		files, err := os.ReadDir(stage)
		if err != nil || len(files) != 1 || !files[0].Type().IsRegular() || !strings.HasPrefix(files[0].Name(), "kaede-") {
			return "", "", errors.New("missing or ambiguous K3s etcd snapshot")
		}
		return filepath.Join(stage, files[0].Name()), "etcd", nil
	default:
		return "", "", errors.New("expected exactly one managed SQLite or embedded etcd datastore")
	}
}

func sealServer(dst io.Writer, key age.Recipient, token []byte, source, kind string) error {
	f, err := os.Open(source)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
		return errors.New("empty or invalid control plane snapshot")
	}
	encrypted, err := age.Encrypt(dst, key)
	if err != nil {
		return err
	}
	archive := tar.NewWriter(encrypted)
	if err = entry(archive, "token", token); err != nil {
		return err
	}
	if err = archive.WriteHeader(&tar.Header{Name: kind, Size: info.Size(), Typeflag: tar.TypeReg, Mode: 0600}); err != nil {
		return err
	}
	if _, err = io.Copy(archive, f); err != nil {
		return err
	}
	if err = archive.Close(); err != nil {
		return err
	}
	return encrypted.Close()
}

// UnpackK3s creates private staging files only. Activation requires a fenced,
// clean host and the matching K3s version and configuration.
func UnpackK3s(path, identity, expected, destination string) (string, error) {
	if len(expected) != 64 || !filepath.IsAbs(destination) {
		return "", errors.New("provide an independent SHA-256 receipt and new absolute destination")
	}
	// Check provenance before writing plaintext, then hash the stream again
	// during extraction in case the mounted archive changes under us.
	if _, digest, err := regularDigest(path); err != nil || digest != expected {
		return "", errors.New("control plane archive does not match the trusted receipt")
	}
	raw, err := config.ReadPrivate(identity)
	if err != nil {
		return "", errors.New("cannot read offline identity")
	}
	keys, err := age.ParseIdentities(bytes.NewReader(raw))
	if err != nil {
		return "", errors.New("invalid offline identity")
	}
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	hash := sha256.New()
	plain, err := age.Decrypt(io.TeeReader(f, hash), keys...)
	if err != nil {
		return "", errors.New("cannot decrypt control plane backup")
	}
	if err = os.Mkdir(destination, 0700); err != nil {
		return "", err
	}
	complete := false
	defer func() {
		if !complete {
			os.RemoveAll(destination)
		}
	}()
	archive := tar.NewReader(plain)
	var kind string
	for i := 0; i < 2; i++ {
		header, err := archive.Next()
		if err != nil || header.Typeflag != tar.TypeReg || header.Size <= 0 {
			return "", invalid
		}
		name := "token"
		if i == 0 {
			if header.Name != "token" || header.Size > 4096 {
				return "", invalid
			}
		} else {
			kind = header.Name
			switch kind {
			case "sqlite":
				name = "state.db"
			case "etcd":
				name = "snapshot"
			default:
				return "", invalid
			}
		}
		out, err := config.CreatePrivate(filepath.Join(destination, name))
		if err != nil {
			return "", err
		}
		_, err = io.Copy(out, archive)
		if err == nil {
			err = out.Sync()
		}
		if closeErr := out.Close(); err != nil || closeErr != nil {
			return "", invalid
		}
	}
	if _, err = archive.Next(); err != io.EOF {
		return "", invalid
	}
	if n, e := io.Copy(io.Discard, plain); e != nil || n != 0 || hex.EncodeToString(hash.Sum(nil)) != expected {
		return "", invalid
	}
	complete = true
	return kind, nil
}
