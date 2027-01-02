package backup

import (
	"bytes"
	"context"
	"encoding/hex"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func recoveryProof(p adapter, stayStopped bool) (string, error) {
	var proof bytes.Buffer
	mode := "proof-recovery"
	if stayStopped {
		mode = "proof"
	}
	if err := p.transfer(mode, nil, &proof); err != nil {
		return "", err
	}
	if data, err := hex.DecodeString(proof.String()); err != nil || len(data) != 32 {
		return "", errors.New("invalid target recovery fingerprint")
	}
	return proof.String(), nil
}

type CutoverCheck struct {
	Deployment  config.Deployment
	Capture     string
	StayStopped bool
}

// VerifyCutover runs under the destination configuration lock. No recovery
// checkpoint can be substituted with one for a different backup or revision.
func VerifyCutover(path, archive, identity, sha, version string, s *config.Snapshot, acceptDataLoss bool) (CutoverCheck, error) {
	var empty CutoverCheck
	if installed, err := config.ReadDeployment(path, false); err != nil || installed != nil {
		return empty, errors.New("cutover requires a new destination")
	}
	d, err := config.ReadDeployment(path, true)
	if err != nil || d == nil || d.Phase != "isolated-verified" || d.Profile != s.Config.Profile || d.Revision != s.Revision || d.Version != version || sha == "" || d.ArchiveSHA256 != sha || len(d.RecoverySHA256) != 64 {
		return empty, errors.New("select the unchanged verified restore and its trusted receipt")
	}
	rec, err := Verify(archive, identity)
	if err != nil || rec.SHA256 != sha || rec.Manifest.Domain != s.Config.Domain {
		return empty, errors.New("original recovery set verification failed")
	}
	created := rec.Manifest.Created.UTC()
	capture := fmt.Sprintf("Capture %s, age %s", created.Format(time.RFC3339), time.Since(created).Round(time.Second))
	// The encrypted manifest records capture intent. Even a planned move
	// still requires the operator to fence every independent writer.
	if !rec.Manifest.StayStopped && !acceptDataLoss {
		return empty, fmt.Errorf("%s. This archive does not record a final stopped capture. Restore a fresh --stay-stopped backup or use --accept-data-loss to discard any later writes", capture)
	}
	return CutoverCheck{Deployment: *d, Capture: capture, StayStopped: rec.Manifest.StayStopped}, nil
}

func CutoverCommunity(ctx context.Context, s *config.Snapshot, check CutoverCheck, opt compose.Options) error {
	d := check.Deployment
	opt.PublicTLS = s.Config.PublicTLS
	active, err := compose.Plan(s, opt)
	if err != nil || active.Name != d.Project || active.Digest != d.Digest || d.NamespaceUID != "" || d.Phase != "isolated-verified" {
		return errors.New("restored Community installation or release differs from expected target")
	}
	if _, err = compose.Installed(opt.ConfigPath, d); err != nil {
		return err
	}
	isolated := *active
	var wanted []byte
	if err = recoveryModel(&isolated, &wanted); err != nil {
		return err
	}
	saved, err := config.ReadPrivate(isolated.File)
	if err != nil || !bytes.Equal(saved, wanted) {
		return errors.New("isolated Compose model changed")
	}
	p := project{&isolated, ctx}
	verify := func(scannerStarted bool) error {
		running, err := p.running()
		if scannerStarted {
			running = slices.DeleteFunc(running, func(name string) bool { return name == "clamav" })
		}
		slices.Sort(running)
		if err != nil || strings.Join(running, ",") != "dragonfly,garage,postgres" {
			return errors.New("expected only the three recovered data services")
		}
		proof, err := recoveryProof(p, check.StayStopped)
		if err != nil || proof != d.RecoverySHA256 {
			return errors.New("recovered data changed or could not be verified, keep the target isolated")
		}
		return nil
	}
	return active.Cutover(ctx, opt.ConfigPath, d, verify)
}
