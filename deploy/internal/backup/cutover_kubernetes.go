package backup

import (
	"context"
	"errors"

	"github.com/CookieNom/KaedeChat/deploy/internal/compose"
	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/kubernetes"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func CutoverKubernetes(ctx context.Context, s *config.Snapshot, check CutoverCheck, opt compose.Options, client *kubernetes.Client) error {
	d := check.Deployment
	if client == nil || d.Revision != s.Revision || d.Profile != "production" || s.Config.ClusterUID != client.Target().ClusterUID || s.Config.Settings["KAEDE_NAMESPACE"] != client.Target().Namespace {
		return errors.New("select the original isolated Production target")
	}
	list, err := render.KubernetesWithFiles(s, render.Options{Bundled: client.Target().Bundled, Namespace: client.Target().Namespace, Backend: opt.Images["backend"], Frontend: opt.Images["frontend"], Images: opt.Images})
	if err != nil {
		return err
	}
	return client.Cutover(ctx, opt.ConfigPath, d, list["items"].([]kubernetes.Object), opt.Images, func(op context.Context) error {
		proof, err := recoveryProof(cluster{client, op}, check.StayStopped)
		if err != nil || proof != d.RecoverySHA256 {
			return errors.New("restored data changed since verification")
		}
		return nil
	})
}
