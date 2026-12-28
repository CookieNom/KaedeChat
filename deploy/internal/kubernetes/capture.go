package kubernetes

import (
	"context"
	"errors"
	"regexp"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
)

type databasePrimary struct{ Name, PodUID, ClusterUID string }

var primaryName = regexp.MustCompile(`^kaede-pg-[1-9][0-9]*$`)

// CaptureTarget scopes a primary pin to one backup. For maintenance
// the same pin must survive through migration and readiness checks. Restore
// and adoption cannot inherit access to the operator-owned pod.
func (c Client) CaptureTarget(ctx context.Context, s *config.Snapshot, handoff bool) (*Client, map[string]string, error) {
	if err := c.verify(ctx); err != nil {
		return nil, nil, err
	}
	if bundled, err := c.get(ctx, "statefulset", "postgres", &Object{}); err != nil {
		return nil, nil, err
	} else if bundled {
		return &c, s.Secrets, nil
	}
	if handoff {
		return nil, nil, errors.New("managed PostgreSQL does not support an adopted image handoff")
	}
	primary, err := c.primary(ctx)
	if err != nil {
		return nil, nil, err
	}
	if ok, err := c.get(ctx, "pvc", "dragonfly-data", &Object{}); err != nil || !ok {
		return nil, nil, errors.New("managed capture requires the bundled Dragonfly volume")
	}
	secrets, err := platform.ManagedCredentials(s)
	if err != nil {
		return nil, nil, err
	}
	c.capturePrimary = &primary
	return &c, secrets, nil
}

func (c *Client) primary(ctx context.Context) (databasePrimary, error) {
	var cluster struct {
		Metadata struct {
			UID               string
			DeletionTimestamp *string
		}
		Spec   struct{ Instances int }
		Status struct {
			CurrentPrimary, TargetPrimary string
			ReadyInstances                int
		}
	}
	var zero databasePrimary
	ok, err := c.get(ctx, "clusters.postgresql.cnpg.io", "kaede-pg", &cluster)
	name := cluster.Status.CurrentPrimary
	if err != nil || !ok || cluster.Metadata.UID == "" || cluster.Metadata.DeletionTimestamp != nil || cluster.Spec.Instances != 1 || cluster.Status.ReadyInstances != 1 || !primaryName.MatchString(name) || cluster.Status.TargetPrimary != "" && cluster.Status.TargetPrimary != name {
		return zero, errors.New("capture requires bundled PostgreSQL or one ready CloudNativePG primary with no pending switchover")
	}
	var pod struct {
		Metadata struct {
			UID               string
			DeletionTimestamp *string
			OwnerReferences   []struct {
				Kind, Name, UID string
				Controller      bool
			}
		}
		Status struct{ Phase string }
	}
	if ok, err = c.get(ctx, "pod", name, &pod); err == nil && ok && pod.Metadata.UID != "" && pod.Metadata.DeletionTimestamp == nil && pod.Status.Phase == "Running" {
		for _, owner := range pod.Metadata.OwnerReferences {
			if owner.Controller && owner.Kind == "Cluster" && owner.Name == "kaede-pg" && owner.UID == cluster.Metadata.UID {
				return databasePrimary{name, pod.Metadata.UID, cluster.Metadata.UID}, nil
			}
		}
	}
	return zero, errors.New("cannot identify the CloudNativePG primary pod")
}

func (c *Client) checkPrimary(ctx context.Context) error {
	current, err := c.primary(ctx)
	if err != nil || c.capturePrimary == nil || current != *c.capturePrimary {
		return errors.New("managed database primary changed during recovery or maintenance")
	}
	// Use local peer authentication. Never pass a database password to kubectl.
	out, err := c.run(ctx, nil, "exec", current.Name, "-c", "postgres", "--", "psql", "-XAtw", "-U", "postgres", "-d", "kaede", "-c", "SELECT NOT pg_is_in_recovery() AND pg_get_userbyid(datdba)='kaede' FROM pg_database WHERE datname=current_database()")
	if err != nil || strings.TrimSpace(string(out)) != "t" {
		return errors.New("cannot verify the managed Kaede database and primary role")
	}
	return nil
}
