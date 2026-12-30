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

func checkSpace(dir string, minimum uint64) error {
	available, err := freeBytes(dir)
	if err != nil {
		return errors.New("cannot determine available backup space")
	}
	if available < minimum {
		return fmt.Errorf("backup needs at least %d free bytes, only %d available", minimum, available)
	}
	return nil
}

type Offsite struct {
	KeepLocal  int
	ReceiptKey string
	Directory  string
	Identity   string
}

func (o Offsite) check(source string) (uint64, string, error) {
	if !filepath.IsAbs(o.Directory) {
		return 0, "", errors.New("select an absolute offsite directory")
	}
	dir, err := os.Open(o.Directory)
	if err != nil {
		return 0, "", err
	}
	defer dir.Close()
	info, err := dir.Stat()
	if err != nil || !info.IsDir() {
		return 0, "", errors.New("offsite directory unavailable")
	}
	device, inode, err := fileIdentity(dir)
	if err != nil {
		return 0, "", err
	}
	id := fmt.Sprintf("%x-%x", device, inode)
	if o.Identity != "" && o.Identity != id {
		return 0, "", errors.New("offsite mount or directory changed, verify it before rescheduling")
	}
	local, err := os.Open(source)
	if err != nil {
		return 0, "", err
	}
	defer local.Close()
	origin, _, err := fileIdentity(local)
	if err != nil || device == origin {
		return 0, "", errors.New("offsite copy requires a filesystem separate from the installation and local backup")
	}
	return device, id, nil
}

func (o Offsite) copy(receipt Receipt, configPath string) error {
	device, id, err := o.check(configPath)
	if err != nil {
		return err
	}
	o.Identity = id
	if _, _, err = o.check(receipt.Path); err != nil {
		return err
	}
	// Check the timer's pin before writing any offsite bytes. Keep the
	// validated signer for this copy even if the seed changes mid-transfer.
	key, err := pinnedSigner(configPath, o.ReceiptKey)
	if err != nil {
		return err
	}
	destination := o.Directory
	src, err := os.Open(receipt.Path)
	if err != nil {
		return err
	}
	defer src.Close()
	info, err := src.Stat()
	if err != nil {
		return err
	}
	if err = checkSpace(destination, uint64(info.Size())); err != nil {
		return err
	}
	temp, err := os.CreateTemp(destination, ".kaede-copy-*")
	if err != nil {
		return err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	// Check the actual file handle as the directory could have been unmounted
	// between validation and creation. Do not stream any bytes on mismatch.
	if actual, _, e := fileIdentity(temp); e != nil || actual != device {
		return errors.New("offsite filesystem changed during copy")
	}
	if _, _, err = o.check(configPath); err != nil {
		return err
	}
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
	tempInfo, err := temp.Stat()
	if err != nil {
		return err
	}
	if err = temp.Close(); err != nil {
		return err
	}
	if _, _, err = o.check(configPath); err != nil {
		return err
	}
	final := filepath.Join(destination, filepath.Base(receipt.Path))
	if err = os.Link(temp.Name(), final); err != nil {
		return err
	}
	published, err := os.Lstat(final)
	if err != nil || !os.SameFile(tempInfo, published) {
		return errors.New("cannot confirm published offsite copy")
	}
	if _, _, err = o.check(configPath); err != nil {
		return err
	}
	return signCopy(final, receipt.SHA256, o.ReceiptKey, key)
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

func Schedule(ctx context.Context, path, at string, offsite Offsite, cluster string) (string, error) {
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
	if offsite.KeepLocal > 0 {
		args = append(args, fmt.Sprintf("--keep-local=%d", offsite.KeepLocal))
	}
	if offsite.Directory != "" {
		_, id, err := offsite.check(path)
		if err != nil {
			return "", err
		}
		args = append(args, "--offsite-dir", offsite.Directory, "--offsite-id", id, "--receipt-key", offsite.ReceiptKey)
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
