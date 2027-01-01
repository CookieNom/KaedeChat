package render

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"

	cfg "github.com/CookieNom/KaedeChat/deploy/internal/config"
)

func TestMountedPools(t *testing.T) {
	s, err := cfg.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"KAEDE_PHOTODNA_SCANNER_TOKEN", "KAEDE_PHOTODNA_SUBSCRIPTION_KEY", "KAEDE_PUSH_RELAY_APNS_KEY_B64"} {
		if err := s.SetSecret(key, "synthetic-value-"+key); err != nil {
			t.Fatal(err)
		}
	}
	data, err := s.Config.YAML()
	if err != nil {
		t.Fatal(err)
	}
	data = append(data, []byte(`
workers:
  general:
    roles: [chat, bots, maintenance, email, federation, safety]
    replicas: 1
  notify:
    roles: [push]
    replicas: 2
  media:
    roles: [media, image, animation, video]
    replicas: 3
    concurrency: 4
    placement:
      node_selector:
        - {key: example.org/pool, value: media}
      tolerations:
        - {key: example.org/reserved, value: media, effect: NoSchedule}
    resources:
      requests: {cpu_millis: 750, memory_mib: 1536, scratch_mib: 4096}
      limits: {cpu_millis: 3000, memory_mib: 4096, scratch_mib: 8192}
scanners:
  photodna:
    mode: dedicated
    replicas: 2
  clamav:
    replicas: 2
`)...)
	data = []byte(strings.Replace(string(data), "settings:\n", "settings:\n  KAEDE_PHOTODNA_ENABLED: true\n  PHOTODNA_EDGEHASHGENERATOR: /srv/vendor\n", 1))
	s.Config, err = cfg.Parse(data)
	if err != nil {
		t.Fatal(err)
	}
	list, err := KubernetesWithFiles(s, Options{Namespace: "test"})
	if err != nil {
		t.Fatal(err)
	}
	workloads := map[string]object{}
	secrets := map[string]settings{}
	for _, item := range list["items"].([]object) {
		name := item["metadata"].(object)["name"].(string)
		switch item["kind"] {
		case "Secret":
			secrets[name] = item["data"].(settings)
		case "Deployment", "StatefulSet", "Job":
			workloads[name] = item["spec"].(object)
		}
	}
	edge := workloads["caddy"]["template"].(object)["spec"].(object)["containers"].([]object)[0]
	envName := edge["envFrom"].([]object)[0]["secretRef"].(object)["name"].(string)
	if secrets[envName]["LIVEKIT_CONTROL_PORT"] != base64.StdEncoding.EncodeToString([]byte("7880")) {
		t.Fatal("missing default LiveKit upstream port")
	}
	for _, name := range []string{"postgres", "garage"} {
		pod := workloads[name]["template"].(object)["spec"].(object)
		containers := pod["containers"].([]object)
		if len(containers) != 2 || containers[1]["name"] != "capacity" {
			t.Fatal("missing capacity reporter")
		}
		// An implicit API version conflicts with the defaulted atomic fieldRef
		// on a second server-side apply, including the recovery dry run.
		nodeRef := object{}
		for _, env := range containers[1]["env"].([]object) {
			if env["name"] == "CAPACITY_NODE" {
				nodeRef = env["valueFrom"].(object)["fieldRef"].(object)
			}
		}
		if nodeRef["apiVersion"] != "v1" || nodeRef["fieldPath"] != "spec.nodeName" {
			t.Fatalf("%s node reference is unsafe for deployment replay", name)
		}
		reportMounts := containers[1]["volumeMounts"].([]object)
		for _, m := range reportMounts {
			if m["readOnly"] != true {
				t.Fatal("reporter can modify data")
			}
		}
		for _, m := range containers[0]["volumeMounts"].([]object) {
			if m["name"] == "capacity-credentials" {
				t.Fatal("database received broker credential")
			}
		}
	}
	for _, name := range []string{"api", "gateway", "worker-notify", "worker-general", "worker-media", "photodna", "scheduler", "migrate", "preflight", "storage-init"} {
		if workloads[name] == nil {
			t.Fatalf("missing %s", name)
		}
		pod := workloads[name]["template"].(object)["spec"].(object)
		container := pod["containers"].([]object)[0]
		if name != "worker-media" && (pod["nodeSelector"] != nil || pod["tolerations"] != nil) {
			t.Fatal("placement leaked to", name)
		}
		if name == "worker-media" {
			tol := pod["tolerations"].([]object)[0]
			if pod["nodeSelector"].(object)["example.org/pool"] != "media" || tol["operator"] != "Equal" || tol["key"] != "example.org/reserved" || tol["value"] != "media" || tol["effect"] != "NoSchedule" {
				t.Fatal("wrong placement", tol)
			}
			res := container["resources"].(object)
			req := res["requests"].(object)
			limits := res["limits"].(object)
			var scratch any
			for _, vol := range pod["volumes"].([]object) {
				if vol["name"] == "tmp" {
					scratch = vol["emptyDir"].(object)["sizeLimit"]
				}
			}
			if req["cpu"] != "750m" || req["memory"] != "1536Mi" || req["ephemeral-storage"] != "4Gi" || limits["cpu"] != "3" || limits["memory"] != "4Gi" || limits["ephemeral-storage"] != "8Gi" || scratch != "8Gi" {
				t.Fatal(res, scratch)
			}
		}
		if _, ok := container["envFrom"]; ok {
			t.Fatalf("legacy secrets for %s", name)
		}
		raw, err := json.Marshal(pod)
		if err != nil {
			t.Fatal(err)
		}
		for _, secret := range s.Secrets {
			if strings.Contains(string(raw), secret) {
				t.Fatalf("exposed credential in %s", name)
			}
		}
		var files settings
		sdk := false
		for _, vol := range pod["volumes"].([]object) {
			if vol["name"] == "photodna" {
				sdk = true
			}
			if vol["name"] == "credentials" {
				files = secrets[vol["secret"].(object)["secretName"].(string)]
			}
		}
		if len(files) == 0 {
			t.Fatalf("missing mounted files on %s", name)
		}
		for _, env := range container["env"].([]object) {
			key, value := env["name"].(string), env["value"].(string)
			if strings.HasSuffix(key, "_FILE") && files[strings.TrimPrefix(value, "/run/secrets/")] == "" {
				t.Fatalf("%s missing %s", name, key)
			}
		}
		if sdk != (name == "photodna") || (files["kaede_photodna_subscription_key"] != "") != (name == "photodna") {
			t.Fatalf("wrong SDK access on %s", name)
		}
		if (files["kaede_push_relay_apns_key_b64"] != "") != (name == "worker-notify") {
			t.Fatalf("wrong push access on %s", name)
		}
		if name == "worker-notify" && files["kaede_media_s3_secret_key"] != "" {
			t.Fatal("push pool can read media key")
		}
		if name == "worker-media" && files["kaede_media_s3_secret_key"] == "" {
			t.Fatal("media pool has no storage")
		}
	}
	if workloads["worker-media"]["replicas"] != 3 || workloads["photodna"]["replicas"] != 2 || workloads["clamav"]["volumeClaimTemplates"] == nil {
		t.Fatal("replica configuration lost")
	}
	scanner := workloads["clamav"]["template"].(object)["spec"].(object)
	container := scanner["containers"].([]object)[0]
	if scanner["securityContext"].(object)["fsGroup"] != 1000 || container["image"] != "kaede-clamav:development" || container["securityContext"].(object)["readOnlyRootFilesystem"] != true {
		t.Fatal("scanner needs a writable signature claim and a read-only root")
	}
	volumes := scanner["volumes"].([]object)
	if len(volumes) != 1 || volumes[0]["name"] != "tmp" || volumes[0]["emptyDir"].(object)["medium"] != "Memory" {
		t.Fatal("replicated scanners must keep temporary files in memory")
	}
}

func TestBundledProductionTarget(t *testing.T) {
	s, err := cfg.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Config.SetFields(map[string]string{"combined_worker.replicas": "3", "combined_worker.concurrency": "4"}); err != nil {
		t.Fatal(err)
	}
	var b Bundled
	if err = json.Unmarshal([]byte(`{"storage_class":"fast","storage_size":"8Gi","volume_sizes":{"postgres-data":"80Gi","garage-data":"1Ti"},"image_pull_secret":"pull","edge_port":18080,"api_port":18081}`), &b); err != nil {
		t.Fatal(err)
	}
	list, err := KubernetesWithFiles(s, Options{Namespace: "chat", Bundled: &b})
	if err != nil {
		t.Fatal(err)
	}
	claims := map[string]string{}
	ports := map[string]int{}
	worker := false
	for _, item := range list["items"].([]object) {
		name := item["metadata"].(object)["name"].(string)
		spec, _ := item["spec"].(object)
		if item["kind"] == "PersistentVolumeClaim" {
			if spec["storageClassName"] != "fast" {
				t.Fatal("unexpected class")
			}
			claims[name] = spec["resources"].(object)["requests"].(object)["storage"].(string)
		}
		if item["kind"] == "Deployment" && name == "worker" {
			pod := spec["template"].(object)["spec"].(object)
			cmd := pod["containers"].([]object)[0]["command"].([]string)
			probe := pod["containers"].([]object)[0]["readinessProbe"].(object)["exec"].(object)["command"].([]string)
			live := pod["containers"].([]object)[0]["livenessProbe"].(object)["exec"].(object)["command"].([]string)
			if strings.Join(live, " ") != "python -m app.core.worker_probe 4 --live" {
				t.Fatal("liveness must count every event loop independently of broker readiness")
			}
			worker = spec["replicas"] == 3 && strings.Contains(strings.Join(cmd, " "), "--workers 4 ") && strings.Join(probe, " ") == "python -m app.core.worker_probe 4"
		}
		if item["kind"] == "Deployment" && strings.HasSuffix(name, "-bridge") {
			pod := spec["template"].(object)["spec"].(object)
			if pod["hostNetwork"] != true || pod["imagePullSecrets"].([]object)[0]["name"] != "pull" {
				t.Fatal("missing host bridge or pull secret")
			}
			probe := pod["containers"].([]object)[0]["readinessProbe"].(object)["tcpSocket"].(object)
			if probe["host"] != "127.0.0.1" {
				t.Fatal("bridge probe escaped loopback")
			}
			ports[name] = probe["port"].(int)
		}
	}
	if !worker {
		t.Fatal("combined worker was renamed or not resized")
	}
	if len(ports) != 2 || ports["caddy-bridge"] != 18080 || ports["api-bridge"] != 18081 || claims["postgres-data"] != "80Gi" || claims["garage-data"] != "1Ti" || claims["dragonfly-data"] != "8Gi" {
		t.Fatal(ports, claims)
	}
	for _, invalid := range []string{`{"edge_port":80}`, `{"edge_port":3333,"api_port":3333}`, `{"storage_size":"0Gi"}`, `{"edge_por":12345}`, `{"volume_sizes":{"misspelled":"1Gi"}}`} {
		var bad Bundled
		if json.Unmarshal([]byte(invalid), &bad) == nil {
			if _, err := KubernetesWithFiles(s, Options{Namespace: "chat", Bundled: &bad}); err == nil {
				t.Fatal("accepted", invalid)
			}
		}
	}
}

func TestProductionTURNHostname(t *testing.T) {
	s, err := cfg.New("production", "chat.example.org")
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"} {
		if err := s.SetSecret(key, strings.Repeat("a1", 20)); err != nil {
			t.Fatal(err)
		}
	}
	if err = s.Config.SetFields(map[string]string{
		"settings.KAEDE_VOICE_ENABLED":    "true",
		"settings.LIVEKIT_TURN_CERT_PATH": "/tls/fullchain.pem",
		"settings.LIVEKIT_TURN_KEY_PATH":  "/tls/privkey.pem",
	}); err != nil {
		t.Fatal(err)
	}
	if s.Config.Set("settings.LIVEKIT_TURN_DOMAIN", "https://turn.example.org:443") == nil {
		t.Fatal("URL accepted as TURN hostname")
	}
	for _, host := range []string{"chat.example.org", "turn.example.org"} {
		if host != s.Config.Domain {
			if err = s.Config.Set("settings.LIVEKIT_TURN_DOMAIN", host); err != nil {
				t.Fatal(err)
			}
		}
		list, err := KubernetesWithFiles(s, Options{Namespace: "test"})
		if err != nil {
			t.Fatal(err)
		}
		var lk livekitConfig
		for _, item := range list["items"].([]object) {
			if item["kind"] != "Secret" {
				continue
			}
			if raw := item["data"].(settings)["LIVEKIT_CONFIG"]; raw != "" {
				data, err := base64.StdEncoding.DecodeString(raw)
				if err != nil || json.Unmarshal(data, &lk) != nil {
					t.Fatal("invalid LiveKit config")
				}
			}
		}
		if lk.Turn == nil || lk.Turn.Domain != host || lk.Turn.TLS != 5349 {
			t.Fatal("wrong TURN hostname or listener", host)
		}
	}
}
