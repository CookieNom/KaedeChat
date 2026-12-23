//go:build !windows

package config

import (
	"errors"
	"io"
	"os"
)

func check(path string, dir bool) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if (dir && (!info.IsDir() || info.Mode().Perm() != 0700)) || (!dir && (!info.Mode().IsRegular() || info.Mode().Perm() != 0600)) || !owned(info) {
		return errors.New("unsafe installation file ownership, permissions or link")
	}
	return nil
}
func private(path string) ([]byte, error) {
	if err := check(path, false); err != nil {
		return nil, err
	}
	f, err := openPrivate(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm() != 0600 || !owned(info) {
		return nil, errors.New("unsafe installation file handle")
	}
	return io.ReadAll(f)
}

func privateDir(path string) error           { return os.Mkdir(path, 0700) }
func stageFile(dir string) (*os.File, error) { return os.CreateTemp(dir, ".staging-*") }

// CreatePrivate creates a new operator-only file without replacing a file.
func CreatePrivate(path string) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return nil, err
	}
	if err = check(path, false); err != nil {
		f.Close()
		os.Remove(path)
		return nil, err
	}
	return f, nil
}
