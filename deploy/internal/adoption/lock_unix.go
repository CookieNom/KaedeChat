//go:build unix

package adoption

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

func withLegacyLocks(root string, fn func() error) error {
	for _, name := range []string{".kaede-setup.lock", ".kaede-auto-update.lock", ".kaede-kubernetes.lock"} {
		f, err := os.OpenFile(filepath.Join(root, name), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
		if err != nil {
			return err
		}
		defer f.Close()
		info, err := f.Stat()
		if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0022 != 0 {
			return errors.New("unsafe legacy deployment lock")
		}
		st, ok := info.Sys().(*syscall.Stat_t)
		if !ok || st.Nlink != 1 || st.Uid != uint32(os.Geteuid()) {
			return errors.New("unsafe legacy lock owner")
		}
		if syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
			return errors.New("legacy deployment or update still active")
		}
	}
	return fn()
}
