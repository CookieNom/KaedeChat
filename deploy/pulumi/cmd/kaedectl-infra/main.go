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
	"os"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"syscall"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	projects "github.com/CookieNom/KaedeChat/deploy/pulumi"
	"github.com/pulumi/pulumi/sdk/v3/go/auto"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optpreview"
	"github.com/pulumi/pulumi/sdk/v3/go/auto/optup"
	"github.com/pulumi/pulumi/sdk/v3/go/common/apitype"
	resprop "github.com/pulumi/pulumi/sdk/v3/go/common/resource"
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
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	defer cancel()
	if err := execute(ctx); err != nil {
		if errors.Is(err, previewFailed) {
			os.Exit(infra.ExitPreviewFailed)
		}
		if errors.Is(err, blockedChange) {
			os.Exit(infra.ExitBlockedChange)
		}
		if errors.Is(err, pending) {
			os.Exit(infra.ExitPending)
		}
		if errors.Is(err, unverified) {
			fmt.Fprintln(os.Stderr, unverified)
			os.Exit(infra.ExitUnverified)
		}
		// SDK and provider errors can contain credentials, manifests or stack state.
		fmt.Fprintln(os.Stderr, "Infrastructure operation stopped. Reconcile the selected stack before retrying.")
		os.Exit(1)
	}
}

var pending = errors.New("unresolved Pulumi operations")
var previewFailed = errors.New("Pulumi preview failed")
var blockedChange = errors.New("operation outside create-only policy")
var unverified = errors.New("Infrastructure applied but outputs could not be verified. Inspect the existing stack before retrying.")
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
				if input.Request.Provider == "aws" {
					if err := ctx.RegisterResourceTransform(eksKubernetesProvider); err != nil {
						return err
					}
				}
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
	if !infra.ValidBackend(backend) {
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
	if err = prepareStack(ctx, &stack); err != nil {
		return err
	}
	plan := filepath.Join(dir, "preview.json")
	previewOptions, applyOptions := planOptions(plan, run.Input.Request)
	preview, err := stack.Preview(ctx, previewOptions...)
	if err != nil {
		return previewFailed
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
			return blockedChange
		}
		result.Changes[string(action)] = count
	}
	if run.Approval != "" {
		if run.Approval != result.Digest {
			return invalid
		}
		if err := checkPending(ctx, &stack); err != nil {
			return err
		}
		up, err := stack.Up(ctx, applyOptions...)
		if err != nil {
			return err
		}
		result.Applied = true
		if stage == "provision" && verifyOutput(up.Outputs, run.Input) != nil {
			// Provider updates succeeded. Avoid a blind retry and never
			// include provider data or credentials in diagnostics.
			return unverified
		}
	}
	return json.NewEncoder(os.Stdout).Encode(result)
}

// VM addresses can change outside Pulumi or appear after a guest agent starts.
// Re-read provider state in both the reviewed and applied plan.
// Refresh never bypasses the create/same-only gate or digest comparison.
func planOptions(plan string, request infra.Request) ([]optpreview.Option, []optup.Option) {
	preview := []optpreview.Option{optpreview.Plan(plan), optpreview.SuppressOutputs(), optpreview.Color("never")}
	apply := []optup.Option{optup.Plan(plan), optup.SuppressOutputs()}
	if request.Stage == "provision" && request.Provider != "aws" {
		preview = append(preview, optpreview.Refresh())
		apply = append(apply, optup.Refresh())
	}
	return preview, apply
}

const eksKubernetesSDK = "4.19.0"

// The EKS component registers its own Kubernetes provider from a remote
// language runtime. Override only its known SDK pin with the signed bundle
// version. An unexpected new SDK pin must be reviewed before use.
func eksKubernetesProvider(_ context.Context, args *p.ResourceTransformArgs) *p.ResourceTransformResult {
	if args.Type != "pulumi:providers:kubernetes" || strings.TrimPrefix(args.Opts.Version, "v") != eksKubernetesSDK {
		return nil
	}
	opts := args.Opts
	opts.Version = infra.Plugins["kubernetes"]
	return &p.ResourceTransformResult{Props: args.Props, Opts: opts}
}

// The Automation API Export method requests plaintext secrets. Use the
// encrypted CLI export and inspect only the operation list, even on a
// seemingly empty stack (the first create may have been interrupted).
func checkPending(ctx context.Context, stack *auto.Stack) error {
	w := stack.Workspace()
	var env []string
	if home := w.PulumiHome(); home != "" {
		env = append(env, "PULUMI_HOME="+home)
	}
	raw, _, _, err := w.PulumiCommand().Run(ctx, w.WorkDir(), nil, nil, nil, env,
		"stack", "export", "--stack", stack.Name())
	if err != nil {
		return invalid
	}
	var state struct {
		Version    int
		Deployment *struct {
			Pending []json.RawMessage `json:"pending_operations"`
		}
	}
	if json.Unmarshal([]byte(raw), &state) != nil || state.Version != apitype.DeploymentSchemaVersionCurrent || state.Deployment == nil {
		return invalid
	}
	if len(state.Deployment.Pending) != 0 {
		return pending
	}
	return nil
}

// A newly initialized stack has no deployment to refresh config from. Never
// treat an error reading an existing deployment as an empty configuration.
func prepareStack(ctx context.Context, stack *auto.Stack) error {
	info, err := stack.Info(ctx)
	if err != nil {
		return err
	}
	if !info.Current || info.UpdateInProgress {
		return invalid
	}
	if err := checkPending(ctx, stack); err != nil {
		return err
	}
	if info.LastUpdate == "" && info.ResourceCount != nil && *info.ResourceCount == 0 {
		return nil
	}
	_, err = stack.RefreshConfig(ctx)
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
		if len(res.Steps) == 0 {
			return "", invalid
		}
		for _, op := range res.Steps {
			if op != apitype.OpCreate && op != apitype.OpSame {
				return "", blockedChange
			}
		}
		if res.Goal == nil {
			return "", invalid
		}
		if !strings.HasPrefix(string(res.Goal.Type), "pulumi:") && !res.Goal.Protect {
			return "", invalid
		}
		// The EKS component registers dependencies concurrently. These URN
		// lists describe sets, unlike ordered provider inputs such as subnets.
		slices.Sort(res.Goal.Dependencies)
		for _, dependencies := range res.Goal.PropertyDependencies {
			slices.Sort(dependencies)
		}
		// Pulumi repeats the encrypted stack exports in goal.outputDiff as
		// well as state. They are predictions, never provisioning inputs.
		if res.Goal.Type == "pulumi:pulumi:Stack" {
			for _, field := range []string{"inventory", "connection"} {
				normalizePreviewSecret(res.Goal.OutputDiff.Adds[field])
				normalizePreviewSecret(res.Goal.OutputDiff.Updates[field])
			}
		}
		// The command provider marks connection inputs secret, giving the
		// same host a fresh ciphertext on every preview. The request digest
		// already binds the entire inventory (including user and host key).
		// Join stdin is a generated token from the preceding command. Keep
		// its dependency, the command and all other goal fields bound. Only
		// normalize the digest copy, never the plan passed to Pulumi.
		if res.Goal.Type == "command:remote:Command" {
			adds := res.Goal.InputDiff.Adds
			for _, field := range []string{"connection", "stdin"} {
				if field == "stdin" && !strings.HasPrefix(res.Goal.Name, "join-") {
					continue
				}
				normalizePreviewSecret(adds[field])
			}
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

func normalizePreviewSecret(value any) {
	envelope, _ := value.(map[string]any)
	ciphertext, _ := envelope["ciphertext"].(string)
	if len(envelope) == 2 && envelope[resprop.SigKey] == resprop.SecretSig && ciphertext != "" {
		envelope["ciphertext"] = ""
	}
}
