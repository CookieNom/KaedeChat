package kubernetes

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os/exec"
	"slices"

	"github.com/CookieNom/KaedeChat/deploy/internal/platform"
	"github.com/CookieNom/KaedeChat/deploy/internal/release"
)

func samePolicyActions(want, got Object) bool {
	actions := func(obj Object) []string {
		spec, _ := obj["spec"].(Object)
		values, _ := spec["validationActions"].([]any)
		out := make([]string, len(values))
		for i, v := range values {
			out[i], _ = v.(string)
		}
		slices.Sort(out)
		return out
	}
	expected := actions(want)
	return len(expected) > 0 && slices.Equal(expected, actions(got))
}

type admissionResult string

const (
	accepted admissionResult = "accepted"
	warned   admissionResult = "warned"
	rejected admissionResult = "rejected"
)

// The negative probe must identify this policy's denial. A timeout, RBAC
// error, generic webhook outage or unrelated policy rejection is inconclusive.
// Never expose raw validation responses in operator diagnostics.
func dryRunAdmission(ctx context.Context, base []string, pod []byte) (admissionResult, error) {
	cmd := exec.CommandContext(ctx, "kubectl", append(base, "create", "--dry-run=server", "-f", "-", "-o", "name")...)
	cmd.Stdin = bytes.NewReader(pod)
	var diagnostic bytes.Buffer
	cmd.Stderr = &diagnostic
	err := cmd.Run()
	marked := bytes.Contains(diagnostic.Bytes(), []byte(platform.AdmissionFailure))
	if err == nil {
		if marked {
			return warned, nil
		}
		if diagnostic.Len() == 0 {
			return accepted, nil
		}
	} else if ctx.Err() == nil && marked && bytes.Contains(diagnostic.Bytes(), []byte("denied")) {
		return rejected, nil
	}
	return "", errors.New("image admission probe failed or returned unexpected warnings")
}

func (c *Client) policyProbe(ctx context.Context, role, ref string, want admissionResult) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	spec := Object{"automountServiceAccountToken": false, "restartPolicy": "Never", "securityContext": Object{"runAsNonRoot": true, "runAsUser": 10001, "seccompProfile": Object{"type": "RuntimeDefault"}}, "containers": []Object{{"name": role, "image": ref, "imagePullPolicy": "Never", "securityContext": Object{"allowPrivilegeEscalation": false, "capabilities": Object{"drop": []string{"ALL"}}}}}}
	data, err := json.Marshal(Object{"apiVersion": "v1", "kind": "Pod", "metadata": Object{"namespace": c.target.Namespace, "generateName": "kaede-image-probe-", "labels": Object{"app": role, "app.kubernetes.io/part-of": "kaede"}}, "spec": spec})
	if err != nil {
		return err
	}
	result, err := c.admit(ctx, data)
	if err != nil {
		return err
	}
	if result != want {
		return errors.New("image admission result differed from the reviewed policy")
	}
	return nil
}

func (c *Client) checkImagePolicy(ctx context.Context, component platform.Component, enforce bool, manifests []*release.Manifest) error {
	report, _, err := c.previewComponent(ctx, component)
	if err != nil {
		return err
	}
	if report.Changes[0].Action != "unchanged" {
		return errors.New("apply the exact policy and mode first, and wait for Kyverno readiness")
	}
	var live struct {
		Status struct{ ConditionStatus struct{ Ready bool } }
	}
	ok, err := c.get(ctx, platform.PolicyKind, report.Changes[0].Name, &live)
	if err != nil || !ok || !live.Status.ConditionStatus.Ready {
		return errors.New("Kyverno has not marked this image policy ready")
	}
	expected := warned
	if enforce {
		expected = rejected
	}
	for _, m := range manifests {
		for _, role := range platform.SignedServices(m) {
			if err = c.policyProbe(ctx, role, m.Images[role], accepted); err != nil {
				return err
			}
			if err = c.policyProbe(ctx, role, m.Images["backend"], expected); err != nil {
				return err
			}
		}
		for _, pair := range [][2]string{{"api", "backend"}, {"public", "backend"}, {"frontend", "frontend"}, {"clamav", "clamav"}} {
			if err = c.policyProbe(ctx, pair[0], m.Images[pair[1]], accepted); err != nil {
				return err
			}
		}
	}
	// Swap signed roles so the test exercises the pin check without
	// fetching an unknown image or contacting an attacker-controlled registry.
	for _, pair := range [][2]string{{"api", "frontend"}, {"public", "frontend"}, {"frontend", "backend"}, {"clamav", "backend"}, {"api", "clamav"}} {
		if err := c.policyProbe(ctx, pair[0], manifests[0].Images[pair[1]], expected); err != nil {
			return err
		}
	}
	return nil
}

func (c *Client) ImagePolicy(ctx context.Context, controllerNS string, enforce, check bool, approval string, manifests ...*release.Manifest) (ComponentPlan, error) {
	component, err := platform.ImagePolicy(c.target.Namespace, enforce, manifests...)
	if err != nil {
		return ComponentPlan{}, err
	}
	if !label.MatchString(controllerNS) {
		return ComponentPlan{}, errors.New("provide --controller-namespace for the pinned Kyverno controller")
	}
	gate := func(op context.Context, report ComponentPlan) error {
		deployments, err := c.observe(op, "deployments", true)
		if err != nil {
			return err
		}
		found := false
		for _, d := range deployments {
			meta := d.Metadata
			if meta.Namespace == controllerNS && d.kyvernoAdmission() && d.controllerVersion("kyverno", "kyverno") == platform.KyvernoVersion && d.ready("Available") {
				found = true
			}
		}
		if !found {
			return errors.New("require an available Kyverno " + platform.KyvernoVersion + " admission controller")
		}
		if check {
			return c.checkImagePolicy(op, component, enforce, manifests)
		}
		if enforce && report.Changes[0].Action != "unchanged" {
			audit, e := platform.ImagePolicy(c.target.Namespace, false, manifests...)
			if e != nil {
				return e
			}
			if e = c.checkImagePolicy(op, audit, false, manifests); e != nil {
				return errors.Join(errors.New("enforcement requires verified audit results"), e)
			}
		}
		return nil
	}
	return c.guardedComponent(ctx, component, approval, gate)
}
