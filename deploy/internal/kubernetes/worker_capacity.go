package kubernetes

import (
	"context"
	"fmt"
	"math/big"
	"regexp"
	"slices"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
)

// Interpret the canonical quantities returned in Node.status.allocatable.
// Keep CPU in millicores and memory and temporary storage in whole MiB.
var nodeQuantity = regexp.MustCompile(`^([0-9]{1,24})([mun]|[KMGTPE]i|[kMGTPE])?$`)

func allocatable(raw string, cpu bool) int64 {
	m := nodeQuantity.FindStringSubmatch(raw)
	if m == nil {
		return 0
	}
	n, _ := new(big.Int).SetString(m[1], 10)
	if cpu {
		n.Mul(n, big.NewInt(1000))
	}
	switch unit := m[2]; unit {
	case "":
	case "m", "u", "n":
		n.Quo(n, big.NewInt(map[string]int64{"m": 1000, "u": 1e6, "n": 1e9}[unit]))
	default:
		if strings.HasSuffix(unit, "i") {
			n.Lsh(n, uint(10*(1+strings.IndexByte("KMGTPE", unit[0]))))
		} else {
			for i := 0; i <= strings.IndexByte("kMGTPE", unit[0]); i++ {
				n.Mul(n, big.NewInt(1000))
			}
		}
	}
	if !cpu {
		n.Rsh(n, 20)
	}
	if !n.IsInt64() {
		return 0
	}
	return n.Int64()
}

func (n observedItem) eligible(p *config.WorkerPlacement) bool {
	if !n.ready("Ready") || n.Spec.Unschedulable {
		return false
	}
	if p == nil {
		p = &config.WorkerPlacement{}
	}
	for key, value := range p.NodeSelector {
		if got, ok := n.Metadata.Labels[key]; !ok || got != value {
			return false
		}
	}
nextTaint:
	for _, taint := range n.Spec.Taints {
		if taint.Effect == "PreferNoSchedule" {
			continue
		}
		for _, t := range p.Tolerations {
			if taint.Key == t.Key && taint.Value == t.Value && taint.Effect == t.Effect {
				continue nextTaint
			}
		}
		return false
	}
	return true
}

// This is an upper bound per pool. Existing reservations, competing
// workloads and volume binding can further restrict the real scheduler.
func workerFits(nodes []observedItem, pool config.Pool, replicas int, sameNode bool, domain string) bool {
	request := config.ResourceBudget{CPUMillis: 500, MemoryMiB: 1024}
	if pool.Resources != nil {
		request = pool.Resources.Requests
	}
	domains := map[string]bool{}
	var total int64
	for _, n := range nodes {
		if !n.eligible(pool.Placement) {
			continue
		}
		zone, hasZone := n.Metadata.Labels[domain]
		if domain != "" && !hasZone {
			continue
		}
		a := n.Status.Allocatable
		slots := min(allocatable(a["cpu"], true)/int64(request.CPUMillis), allocatable(a["memory"], false)/int64(request.MemoryMiB))
		if request.ScratchMiB > 0 {
			slots = min(slots, allocatable(a["ephemeral-storage"], false)/int64(request.ScratchMiB))
		}
		if slots == 0 {
			continue
		}
		domains[zone] = true
		if sameNode {
			total = max(total, slots)
		} else {
			total += slots
		}
	}
	return total >= int64(replicas) && (domain == "" || len(domains) >= 2)
}

func (c *Client) checkSharedModels(ctx context.Context) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	var claim struct {
		Spec     struct{ AccessModes []string }
		Status   struct{ Phase string }
		Metadata struct{ DeletionTimestamp string }
	}
	ok, err := c.get(ctx, "persistentvolumeclaim", "rembg-models", &claim)
	modes := claim.Spec.AccessModes
	if err != nil || !ok || claim.Metadata.DeletionTimestamp != "" || claim.Status.Phase != "Bound" ||
		(!slices.Contains(modes, "ReadOnlyMany") && !slices.Contains(modes, "ReadWriteMany")) {
		return fmt.Errorf("HA background removal requires a preseeded, bound rembg-models claim with ReadOnlyMany or ReadWriteMany access")
	}
	return nil
}

// CheckWorkerCapacity runs against the desired inventory before writes.
// Keep the existing namespace-only permission model for default workers.
func (c *Client) CheckWorkerCapacity(ctx context.Context, cfg *config.Config, items []Object) error {
	var nodes []observedItem
	modelsChecked := false
	for _, item := range items {
		if item["kind"] != "Deployment" {
			continue
		}
		name := item["metadata"].(Object)["name"].(string)
		pool := cfg.CombinedWorker
		if suffix, ok := strings.CutPrefix(name, "worker-"); ok {
			pool = cfg.Workers[suffix]
		} else if name != "worker" {
			continue
		}
		spec := item["spec"].(Object)
		pod := spec["template"].(Object)["spec"].(Object)
		if !modelsChecked && cfg.Settings["KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED"] == "true" {
			volumes, _ := pod["volumes"].([]Object)
			for _, volume := range volumes {
				claim, _ := volume["persistentVolumeClaim"].(Object)
				if claim["claimName"] == "rembg-models" && claim["readOnly"] == true {
					if err := c.checkSharedModels(ctx); err != nil {
						return err
					}
					modelsChecked = true
					break
				}
			}
		}
		if pool.Resources == nil && pool.Placement == nil {
			continue
		}
		if nodes == nil {
			if err := c.verify(ctx); err != nil {
				return err
			}
			var err error
			nodes, err = c.observe(ctx, "nodes", false)
			if err != nil {
				return fmt.Errorf("worker placement needs permission to list nodes: %w", err)
			}
		}
		domain := ""
		if constraints, _ := pod["topologySpreadConstraints"].([]Object); len(constraints) > 0 {
			domain, _ = constraints[0]["topologyKey"].(string)
		}
		affinity, _ := pod["affinity"].(Object)
		if !workerFits(nodes, pool, spec["replicas"].(int), affinity["podAffinity"] != nil, domain) {
			return fmt.Errorf("%s cannot fit on eligible Ready nodes; check labels, taints, replica requests, volume placement and failure domains", name)
		}
	}
	return nil
}
