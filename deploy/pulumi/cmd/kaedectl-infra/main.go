// Command kaedectl-infra is both the Automation API driver and the
// precompiled Pulumi language program for the selected immutable project.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	projects "github.com/CookieNom/KaedeChat/deploy/pulumi"
	"github.com/pulumi/pulumi/sdk/v3/go/auto"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optpreview"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optup"
	"github.com/pulumi/pulumi/sdk/v3/go/common/apitype"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

func main() {
	// Let the packaging job prove that the signed helper's actual, embedded
	// projects and plugin selection match the separately staged executables.
	if len(os.Args) == 2 && os.Args[1] == "--assets" {
		if len(projects.Provision) == 0 || len(projects.Platform) == 0 {
			os.Exit(1)
		}
		assets := map[string]bool{}
		for _, provider := range infra.Providers {
			for _, stage := range []string{"provision", "platform"} {
				for name := range infra.Assets(infra.Request{Provider: provider.ID, Stage: stage}) {
					assets[name] = true
				}
			}
		}
		if json.NewEncoder(os.Stdout).Encode(assets) != nil {
			os.Exit(1)
		}
		return
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt)
	defer cancel()
	if execute(ctx) != nil {
		// SDK and provider errors can contain credentials, manifests or stack state.
		fmt.Fprintln(os.Stderr, "Infrastructure operation stopped. Reconcile the selected stack before retrying.")
		os.Exit(1)
	}
}

var invalid = errors.New("invalid or blocked infrastructure operation")

func execute(ctx context.Context) error {
	if os.Getenv("PULUMI_MONITOR") != "" {
		raw, err := os.ReadFile(os.Getenv("KAEDE_INFRA_INPUT"))
		var input infra.Input
		if err != nil || infra.Decode(raw, &input) != nil {
			return invalid
		}
		review, err := input.Review()
		if err != nil || len(review.Blockers) > 0 {
			return invalid
		}
		return p.RunErr(func(ctx *p.Context) error {
			if ctx.Project() != "kaede-"+input.Request.Stage || ctx.Stack() != input.Request.Stack {
				return invalid
			}
			switch input.Request.Stage {
			case "provision":
				return provision(ctx, input.Request)
			case "platform":
				return platform(ctx, input)
			}
			return invalid
		})
	}
	var run infra.Run
	data, err := io.ReadAll(io.LimitReader(os.Stdin, (1<<20)+1))
	if err != nil || infra.Decode(data, &run) != nil {
		return invalid
	}
	result, err := run.Input.Review()
	if err != nil || len(result.Blockers) > 0 || run.Release == "" {
		return invalid
	}
	root, err := os.Getwd()
	if err != nil {
		return err
	}
	stage := run.Input.Request.Stage
	project := projects.Provision
	switch stage {
	case "platform":
		project = projects.Platform
	case "provision":
	default:
		return invalid
	}
	dir := filepath.Join(root, stage)
	if err = os.Mkdir(dir, 0700); err != nil {
		return err
	}
	if err = os.WriteFile(filepath.Join(dir, "Pulumi.yaml"), project, 0600); err != nil {
		return err
	}
	inputPath := filepath.Join(dir, "input.json")
	input, err := json.Marshal(run.Input)
	if err != nil {
		return err
	}
	if err = os.WriteFile(inputPath, input, 0600); err != nil {
		return err
	}
	backend := os.Getenv("PULUMI_BACKEND_URL")
	u, err := url.Parse(backend)
	if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return invalid
	}
	switch u.Scheme {
	case "file":
		if !filepath.IsAbs(u.Path) || u.Host != "" {
			return invalid
		}
	case "s3", "https":
		if u.Host == "" {
			return invalid
		}
	default:
		return invalid
	}
	cli, err := auto.NewPulumiCommand(&auto.PulumiCommandOptions{Root: root})
	if err != nil || cli.Version().String() != infra.PulumiVersion {
		return invalid
	}
	// The stack and external backend are selected explicitly. A preview may
	// never create a stack or log into a different backend.
	stack, err := auto.SelectStackLocalSource(ctx, run.Input.Request.Stack, dir, auto.Pulumi(cli), auto.PulumiHome(root), auto.EnvVars(map[string]string{"KAEDE_INFRA_INPUT": inputPath}))
	if err != nil {
		return err
	}
	if _, err = stack.RefreshConfig(ctx); err != nil {
		return err
	}
	plan := filepath.Join(dir, "preview.json")
	preview, err := stack.Preview(ctx, optpreview.Plan(plan), optpreview.SuppressOutputs(), optpreview.Color("never"))
	if err != nil {
		return err
	}
	raw, err := os.ReadFile(plan)
	if err != nil {
		return err
	}
	result.Digest, err = reviewPlan(raw, result.Digest, backend, run.Release)
	if err != nil {
		return err
	}
	result.Changes = map[string]int{}
	for action, count := range preview.ChangeSummary {
		if action != apitype.OpCreate && action != apitype.OpSame {
			return invalid
		}
		result.Changes[string(action)] = count
	}
	if run.Approval != "" {
		if run.Approval != result.Digest {
			return invalid
		}
		up, err := stack.Up(ctx, optup.Plan(plan), optup.SuppressOutputs())
		if err != nil {
			return err
		}
		if stage == "provision" && run.Input.Request.Provider != "aws" {
			if err = verifyOutput(up.Outputs, run.Input); err != nil {
				return err
			}
		}
		result.Applied = true
	}
	return json.NewEncoder(os.Stdout).Encode(result)
}

func verifyOutput(out auto.OutputMap, in infra.Input) error {
	raw, ok := out["inventory"].Value.(string)
	ids, hasIDs := out["instances"].Value.(map[string]any)
	if !ok || !hasIDs || len(ids) != len(in.Request.Resources) {
		return invalid
	}
	var nodes []infra.Node
	if infra.Decode([]byte(raw), &nodes) != nil {
		return invalid
	}
	for _, n := range nodes {
		if id, ok := ids[n.Name].(string); !ok || id == "" {
			return invalid
		}
	}
	expected, _ := json.Marshal(in.Request.Resources)
	if string(expected) != raw {
		return invalid
	}
	in.Request.Resources = nodes
	_, err := in.Review()
	return err
}

// Re-preview every apply. Pin the selected backend, release, request,
// observations, resource identities and provider goals. Exclude Pulumi's
// fresh per-preview seeds, timestamps and advisory output predictions.
func reviewPlan(raw []byte, digest, backend, release string) (string, error) {
	var wrapped apitype.VersionedDeploymentPlan
	if json.Unmarshal(raw, &wrapped) != nil {
		return "", invalid
	}
	if len(wrapped.Plan) > 0 {
		if wrapped.Version != 1 {
			return "", invalid
		}
		raw = wrapped.Plan
	}
	var plan apitype.DeploymentPlanV1
	if json.Unmarshal(raw, &plan) != nil || len(plan.ResourcePlans) == 0 {
		return "", invalid
	}
	for urn, res := range plan.ResourcePlans {
		if res.Goal == nil || len(res.Steps) == 0 {
			return "", invalid
		}
		for _, op := range res.Steps {
			if op != apitype.OpCreate && op != apitype.OpSame {
				return "", invalid
			}
		}
		if !strings.HasPrefix(string(res.Goal.Type), "pulumi:") && !res.Goal.Protect {
			return "", invalid
		}
		res.Seed = nil
		res.Outputs = nil
		plan.ResourcePlans[urn] = res
	}
	data, err := json.Marshal([]any{digest, backend, release, plan.ResourcePlans, plan.Config})
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", sha256.Sum256(data)), nil
}
