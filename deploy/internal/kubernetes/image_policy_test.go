package kubernetes

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"testing"

	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func TestUpstreamServicesKeepDigestVerification(t *testing.T) {
	images := map[string]string{}
	for i, name := range []string{"backend", "frontend", "clamav", "livekit", "prometheus"} {
		images[name] = "registry.invalid/" + name + "@sha256:" + strings.Repeat(string("abcde"[i]), 64)
	}
	manifest := &release.Manifest{Version: "1.2.2", Images: images}
	component, err := platform.ImagePolicy("chat", true, manifest)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(component.Objects)
	if err != nil || strings.Contains(string(raw), "livekit") || strings.Contains(string(raw), "prometheus") {
		t.Fatal("a legacy vendor service would require a Kaede signature")
	}
}

func TestRequireAuditedImagePolicy(t *testing.T) {
	manifest := &release.Manifest{Version: "1.2.3", Images: map[string]string{
		"backend":    "registry.invalid/backend@sha256:" + strings.Repeat("a", 64),
		"frontend":   "registry.invalid/frontend@sha256:" + strings.Repeat("b", 64),
		"clamav":     "registry.invalid/clamav@sha256:" + strings.Repeat("c", 64),
		"livekit":    "ghcr.io/cookienom/kaedechat/livekit@sha256:" + strings.Repeat("d", 64),
		"prometheus": "ghcr.io/cookienom/kaedechat/prometheus@sha256:" + strings.Repeat("e", 64),
	}}
	client := Client{target: Target{ClusterUID: "uid", Namespace: "chat"}}
	var live Object
	setLive := func(enforce, ready bool) {
		component, err := platform.ImagePolicy("chat", enforce, manifest)
		if err != nil {
			t.Fatal(err)
		}
		live = component.Objects[0]
		meta := live["metadata"].(Object)
		meta["uid"] = "test"
		meta["resourceVersion"] = "1"
		meta["managedFields"] = []any{Object{"manager": "kaede-platform", "operation": "Update"}}
		meta["annotations"] = Object{"keep": "yes"}
		live["status"] = Object{"conditionStatus": Object{"ready": ready}}
		b, _ := json.Marshal(live)
		for _, role := range []string{"livekit", "prometheus"} {
			if !strings.Contains(string(b), manifest.Images[role]) || !strings.Contains(string(b), "== '"+role+"'") {
				t.Fatal("signed service missing from policy", role)
			}
		}
		for _, literal := range []string{manifest.Images["backend"], manifest.Images["frontend"], manifest.Images["clamav"], "== 'clamav'", "server-release.yml@refs/tags/server-v1.2.3", "https://token.actions.githubusercontent.com", `"kubernetes.io/metadata.name":"chat"`, `"mutateDigest":false`, `"background":{"enabled":false}`, `"pods/ephemeralcontainers"`, "'public'"} {
			if !strings.Contains(string(b), literal) {
				t.Fatal("policy lacks", literal)
			}
		}
	}
	client.run = func(_ context.Context, b []byte, args ...string) ([]byte, error) {
		switch args[0] {
		case "get":
			switch args[1] {
			case "namespace":
				return []byte("uid"), nil
			case "deployments":
				return []byte(`{"items":[{"metadata":{"name":"kyverno-admission-controller","namespace":"platform","labels":{"app.kubernetes.io/version":"v1.20.0","app.kubernetes.io/name":"kyverno-admission-controller","app.kubernetes.io/part-of":"kyverno","app.kubernetes.io/component":"admission-controller"}},"spec":{"template":{"spec":{"containers":[{"image":"reg.kyverno.io/kyverno/kyverno:v1.20.0"}]}}},"status":{"conditions":[{"type":"Available","status":"True"}]}}]}`), nil
			case platform.PolicyKind:
				if live == nil {
					return nil, nil
				}
				return json.Marshal(live)
			}
		case "api-versions":
			return []byte("policies.kyverno.io/v1"), nil
		case "replace":
			var target Object
			if json.Unmarshal(b, &target) != nil {
				t.Fatal("invalid replacement")
			}
			meta := target["metadata"].(Object)
			if meta["resourceVersion"] != "1" || meta["uid"] != "test" || meta["annotations"].(Object)["keep"] != "yes" {
				t.Fatal("unconditional replacement or lost metadata")
			}
			fallthrough
		case "apply", "create":
			if slices.Contains(args, "--dry-run=server") {
				if args[0] == "apply" && strings.Contains(string(b), `"validationActions":["Deny"]`) {
					// Kubernetes preserves set entries from an Update manager.
					return []byte(strings.Replace(string(b), `["Deny"]`, `["Audit","Warn","Deny"]`, 1)), nil
				}
				return b, nil
			}
		}
		t.Fatalf("unexpected write or unrecognized command %v", args)
		return nil, nil
	}
	var negative admissionResult
	skippedRole := ""
	client.admit = func(_ context.Context, raw []byte) (admissionResult, error) {
		var pod struct {
			Metadata struct{ Labels map[string]string }
			Spec     struct{ Containers []struct{ Image string } }
		}
		if json.Unmarshal(raw, &pod) != nil || len(pod.Spec.Containers) != 1 {
			t.Fatal("invalid admission probe")
		}
		role := pod.Metadata.Labels["app"]
		if role == skippedRole {
			return accepted, nil
		}
		expected := manifest.Images["backend"]
		if role == "frontend" || role == "clamav" || role == "livekit" || role == "prometheus" {
			expected = manifest.Images[role]
		}
		if pod.Spec.Containers[0].Image != expected {
			if negative == "" {
				return "", errors.New("webhook timeout")
			}
			return negative, nil
		}
		return accepted, nil
	}
	review := func(enforce, check bool) error {
		_, err := client.ImagePolicy(context.Background(), "platform", enforce, check, "", manifest)
		return err
	}
	if review(true, false) == nil {
		t.Fatal("enforcement before audit")
	}
	setLive(false, false)
	if review(true, false) == nil {
		t.Fatal("enforcement with an unready policy")
	}
	setLive(false, true)
	for _, result := range []admissionResult{"", accepted, rejected} {
		negative = result
		if review(true, false) == nil {
			t.Fatal("audit skipped", result)
		}
	}
	negative = warned
	for _, role := range []string{"api", "public", "frontend", "clamav", "livekit", "prometheus"} {
		skippedRole = role
		if review(true, false) == nil {
			t.Fatalf("enforcement allowed while %s skipped admission", role)
		}
	}
	skippedRole = ""
	if err := review(true, false); err != nil {
		t.Fatal(err)
	}
	live["metadata"].(Object)["managedFields"] = []any{Object{"manager": "another-controller", "operation": "Update"}}
	if review(true, false) == nil {
		t.Fatal("accepted a mixed action set or replaced another controller's fields")
	}
	setLive(true, true)
	if review(true, true) == nil {
		t.Fatal("warning mistaken for enforcement")
	}
	negative = rejected
	if err := review(true, true); err != nil {
		t.Fatal(err)
	}
}
