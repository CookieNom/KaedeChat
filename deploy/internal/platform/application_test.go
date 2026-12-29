package platform

import (
	"encoding/base64"
	"encoding/json"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/config"
	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	"github.com/CookieNom/KaedeChat/deploy/internal/render"
)

func fixture() Spec {
	r := infra.Request{Version: 1, Stage: "inspect", Provider: "kubernetes", Stack: "test", HA: true, ClusterUID: "uid", Namespace: "chat", StorageClass: "ssd"}
	e := infra.Evidence{Version: 1, Provider: r.Provider, Target: r.Stack, Checks: map[string]infra.Status{}}
	for _, k := range strings.Fields("ingress storage network_policy load_balancer recovery offsite_wal backup_restore edge_limits edge_isolation forwarding readiness websocket_resume media_privacy replica_placement failover_quorum broker_replication broker_fencing s3_resilience spare_capacity scheduler_singleton gateway_tls gateway_headers gateway_exclusive l2_reachability") {
		e.Checks[k] = infra.Verified
	}
	e.Cluster = &infra.Cluster{Context: "test", UID: r.ClusterUID, Namespace: r.Namespace, Version: "v1.34", Permissions: []string{"list nodes"}, Nodes: 3, Domains: []string{"zone-a", "zone-b", "zone-c"}}
	e.Storage = []infra.Storage{{Class: r.StorageClass, Locality: "zone", Enforcement: infra.Verified, Expansion: infra.Verified, Snapshots: infra.Unknown}}
	e.Platform = &infra.Platform{CNPG: "1.30.0", BackupPlugin: "1", APIs: []string{"gateway.networking.k8s.io/v1"}, Gateways: []string{"envoy"}, Issuers: []string{"issuer"}, RegistryMirror: infra.Unknown}
	e.Network = &infra.Network{Pods: []string{"10.101.0.0/16"}, Services: []string{"10.201.0.0/16"}, Families: []string{"IPv4"}, CNI: "cilium", Proxy: "disabled", Policy: infra.Verified, ClientIP: infra.Verified, LoadBalancers: []string{"10.240.1.5"}}
	return Spec{Assessment: infra.Input{Request: r, Observed: e}, Edge: Edge{Mode: "envoy", Gateway: "edge", Namespace: "gateway", ProxyNamespace: "envoy-gateway-system", Listener: "https", Delivery: "l2", TrafficPolicy: "Cluster", Addresses: []string{"10.240.1.0/24"}, Reserved: []string{"10.250.0.0/16"}, ClusterID: 1}, Data: Data{FailureLabel: "topology.kubernetes.io/zone", Size: "100Gi", BackupStore: "offsite"}}
}
func TestTopologyGate(t *testing.T) {
	s := fixture()
	if err := s.Validate(); err != nil {
		t.Fatal(err)
	}
	for _, mutate := range []func(*Spec){
		func(s *Spec) { s.Edge.TrafficPolicy = "Local" },
		func(s *Spec) { s.Edge.Addresses = []string{"10.101.0.0/20"} },
		func(s *Spec) { s.Edge.Addresses = []string{"10.250.0.0/23"} },
		func(s *Spec) { s.Edge.PublishIPv6 = true },
		func(s *Spec) { s.Assessment.Observed.Checks["broker_fencing"] = infra.Unknown },
		func(s *Spec) { s.Assessment.Observed.Checks["gateway_headers"] = infra.Unsupported },
		func(s *Spec) { s.Assessment.Observed.Network.ClientIP = infra.Unknown },
	} {
		bad := fixture()
		mutate(&bad)
		if err := bad.Validate(); err == nil {
			t.Fatal("accepted unsafe topology")
		}
	}
}
func TestHAInventory(t *testing.T) {
	spec := fixture()
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = spec.Prepare(s, "chat", "uid"); err == nil {
		t.Fatal("accepted single node object store and broker")
	}
	if err = s.Config.SetFields(map[string]string{"settings.KAEDE_MEDIA_S3_ENDPOINT": "https://objects.example.org", "settings.KAEDE_MEDIA_PUBLIC_BASE_URL": "https://media.example.org"}); err != nil {
		t.Fatal(err)
	}
	keys := filepath.Join(t.TempDir(), "storage")
	if err = os.WriteFile(keys, []byte("KAEDE_MEDIA_S3_ACCESS_KEY=test-external-access\nKAEDE_MEDIA_S3_SECRET_KEY=test-external-secret\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err = s.SupplyCredential("media-s3", keys); err != nil {
		t.Fatal(err)
	}
	broker := filepath.Join(t.TempDir(), "broker")
	if err = os.WriteFile(broker, []byte("rediss://:"+strings.Repeat("marker", 6)+"@ha.example.org:6379/0"), 0600); err != nil {
		t.Fatal(err)
	}
	if err = s.SupplyBroker(broker); err != nil {
		t.Fatal(err)
	}
	if err = s.SetScanner("clamav", "", 2); err != nil {
		t.Fatal(err)
	}
	if err = s.Config.Set("settings.KAEDE_MEDIA_STICKER_BACKGROUND_REMOVAL_ENABLED", "true"); err != nil {
		t.Fatal(err)
	}
	draft, err := spec.Prepare(s, "chat", "uid")
	if err != nil {
		t.Fatal(err)
	}
	values, _ := draft.Environment()
	if !strings.Contains(values["KAEDE_DATABASE_URL"], "@kaede-pg-rw:5432/") {
		t.Fatal("migrations must use writer service")
	}
	images := map[string]string{}
	for _, k := range strings.Fields("postgres dragonfly backend frontend clamav caddy nginx cnpg-postgres") {
		images[k] = "registry.example.org/" + k + "@sha256:" + strings.Repeat("a", 64)
	}
	inventory := func(prepared *config.Snapshot) []object {
		t.Helper()
		list, err := render.KubernetesWithFiles(prepared, render.Options{Namespace: "chat", Images: images, Backend: images["backend"], Frontend: images["frontend"], StorageClass: "ssd"})
		if err != nil {
			t.Fatal(err)
		}
		items, err := spec.Configure(prepared, list, images)
		if err != nil {
			t.Fatal(err)
		}
		return items
	}
	items := inventory(draft)
	t.Run("rotate external broker", func(t *testing.T) {
		pass := strings.Repeat("replacement", 4)
		for _, raw := range []string{values["KAEDE_DRAGONFLY_URL"], "rediss://:" + pass + "@other.example.org:6379/0", "rediss://:" + pass + "@ha.example.org:6379/1", "rediss://other:" + pass + "@ha.example.org:6379/0"} {
			if err := os.WriteFile(broker, []byte(raw), 0600); err != nil {
				t.Fatal(err)
			}
			if _, _, err := s.PrepareSecret("external-broker", broker, true); err == nil {
				t.Fatal("accepted unchanged password or queue migration")
			}
		}
		if err := os.WriteFile(broker, []byte("rediss://:"+pass+"@ha.example.org:6379/0"), 0600); err != nil {
			t.Fatal(err)
		}
		next, _, err := s.PrepareSecret("external-broker", broker, true)
		if err != nil {
			t.Fatal(err)
		}
		if err = config.CompatibleSettings(s, next); err != nil {
			t.Fatal(err)
		}
		prepared, err := spec.Prepare(next, "chat", "uid")
		if err != nil {
			t.Fatal(err)
		}
		pods := func(list []object) map[string]string {
			m := map[string]string{}
			for _, item := range list {
				if item["kind"] == "Deployment" || item["kind"] == "Job" {
					raw, _ := json.Marshal(item["spec"].(object)["template"])
					m[item["metadata"].(object)["name"].(string)] = string(raw)
				}
			}
			return m
		}
		before, after := pods(items), pods(inventory(prepared))
		for _, role := range []string{"api", "worker", "scheduler", "gateway", "preflight", "cnpg-capacity"} {
			if before[role] == "" || after[role] == "" || before[role] == after[role] {
				t.Errorf("broker credential did not roll %s", role)
			}
		}
	})
	seen := map[string]bool{}
	for _, item := range items {
		name := item["metadata"].(object)["name"].(string)
		kind := item["kind"].(string)
		seen[kind+"/"+name] = true
		if kind != "Secret" {
			raw, _ := json.Marshal(item)
			if strings.Contains(string(raw), values["KAEDE_EDGE_SECRET"]) || strings.Contains(string(raw), "marker") {
				t.Fatal("credential leaked to public object")
			}
		}
		if name == "postgres" || name == "dragonfly" || name == "postgres-data" || name == "dragonfly-data" {
			t.Fatal("legacy stores still rendered")
		}
		switch kind {
		case "PersistentVolumeClaim":
			if name == "rembg-models" {
				t.Fatal("claimed ownership of the externally seeded model volume")
			}
		case "Deployment":
			spec := item["spec"].(object)
			if name == "worker" {
				pod := spec["template"].(object)["spec"].(object)
				shared := false
				for _, vol := range pod["volumes"].([]object) {
					pvc, _ := vol["persistentVolumeClaim"].(object)
					if pvc["claimName"] == "rembg-models" && pvc["readOnly"] == true {
						shared = true
					}
				}
				if !shared {
					t.Fatal("HA worker lost its shared read-only model volume")
				}
			}
			if name == "cnpg-capacity" {
				pod := spec["template"].(object)["spec"].(object)
				reporter := pod["containers"].([]object)[0]
				if reporter["env"].([]object)[0]["value"] != "3" || reporter["readinessProbe"] == nil || spec["replicas"] != 1 || pod["automountServiceAccountToken"] != false {
					t.Fatal("managed reporter must verify all three members with a dedicated token")
				}
				for _, v := range pod["volumes"].([]object) {
					if v["persistentVolumeClaim"] != nil {
						t.Fatal("reporter could pin a database PVC")
					}
				}
			}
			if (name == "worker" || name == "caddy") && spec["template"].(object)["spec"].(object)["affinity"] != nil {
				t.Fatal("HA workloads cannot require co-location")
			}
			if name == "scheduler" && spec["replicas"] != 1 {
				t.Fatal("duplicate scheduler")
			}
			if name == "api" || name == "worker" || name == "gateway" {
				rules, _ := spec["template"].(object)["spec"].(object)["topologySpreadConstraints"].([]object)
				if len(rules) != 1 || rules[0]["nodeTaintsPolicy"] != "Honor" || rules[0]["minDomains"] != 2 || spec["replicas"] != 2 {
					t.Fatal("missing drain-aware HA spread", name)
				}
			}
		case "ScheduledBackup":
			if item["spec"].(object)["immediate"] != true {
				t.Fatal("first backup deferred until nightly schedule")
			}
		case "Cluster":
			db := item["spec"].(object)
			sync := db["postgresql"].(object)["synchronous"].(object)
			if db["instances"] != 3 || sync["dataDurability"] != "required" || sync["failoverQuorum"] != true {
				t.Fatal("missing failover quorum")
			}
		case "Secret":
			if strings.HasPrefix(name, "edge-limits-") {
				raw, _ := base64.StdEncoding.DecodeString(item["data"].(map[string]string)["nginx.conf"])
				checkNginx(t, string(raw))
			}
		}
	}
	for _, id := range []string{"Deployment/cnpg-capacity", "Cluster/kaede-pg", "ScheduledBackup/kaede-pg-nightly", "HTTPRoute/kaede", "PodDisruptionBudget/api", "NetworkPolicy/postgres-ingress-5432", "NetworkPolicy/isolate-caddy", "NetworkPolicy/isolate-edge-limits"} {
		if !seen[id] {
			t.Errorf("missing %s", id)
		}
	}
}

func TestEdgeLimitsRollout(t *testing.T) {
	spec := fixture()
	env := map[string]string{"KAEDE_DOMAIN": "chat.example.org", "KAEDE_EDGE_SECRET": strings.Repeat("a", 64)}
	renderName := func(limit string) string {
		t.Helper()
		env["KAEDE_MEDIA_MAX_ATTACHMENT_BYTES"] = limit
		items, err := spec.edge(env, map[string]string{"nginx": "registry.example.org/nginx@sha256:" + strings.Repeat("a", 64)})
		if err != nil {
			t.Fatal(err)
		}
		name := items[0]["metadata"].(object)["name"].(string)
		pod := items[1]["spec"].(object)["template"].(object)["spec"].(object)
		if pod["volumes"].([]object)[0]["secret"].(object)["secretName"] != name {
			t.Fatal("edge deployment uses a stale upload limit")
		}
		return name
	}
	before := renderName("10485760")
	if before == renderName("20971520") || before != renderName("10485760") {
		t.Fatal("upload limit change or reversal did not select the matching nginx configuration")
	}
}
func checkNginx(t *testing.T, conf string) {
	t.Helper()
	if !strings.Contains(conf, "limit_conn gateway 20") || strings.Contains(conf, "$internal") {
		t.Fatal("missing edge controls")
	}
	for _, header := range []string{"X-Kaede-Proxy-Secret", "X-Kaede-Media-Gate-Secret", "X-Kaede-Media-Path", "Forwarded", "X-Real-IP"} {
		if !strings.Contains(conf, "proxy_set_header "+header+` "";`) {
			t.Fatalf("edge must remove %s", header)
		}
	}
	if os.Getenv("KAEDECTL_TEST_NGINX") != "1" {
		return
	}
	binary, err := exec.LookPath("nginx")
	if err != nil {
		return
	}
	dir := t.TempDir()
	conf = strings.ReplaceAll(conf, "listen 8080;", "listen unix:"+dir+"/test.sock;")
	conf = "pid " + dir + "/pid;\n" + strings.ReplaceAll(conf, "http://caddy:80", "http://127.0.0.1:8081")
	conf = strings.Replace(conf, "http {", "http {\n client_body_temp_path "+dir+"/client; proxy_temp_path "+dir+"/proxy; fastcgi_temp_path "+dir+"/fastcgi; uwsgi_temp_path "+dir+"/uwsgi; scgi_temp_path "+dir+"/scgi;", 1)
	file := filepath.Join(dir, "nginx.conf")
	if err = os.WriteFile(file, []byte(conf), 0600); err != nil {
		t.Fatal(err)
	}
	if err = exec.Command(binary, "-e", "stderr", "-p", dir, "-t", "-c", file).Run(); err != nil {
		t.Fatal("nginx rejected generated edge limits")
	}
}

func TestSingleNodeCapacityInventory(t *testing.T) {
	spec := fixture()
	spec.Assessment.Request.HA = false
	spec.Data.OperatorNamespace = "operator-test"
	s, err := config.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	draft, err := spec.Prepare(s, "chat", "uid")
	if err != nil {
		t.Fatal(err)
	}
	mounted, err := ManagedCredentials(s)
	if err != nil || !maps.Equal(mounted, draft.Secrets) || maps.Equal(mounted, s.Secrets) {
		t.Fatal("backup must reproduce the managed mounts without rewriting the portable revision", err)
	}
	images := map[string]string{}
	for _, name := range strings.Fields("postgres dragonfly garage backend frontend clamav caddy nginx cnpg-postgres") {
		images[name] = "registry.example.org/" + name + "@sha256:" + strings.Repeat("a", 64)
	}
	list, err := render.KubernetesWithFiles(draft, render.Options{Namespace: "chat", Images: images, Backend: images["backend"], Frontend: images["frontend"], StorageClass: "ssd"})
	if err != nil {
		t.Fatal(err)
	}
	items, err := spec.Configure(draft, list, images)
	if err != nil {
		t.Fatal(err)
	}
	var reporter, garage, brokerAccess, isolated bool
	for _, item := range items {
		name := item["metadata"].(object)["name"]
		switch {
		case (name == "worker" || name == "caddy") && item["kind"] == "Deployment":
			spec := item["spec"].(object)
			pod := spec["template"].(object)["spec"].(object)
			term := pod["affinity"].(object)["podAffinity"].(object)["requiredDuringSchedulingIgnoredDuringExecution"].([]object)[0]
			match := term["labelSelector"].(object)["matchLabels"].(object)
			if term["topologyKey"] != "kubernetes.io/hostname" || match["app"] != name {
				t.Fatal("RWO consumer can surge on a different node", name)
			}
		case name == "cnpg-capacity" && item["kind"] == "Deployment":
			pod := item["spec"].(object)["template"].(object)["spec"].(object)
			reporter = pod["containers"].([]object)[0]["env"].([]object)[0]["value"] == "1"
		case name == "garage" && item["kind"] == "StatefulSet":
			pod := item["spec"].(object)["template"].(object)["spec"].(object)
			garage = len(pod["containers"].([]object)) == 2
		case name == "postgres-ingress-5432" && item["kind"] == "NetworkPolicy":
			data, _ := json.Marshal(item["spec"])
			raw := string(data)
			isolated = strings.Count(raw, `"cnpg.io/cluster":"kaede-pg"`) == 2 && strings.Contains(raw, `"api"`) && !strings.Contains(raw, `"frontend"`) && strings.Contains(raw, `"port":5432`) && strings.Contains(raw, `"port":8000`) && strings.Contains(raw, `"kubernetes.io/metadata.name":"operator-test"`) && strings.Contains(raw, `"app.kubernetes.io/name":"cloudnative-pg"`)
		case name == "isolate-dragonfly" && item["kind"] == "NetworkPolicy":
			data, _ := json.Marshal(item["spec"])
			brokerAccess = strings.Contains(string(data), "cnpg-capacity")
		}
	}
	if !isolated {
		t.Fatal("managed database ingress policy missing or incorrectly scoped")
	}
	if !reporter || !garage || !brokerAccess {
		t.Fatalf("missing managed capacity coverage: database=%t garage=%t network=%t", reporter, garage, brokerAccess)
	}
}

func TestLocalPathNeedsFreeSpaceAlerts(t *testing.T) {
	s := fixture()
	a := &s.Assessment
	a.Request.HA = false
	a.Request.StorageClass = "local-path"
	a.Observed.Storage[0].Class = "local-path"
	a.Observed.Storage[0].Enforcement = infra.Unsupported
	a.Observed.Cluster.Nodes = 1
	a.Observed.Cluster.Domains = []string{"zone-a"}
	if err := s.Validate(); err == nil || !strings.Contains(err.Error(), "free space alerts") {
		t.Fatal(err)
	}
	a.Observed.Checks["free_space_alerts"] = infra.Verified
	if err := s.Validate(); err != nil {
		t.Fatal(err)
	}
	a.Observed.Cluster.Nodes = 2
	if err := s.Validate(); err == nil || !strings.Contains(err.Error(), "capacity enforcement") {
		t.Fatal("allowed unenforced multi-node storage", err)
	}
}
