package backup

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

func Copy(receipt Receipt, destination string) error {
	src, err := os.Open(receipt.Path)
	if err != nil {
		return err
	}
	defer src.Close()
	temp, err := os.CreateTemp(destination, ".kaede-copy-*")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	if _, err = io.Copy(temp, src); err != nil {
		return err
	}
	if err = temp.Sync(); err != nil {
		return err
	}
	if _, err = temp.Seek(0, 0); err != nil {
		return err
	}
	hash := sha256.New()
	if _, err = io.Copy(hash, temp); err != nil || hex.EncodeToString(hash.Sum(nil)) != receipt.SHA256 {
		return errors.New("backup retention checksum mismatch")
	}
	if err = temp.Close(); err != nil {
		return err
	}
	return os.Link(temp.Name(), filepath.Join(destination, filepath.Base(receipt.Path)))
}

type Entry struct {
	Name     string    `json:"name"`
	Modified time.Time `json:"modified"`
	Size     int64     `json:"bytes"`
}

func List(dir string) ([]Entry, error) {
	items := []Entry{}
	files, err := os.ReadDir(dir)
	if os.IsNotExist(err) {
		return items, nil
	}
	if err != nil {
		return nil, err
	}
	for _, f := range files {
		if !f.Type().IsRegular() || !strings.HasSuffix(f.Name(), ".age") {
			continue
		}
		info, err := f.Info()
		if err != nil {
			return nil, err
		}
		items = append(items, Entry{f.Name(), info.ModTime(), info.Size()})
	}
	return items, nil
}

func Schedule(ctx context.Context, path, at, offsite, cluster string) (string, error) {
	if runtime.GOOS != "linux" {
		return "", errors.New("daily user timers require Linux systemd")
	}
	clock, err := time.Parse("15:04", at)
	if err != nil || clock.Format("15:04") != at {
		return "", errors.New("specify daily maintenance time as HH:MM")
	}
	bin, err := os.Executable()
	if err != nil {
		return "", err
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(home, ".config", "systemd", "user")
	if err = os.MkdirAll(dir, 0700); err != nil {
		return "", err
	}
	name := fmt.Sprintf("kaede-backup-%x", sha256.Sum256([]byte(path)))[:29]
	args := []string{bin, "--config", path, "backup", "create", "--maintenance", "--yes", "--non-interactive"}
	if cluster != "" {
		abs, err := filepath.Abs(cluster)
		if err != nil {
			return "", err
		}
		args = append(args, "--cluster", abs)
	}
	if offsite != "" {
		info, err := os.Stat(offsite)
		if err != nil || !info.IsDir() || !filepath.IsAbs(offsite) {
			return "", errors.New("select a mounted absolute offsite directory")
		}
		args = append(args, "--offsite-dir", offsite)
	}
	for i, s := range args {
		if strings.ContainsAny(s, "\r\n\x00") {
			return "", errors.New("unsafe timer path")
		}
		args[i] = fmt.Sprintf("%q", strings.NewReplacer("%", "%%", "$", "$$").Replace(s))
	}
	service := "[Unit]\nDescription=Kaede encrypted maintenance backup\n[Service]\nType=oneshot\nUMask=0077\nExecStart=" + strings.Join(args, " ") + "\n"
	// Never catch up a missed maintenance window during an active day.
	timer := "[Unit]\nDescription=Daily Kaede maintenance interruption\n[Timer]\nOnCalendar=*-*-* " + at + ":00\nPersistent=false\n[Install]\nWantedBy=timers.target\n"
	for _, unit := range []struct{ suffix, data string }{{".service", service}, {".timer", timer}} {
		path := filepath.Join(dir, name+unit.suffix)
		f, e := os.CreateTemp(dir, ".kaede-backup-*")
		if e != nil {
			return "", e
		}
		defer os.Remove(f.Name())
		_, e = f.WriteString(unit.data)
		closeErr := f.Close()
		if e != nil || closeErr != nil || os.Rename(f.Name(), path) != nil {
			return "", errors.New("cannot install backup schedule")
		}
	}
	for _, args := range [][]string{{"--user", "daemon-reload"}, {"--user", "enable", "--now", name + ".timer"}} {
		if err = exec.CommandContext(ctx, "systemctl", args...).Run(); err != nil {
			return "", errors.New("cannot activate user backup timer, check systemd and user lingering")
		}
	}
	return name + ".timer", nil
}
