package backup

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"filippo.io/age"
	"github.com/CookieNom/KaedeChat/deploy/internal/backupstream"
	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

type oldExport struct {
	Project         string
	CommunityImages map[string]string `json:"community_images,omitempty"`
	Images, Files   map[string]string
}

var oldProject = regexp.MustCompile("^[a-z0-9][a-z0-9_-]+$")

func loadLegacy(ctx context.Context, dir, projectName, endpoint string, images map[string]string) (*config.Snapshot, error) {
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return nil, errors.New("legacy export requires a private directory")
	}
	if !oldProject.MatchString(projectName) {
		return nil, errors.New("supply the exact legacy project name")
	}
	manifest, err := os.ReadFile(filepath.Join(dir, "backup.json"))
	var source oldExport
	if err != nil || json.Unmarshal(manifest, &source) != nil || source.Project != projectName {
		return nil, errors.New("legacy project or export manifest mismatch")
	}
	for _, required := range strings.Fields("operator.env postgres.dump dragonfly-data.tar") {
		if source.Files[required] == "" {
			return nil, fmt.Errorf("missing %s", required)
		}
	}
	for name, expected := range source.Files {
		path := filepath.Join(dir, name)
		info, err := os.Lstat(path)
		if filepath.Base(name) != name || err != nil || !info.Mode().IsRegular() || name == "operator.env" && info.Mode().Perm()&0077 != 0 {
			return nil, errors.New("unsafe legacy export entry")
		}
		f, err := os.Open(path)
		if err != nil {
			return nil, err
		}
		h := sha256.New()
		_, err = io.Copy(h, f)
		f.Close()
		if err != nil || fmt.Sprintf("%x", h.Sum(nil)) != expected {
			return nil, errors.New("legacy export checksum mismatch")
		}
	}
	env, err := os.ReadFile(filepath.Join(dir, "operator.env"))
	if err != nil {
		return nil, err
	}
	s, err := config.ImportLegacy(env, "community")
	if err != nil {
		return nil, err
	}
	volumes := []string{"dragonfly"}
	if s.Config.Settings["KAEDE_MEDIA_STORAGE_BACKEND"] == "s3" {
		if endpoint == "" || endpoint != s.Config.Settings["KAEDE_MEDIA_S3_ENDPOINT"] {
			return nil, errors.New("confirm the stopped source's HTTPS endpoint with --copy-external-s3")
		}
	} else {
		if endpoint != "" {
			return nil, errors.New("--copy-external-s3 requires an external S3 source")
		}
		if source.Files["garage-meta.tar"] == "" || source.Files["garage-data.tar"] == "" {
			return nil, errors.New("missing legacy Garage volume archives")
		}
		volumes = append(volumes, "garage")
	}
	for _, name := range append(volumes, "postgres") {
		if source.Images[name] == "" || images[name] == "" {
			return nil, fmt.Errorf("missing %s image version", name)
		}
	}
	// Only these two raw storage formats cross the conversion boundary.
	// PostgreSQL is a logical dump. Scanner signatures, indexes and
	// monitoring volumes stay in the original export and are never mounted.
	for _, name := range volumes {
		src := source.Images[name]
		if len(source.CommunityImages) > 0 {
			if source.CommunityImages[name] != images[name] {
				return nil, fmt.Errorf("use the %s release digest verified before export", name)
			}
			continue
		}
		if images[name] == src && src != "" {
			continue
		}
		if !strings.Contains(images[name], "@sha256:") || src == "" || strings.HasPrefix(src, "-") {
			return nil, fmt.Errorf("legacy %s image mismatch", name)
		}
		// The local tag and selected signed digest must name the same image.
		cmd := exec.CommandContext(ctx, "docker", "--context", "default", "image", "inspect", "--format", "{{.Id}}", src, images[name])
		ids, err := cmd.Output()
		values := strings.Fields(string(ids))
		if err != nil || len(values) != 2 || values[0] != values[1] {
			return nil, fmt.Errorf("verify local legacy %s image against signed digest", name)
		}
	}
	if err = validate(s); err != nil {
		return nil, err
	}
	return s, nil
}

// Extract only ordinary files and directories, into an empty, newly created
// volume. A tar member is never an executable command or a host path.
const unpack = `
from pathlib import Path,PurePosixPath
import os, shutil,sys,tarfile
root=Path("/restore")
if any(root.iterdir()):
    raise ValueError("destination is not empty")
files=0
with tarfile.open(fileobj=sys.stdin.buffer,mode="r|") as tar:
    for entry in tar:
        path=PurePosixPath(entry.name)
        if path.is_absolute() or ".." in path.parts or not (entry.isdir() or entry.isreg()):
            raise ValueError("invalid tar entry")
        target=root/path
        if entry.isdir():
            target.mkdir(mode=0o755,parents=True,exist_ok=True)
        else:
            target.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
            with target.open("xb") as out:
                shutil.copyfileobj(tar.extractfile(entry),out)
            files+=1
        os.chown(target,entry.uid,entry.gid)
if not files and sys.argv[1]!="garage-data":
    raise ValueError("empty data volume")
`

// ConvertLegacy never starts the source. Only freshly named private scratch
// volumes are mounted. Application startup and outbound delivery are disabled.
func ConvertLegacy(ctx context.Context, dir, projectName, destination, recipient, version, endpoint string, opt compose.Options) (receipt Receipt, result error) {
	if _, err := age.ParseX25519Recipient(recipient); err != nil {
		return receipt, errors.New("supply an age public recipient")
	}
	if _, err := os.Lstat(destination); !os.IsNotExist(err) {
		return receipt, errors.New("select a new archive filename")
	}
	s, err := loadLegacy(ctx, dir, projectName, endpoint, opt.Images)
	if err != nil {
		return receipt, err
	}
	root, err := os.MkdirTemp(filepath.Dir(destination), ".kaede-conversion-*")
	if err != nil {
		return receipt, err
	}
	defer os.RemoveAll(root)
	opt.ConfigPath = filepath.Join(root, "kaede.yaml")
	scratch := s
	volumes := []string{"dragonfly-data"}
	if endpoint != "" {
		scratch, err = s.Copy()
		if err != nil {
			return receipt, err
		}
		if err = scratch.Retarget("community", "", ""); err != nil {
			return receipt, err
		}
	} else {
		volumes = append(volumes, "garage-data", "garage-meta")
	}
	if err = scratch.Save(opt.ConfigPath); err != nil {
		return receipt, err
	}
	target, err := compose.Prepare(scratch, opt)
	if err != nil {
		return receipt, err
	}
	if err = isolate(target); err != nil {
		return receipt, err
	}
	p := project{target, ctx}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 2*time.Minute)
		defer cancel()
		p.Context = cleanup
		result = errors.Join(result, p.run("remove isolated conversion", nil, nil, "--profile", "*", "down", "--volumes", "--timeout", "10"))
	}()
	if err = p.run("create private volumes", nil, nil, "create", "postgres", "dragonfly", "garage"); err != nil {
		return receipt, err
	}
	for _, name := range volumes {
		data, err := os.Open(filepath.Join(dir, name+".tar"))
		if err != nil {
			return receipt, err
		}
		err = p.run("load "+name, data, nil, "run", "--rm", "-T", "--no-deps", "--user", "0:0", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--volume", p.Name+"_"+name+":/restore", "api", "python", "-c", unpack, name)
		data.Close()
		if err != nil {
			return receipt, err
		}
	}
	if err = p.run("private data startup", nil, nil, "up", "-d", "--no-deps", "--wait", "--wait-timeout", "180", "postgres", "dragonfly", "garage"); err != nil {
		return receipt, err
	}
	dump, err := os.Open(filepath.Join(dir, "postgres.dump"))
	if err != nil {
		return receipt, err
	}
	defer dump.Close()
	if err = p.database(dump, nil, "pg_restore", "-U", "kaede", "-d", "kaede", "--no-acl", "--no-owner", "--single-transaction", "--exit-on-error"); err != nil {
		return receipt, err
	}
	// Run only the selected backend's migrations on the isolated copy.
	// Never run bootstrap, launch a server, or change the exported dump.
	if err = p.run("migrate isolated legacy copy", nil, nil, "run", "--rm", "--no-deps", "-T", "api", "alembic", "upgrade", "head"); err != nil {
		return receipt, err
	}
	if endpoint != "" {
		if err = p.run("initialize private Garage", nil, nil, "run", "--no-deps", "--rm", "-T", "storage-init"); err != nil {
			return receipt, err
		}
		if err = copyLegacyObjects(ctx, s, opt.Images["backend"], p); err != nil {
			return receipt, err
		}
	}
	if err = p.transfer("verify", nil, nil); err != nil {
		return receipt, err
	}
	yaml, err := s.Config.YAML()
	if err != nil {
		return receipt, err
	}
	secrets, err := json.Marshal(credentials{s.Secrets, s.Quarantine})
	if err != nil {
		return receipt, err
	}
	d := config.Deployment{Profile: "community", Version: version, Project: projectName, Revision: scratch.Revision, Digest: p.Digest}
	return publish(destination, recipient, Manifest{Domain: s.Config.Domain, Deployment: d, Created: time.Now().UTC()}, map[string]producer{
		"kaede.yaml": bytesSource(yaml), "credentials.json": bytesSource(secrets),
		"postgres.dump": func(w io.Writer) error {
			return p.database(nil, w, "pg_dump", "-U", "kaede", "-d", "kaede", "-Fc", "--no-owner", "--no-acl")
		},
		"dragonfly.tar": func(w io.Writer) error { return captureTransfer(p, "save-broker", w) },
		"objects.bin":   func(w io.Writer) error { return captureTransfer(p, "objects", w) },
	})
}

// Only the read-only S3 client needs outbound access. Pass only storage
// settings over stdin, never the legacy environment or a directory mount.
func copyLegacyObjects(ctx context.Context, source *config.Snapshot, image string, dest project) error {
	values, err := source.Environment()
	if err != nil {
		return err
	}
	settings := map[string]string{}
	for _, key := range []string{
		"MEDIA_STORAGE_BACKEND", "MEDIA_S3_ENDPOINT", "MEDIA_PUBLIC_BASE_URL",
		"MEDIA_S3_REGION", "MEDIA_S3_ADDRESSING_STYLE", "MEDIA_S3_ACCESS_KEY",
		"MEDIA_S3_SECRET_KEY", "MEDIA_S3_SESSION_TOKEN", "MEDIA_ATTACHMENTS_BUCKET",
		"MEDIA_DERIVED_BUCKET", "MEDIA_REMOTE_CACHE_BUCKET",
	} {
		if v := values["KAEDE_"+key]; v != "" {
			settings[strings.ToLower(key)] = v
		}
	}
	input, err := json.Marshal(settings)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	r, w, err := os.Pipe()
	if err != nil {
		return err
	}
	done := make(chan error, 1)
	go func() {
		defer w.Close()
		done <- backupstream.Receive(w, func(out io.Writer) error {
			cmd := compose.DockerCommand(ctx, "run", "--rm", "-i", "--pull=never", "--read-only",
				"--cap-drop=ALL", "--security-opt=no-new-privileges", "--log-driver=none",
				"--entrypoint", "python", image, "-c", helper, "legacy-objects")
			cmd.Stdin, cmd.Stdout = bytes.NewReader(input), out
			return cmd.Run()
		})
	}()
	err = dest.transfer("load-objects", r, nil)
	r.Close()
	cancel()
	if readErr := <-done; readErr != nil {
		return errors.Join(err, errors.New("external S3 capture failed, check the endpoint, credentials and bucket access"))
	}
	return err
}
