package config

import (
	"os"
	"path/filepath"
	"testing"
)

func TestWindowsPermissions(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "key")
	file, err := CreatePrivate(path)
	if err != nil {
		t.Fatal(err)
	}
	if err = file.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err = ReadPrivate(path); err != nil {
		t.Fatal(err)
	}
	if _, err = CreatePrivate(path); err == nil {
		t.Fatal("overwrote a protected key")
	}
	other := filepath.Join(dir, "inherited")
	if err = os.WriteFile(other, []byte("test"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err = ReadPrivate(other); err == nil {
		t.Fatal("accepted default inherited ACL")
	}
	unlock, err := lock(filepath.Join(dir, "operation.lock"))
	if err != nil {
		t.Fatal(err)
	}
	if second, err := lock(filepath.Join(dir, "operation.lock")); err == nil {
		second()
		t.Fatal("concurrent acquisition")
	}
	unlock()
	release, err := lock(filepath.Join(dir, "operation.lock"))
	if err != nil {
		t.Fatal(err)
	}
	release()
}
