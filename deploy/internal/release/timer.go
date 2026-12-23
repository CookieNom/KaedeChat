package release

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

func units(name string, args []string, interval string, jitter time.Duration) (string, string, error) {
	period := map[string]time.Duration{"6h": 6 * time.Hour, "12h": 12 * time.Hour, "1d": 24 * time.Hour, "1w": 7 * 24 * time.Hour}[interval]
	if period == 0 || jitter < 0 || jitter >= period || jitter%time.Second != 0 {
		return "", "", errors.New("use interval 6h, 12h, 1d or 1w and whole-second jitter shorter than the interval")
	}
	quoted := make([]string, len(args))
	for i, s := range args {
		if strings.ContainsAny(s, "\r\n\x00") {
			return "", "", errors.New("unsafe timer argument")
		}
		quoted[i] = fmt.Sprintf("%q", strings.NewReplacer("%", "%%", "$", "$$").Replace(s))
	}
	service := "[Unit]\nDescription=Check signed Kaede server releases\n[Service]\nType=oneshot\nUMask=0077\nExecStart=" + strings.Join(quoted, " ") + "\n"
	timer := fmt.Sprintf("[Unit]\nDescription=Check signed Kaede server releases\n[Timer]\nOnActiveSec=5min\nOnUnitInactiveSec=%ds\nRandomizedDelaySec=%ds\nUnit=%s.service\n[Install]\nWantedBy=timers.target\n", int(period/time.Second), int(jitter/time.Second), name)
	return service, timer, nil
}

func Schedule(ctx context.Context, path string, args []string, interval string, jitter time.Duration, disable bool) (string, error) {
	if runtime.GOOS != "linux" {
		return "", errors.New("user timers require Linux systemd")
	}
	name := "kaede-updates-" + hash([]byte(path))[:16]
	unit := name + ".timer"
	run := func(args ...string) error {
		if err := exec.CommandContext(ctx, "systemctl", append([]string{"--user"}, args...)...).Run(); err != nil {
			return errors.New("check the systemd user session and timer status")
		}
		return nil
	}
	if disable {
		return unit, run("disable", "--now", unit)
	}
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	service, timer, err := units(name, append([]string{exe, "--config", path, "--yes", "--non-interactive", "updates", "check"}, args...), interval, jitter)
	if err != nil {
		return "", err
	}
	dir := filepath.Join(home, ".config", "systemd", "user")
	if err = os.MkdirAll(dir, 0700); err != nil {
		return "", err
	}
	for _, part := range []struct{ ext, content string }{{".service", service}, {".timer", timer}} {
		f, err := os.CreateTemp(dir, ".updates-*")
		if err != nil {
			return "", err
		}
		defer os.Remove(f.Name())
		_, err = f.WriteString(part.content)
		closeErr := f.Close()
		if err != nil || closeErr != nil || os.Rename(f.Name(), filepath.Join(dir, name+part.ext)) != nil {
			return "", errors.New("cannot install update timer")
		}
	}
	if err = run("daemon-reload"); err == nil {
		err = run("enable", unit)
	}
	if err == nil {
		err = run("restart", unit)
	}
	return unit, err
}
