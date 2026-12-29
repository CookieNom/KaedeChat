package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"regexp"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
)

type databasePod struct{ Name, UID string }
type databasePrimary struct {
	Name, PodUID, ClusterUID string
	Replicas                 [2]databasePod
}

func (p *databasePrimary) ha() bool { return p != nil && p.Replicas[0].UID != "" }
func (p *databasePrimary) owns(name, uid string) bool {
	return p != nil && uid != "" && ((p.Name == name && p.PodUID == uid) || slices.Contains(p.Replicas[:], databasePod{name, uid}))
}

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
	if ok, err := c.get(ctx, "pvc", "dragonfly-data", &Object{}); err != nil || ok == primary.ha() {
		return nil, nil, errors.New("Dragonfly volume differs from the managed database topology")
	}
	env, err := s.Environment()
	if err != nil {
		return nil, nil, err
	}
	if primary.ha() {
		if !strings.HasPrefix(env["KAEDE_DRAGONFLY_URL"], "rediss://") || env["KAEDE_MEDIA_STORAGE_BACKEND"] != "s3" {
			return nil, nil, errors.New("three-instance capture requires dedicated TLS Dragonfly and external S3")
		}
	} else if env["KAEDE_DRAGONFLY_URL"] != "redis://:"+env["DRAGONFLY_PASSWORD"]+"@dragonfly:6379/0" {
		return nil, nil, errors.New("single-instance capture requires bundled Dragonfly")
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
		Spec struct {
			Instances  int
			Postgresql struct {
				Synchronous struct {
					Method, DataDurability string
					Number                 int
					FailoverQuorum         bool
				}
			}
		}
		Status struct {
			CurrentPrimary, TargetPrimary string
			ReadyInstances                int
		}
	}
	var zero databasePrimary
	ok, err := c.get(ctx, "clusters.postgresql.cnpg.io", "kaede-pg", &cluster)
	name := cluster.Status.CurrentPrimary
	if err != nil || !ok || cluster.Metadata.UID == "" || cluster.Metadata.DeletionTimestamp != nil || (cluster.Spec.Instances != 1 && cluster.Spec.Instances != 3) || cluster.Status.ReadyInstances != cluster.Spec.Instances || !primaryName.MatchString(name) || cluster.Status.TargetPrimary != "" && cluster.Status.TargetPrimary != name {
		return zero, errors.New("capture requires bundled PostgreSQL or one ready CloudNativePG primary with zero or two ready replicas with no pending switchover")
	}
	type member struct {
		Metadata struct {
			Name, UID         string
			DeletionTimestamp *string
			OwnerReferences   []struct {
				Kind, Name, UID string
				Controller      bool
			}
		}
		Status struct{ Phase string }
	}
	var pod member
	owned := func(pod member) bool {
		if pod.Metadata.UID == "" || pod.Metadata.DeletionTimestamp != nil || pod.Status.Phase != "Running" {
			return false
		}
		for _, owner := range pod.Metadata.OwnerReferences {
			if owner.Controller && owner.Kind == "Cluster" && owner.Name == "kaede-pg" && owner.UID == cluster.Metadata.UID {
				return true
			}
		}
		return false
	}
	if ok, err = c.get(ctx, "pod", name, &pod); err != nil || !ok || !owned(pod) {
		return zero, errors.New("cannot identify the CloudNativePG primary pod")
	}
	pin := databasePrimary{Name: name, PodUID: pod.Metadata.UID, ClusterUID: cluster.Metadata.UID}
	if cluster.Spec.Instances == 3 {
		raw, err := c.run(ctx, nil, "get", "pods", "-l", "cnpg.io/cluster=kaede-pg", "-o", "json")
		var list struct{ Items []member }
		if err != nil || json.Unmarshal(raw, &list) != nil || len(list.Items) != 3 {
			return zero, errors.New("cannot pin all three CloudNativePG members")
		}
		var replicas []databasePod
		for _, m := range list.Items {
			if !owned(m) || !primaryName.MatchString(m.Metadata.Name) {
				return zero, errors.New("unexpected CloudNativePG member")
			}
			if m.Metadata.Name == name && m.Metadata.UID == pin.PodUID {
				continue
			}
			replicas = append(replicas, databasePod{m.Metadata.Name, m.Metadata.UID})
		}
		if len(replicas) != 2 || replicas[0].Name == replicas[1].Name || replicas[0].UID == replicas[1].UID {
			return zero, errors.New("inconsistent CloudNativePG membership")
		}
		slices.SortFunc(replicas, func(a, b databasePod) int { return strings.Compare(a.Name, b.Name) })
		copy(pin.Replicas[:], replicas)
		sync := cluster.Spec.Postgresql.Synchronous
		if sync.Method != "any" || sync.Number != 1 || sync.DataDurability != "required" || !sync.FailoverQuorum {
			return zero, errors.New("HA requires synchronous replication with failover quorum")
		}
		if err := c.checkQuorum(ctx, pin); err != nil {
			return zero, err
		}
	}
	return pin, nil
}

// CNPG can report three Ready pods before the primary has published the
// quorum configuration that covers all acknowledged synchronous commits.
func (c *Client) checkQuorum(ctx context.Context, pin databasePrimary) error {
	var live struct {
		Metadata struct {
			DeletionTimestamp *string
			OwnerReferences   []struct {
				Kind, Name, UID string
				Controller      bool
			}
		}
		Status struct {
			Method, Primary string
			StandbyNumber   int
			StandbyNames    []string
		}
	}
	ok, err := c.get(ctx, "failoverquorums.postgresql.cnpg.io", "kaede-pg", &live)
	if err != nil || !ok || live.Metadata.DeletionTimestamp != nil {
		return errors.New("cannot read CloudNativePG failover quorum for kaede-pg")
	}
	status := live.Status
	slices.Sort(status.StandbyNames)
	for _, owner := range live.Metadata.OwnerReferences {
		if owner.Controller && owner.Kind == "Cluster" && owner.Name == "kaede-pg" && owner.UID == pin.ClusterUID &&
			status.Method == "ANY" && status.Primary == pin.Name && status.StandbyNumber == 1 &&
			slices.Equal(status.StandbyNames, []string{pin.Replicas[0].Name, pin.Replicas[1].Name}) {
			return nil
		}
	}
	return errors.New("CloudNativePG failover quorum does not cover the current primary and both standbys")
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
