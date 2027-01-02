package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"
	"time"
)

func sampleWorkload(image string) Object {
	return Object{"kind": "Deployment", "spec": Object{"template": Object{"spec": Object{
		"nodeSelector": Object{"kubernetes.io/os": "linux"}, "imagePullSecrets": []Object{{"name": "mirror"}},
		"hostNetwork": true, "volumes": []Object{{"name": "private"}},
		"containers": []Object{{"name": "frontend", "image": image, "imagePullPolicy": "Never", "env": []Object{{"name": "TOKEN", "value": "private"}}}},
	}}}}
}

func TestImageCheckIsolation(t *testing.T) {
	c := Client{target: Target{ClusterUID: "pin", Namespace: "lab"}}
	count := 0
	c.run = func(_ context.Context, raw []byte, args ...string) ([]byte, error) {
		switch args[0] {
		case "get":
			if args[1] == "namespace" {
				return []byte("pin"), nil
			}
			return []byte(`{"status":{"conditions":[{"type":"Complete","status":"True"}]}}`), nil
		case "create":
			count++
			if strings.Contains(string(raw), `"pool":"media"`) {
				return nil, errors.New("unavailable")
			}
			for image, binary := range map[string]string{"broker-image": "/usr/local/bin/dragonfly", "voice-image": "/livekit-server", "metrics-image": "/bin/prometheus"} {
				if strings.Contains(string(raw), image) && !strings.Contains(string(raw), `"`+binary+`","--version"`) {
					t.Fatal(image, "check must exit without serving or requiring a shell")
				}
			}
			for _, part := range []string{"private", "hostNetwork", "TOKEN", "volumes"} {
				if strings.Contains(string(raw), part) {
					t.Fatal("included workload runtime data", part)
				}
			}
			for _, part := range []string{"mirror", "kubernetes.io/os", "Never", "ttlSecondsAfterFinished", "activeDeadlineSeconds"} {
				if !strings.Contains(string(raw), part) {
					t.Fatal("missing probe constraint", part)
				}
			}
			return nil, nil
		}
		return nil, errors.New("unexpected cluster mutation")
	}
	fixture := sampleWorkload("test-image")
	broker := sampleWorkload("broker-image")
	broker["kind"] = "StatefulSet"
	items := []Object{fixture, fixture, broker, sampleWorkload("voice-image"), sampleWorkload("metrics-image")}
	pins := map[string]string{"frontend": "test-image", "dragonfly": "broker-image", "livekit": "voice-image", "prometheus": "metrics-image"}
	if err := c.CheckImages(context.Background(), items, pins); err != nil || count != 4 {
		t.Fatal(count, err)
	}

	digest := "@sha256:" + strings.Repeat("a", 64)
	image := "mirror.local/backend" + digest
	images := map[string]string{"backend": image}
	if err := c.CheckImages(context.Background(), nil, images); err == nil {
		t.Fatal("accepted missing backend")
	}
	warm, cold := sampleWorkload(image), sampleWorkload(image)
	cold["spec"].(Object)["template"].(Object)["spec"].(Object)["nodeSelector"].(Object)["pool"] = "media"
	count = 0
	err := c.CheckImages(context.Background(), []Object{warm, warm, cold}, images)
	if count != 2 || err == nil || !strings.Contains(err.Error(), digest) {
		t.Fatal(count, err)
	}
}

func TestDisposableImageCheck(t *testing.T) {
	file, image := os.Getenv("KAEDECTL_TEST_KUBECONFIG"), os.Getenv("KAEDECTL_TEST_IMAGE")
	if file == "" || image == "" {
		t.Skip("requires a disposable cluster with a preloaded shell image")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	c, err := Connect(ctx, Target{Kubeconfig: file, Context: os.Getenv("KAEDECTL_TEST_CONTEXT"), ClusterUID: os.Getenv("KAEDECTL_TEST_UID"), Namespace: "kaedectl-lease-test"})
	if err != nil {
		t.Fatal(err)
	}
	check := func(op context.Context, role, ref string) error {
		fixture := sampleWorkload(ref)
		delete(fixture["spec"].(Object)["template"].(Object)["spec"].(Object), "imagePullSecrets")
		return c.CheckImages(op, []Object{fixture}, map[string]string{role: ref})
	}
	if err = check(ctx, "frontend", image); err != nil {
		t.Fatal(err)
	}
	if grafana := os.Getenv("KAEDECTL_TEST_GRAFANA_IMAGE"); grafana != "" {
		if err = check(ctx, "grafana", grafana); err != nil {
			t.Fatal(err)
		}
	}
	limited, stop := context.WithTimeout(ctx, 10*time.Second)
	defer stop()
	if err = check(limited, "frontend", "invalid.local/frontend:absent"); err == nil {
		t.Fatal("accepted missing frontend")
	}
	data, e := c.run(ctx, nil, "get", "pods", "-o", "json")
	if e != nil || !json.Valid(data) || !strings.Contains(string(data), "ErrImageNeverPull") {
		t.Fatal("missing negative control", err, e)
	}
}
