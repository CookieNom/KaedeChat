package backup

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

const archiveClock = "20060102T150405.000000000Z"

func ArchiveName(now time.Time, rotate bool) string {
	name := now.UTC().Format(archiveClock) + ".age"
	if rotate {
		return "rotating-" + name
	}
	return name
}

func rotatingName(name string) bool {
	when, err := time.Parse(archiveClock, strings.TrimSuffix(strings.TrimPrefix(name, "rotating-"), ".age"))
	return err == nil && ArchiveName(when, true) == name
}

// Only opt-in, successfully signed copies are eligible. A move archive,
// a manual backup or an archive from a different signing key is preserved.
func (o Offsite) rotateLocal(path string) error {
	dir := filepath.Dir(path)
	current := filepath.Base(path)
	if o.KeepLocal < 1 || !rotatingName(current) {
		return errors.New("invalid local rotation request")
	}
	_, id, err := o.check(path)
	if err != nil {
		return err
	}
	o.Identity = id
	entries, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	// ReadDir returns time-sortable filenames. Never retire the current
	// capture or one dated later, even after a clock correction.
	var eligible []string
	for _, entry := range entries {
		name := entry.Name()
		if name <= current && rotatingName(name) && entry.Type().IsRegular() {
			eligible = append(eligible, name)
		}
	}
	if len(eligible) <= o.KeepLocal {
		return nil
	}
	if eligible[len(eligible)-1] != current {
		return errors.New("current archive unavailable during retention")
	}
	slices.Reverse(eligible)
	// Validate every pair before unlinking anything. A partial previous
	// copy, changed mount, or tampered archive requires operator review.
	files := make([]os.FileInfo, len(eligible))
	for i, name := range eligible {
		local := filepath.Join(dir, name)
		remote := filepath.Join(o.Directory, name)
		if _, _, err = o.check(local); err != nil {
			return err
		}
		var digest, copyDigest string
		files[i], digest, err = regularDigest(local)
		if err != nil {
			return err
		}
		_, copyDigest, err = regularDigest(remote)
		if err != nil || copyDigest != digest || verifySignature(remote, digest, o.ReceiptKey) != nil {
			return errors.New("cannot verify signed copy for local retention")
		}
	}
	for i := o.KeepLocal; i < len(eligible); i++ {
		local := filepath.Join(dir, eligible[i])
		if _, _, err = o.check(local); err != nil {
			return err
		}
		now, e := os.Lstat(local)
		if e != nil || !os.SameFile(files[i], now) || files[i].Size() != now.Size() || !files[i].ModTime().Equal(now.ModTime()) {
			return errors.New("archive changed during retention")
		}
		if err = os.Remove(local); err != nil {
			return err
		}
	}
	return nil
}

func regularDigest(path string) (os.FileInfo, string, error) {
	info, err := os.Lstat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil, "", errors.New("expected a regular recovery archive")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, "", err
	}
	defer f.Close()
	actual, err := f.Stat()
	if err != nil || !os.SameFile(info, actual) {
		return nil, "", errors.New("recovery archive changed")
	}
	h := sha256.New()
	n, err := io.Copy(h, f)
	if err != nil || n != info.Size() {
		return nil, "", errors.New("cannot read recovery archive")
	}
	return info, hex.EncodeToString(h.Sum(nil)), nil
}
