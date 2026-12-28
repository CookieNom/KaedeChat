package main

import (
	"encoding/json"
	"fmt"
	"strings"

	"github.com/CookieNom/KaedeChat/deploy/internal/infra"
	p "github.com/pulumi/pulumi/sdk/v3/go/pulumi"
)

type storageRole struct {
	p.CustomResourceState
	ARN  p.StringOutput `pulumi:"arn"`
	Name p.StringOutput `pulumi:"name"`
}

// Use an add-on-owned association so deleting the driver retires its access.
// Keep volume permissions off the shared EC2 worker role.
func storage(ctx *p.Context, r infra.Request, provider *awsProvider, cluster *managedCluster, labels p.StringMap) error {
	const account = "ebs-csi-controller-sa"
	parts := strings.Split(r.EKSRole, ":")
	if len(parts) != 6 || len(parts[4]) != 12 {
		return fmt.Errorf("expected EKS creation role ARN")
	}
	clusterARN := fmt.Sprintf("arn:aws:eks:%s:%s:cluster/%s", r.Region, parts[4], r.Stack)
	trust, err := json.Marshal(map[string]any{"Version": "2012-10-17", "Statement": []any{map[string]any{
		"Effect": "Allow", "Principal": map[string]string{"Service": "pods.eks.amazonaws.com"},
		"Action": []string{"sts:AssumeRole", "sts:TagSession"},
		"Condition": map[string]any{"StringEquals": map[string]string{
			"aws:RequestTag/eks-cluster-arn":            clusterARN,
			"aws:RequestTag/kubernetes-namespace":       "kube-system",
			"aws:RequestTag/kubernetes-service-account": account,
		}},
	}}})
	if err != nil {
		return err
	}
	options := []p.ResourceOption{p.Provider(provider), p.Version(infra.Plugins["aws"]), p.Protect(true)}
	var role storageRole
	if err = ctx.RegisterResource("aws:iam/role:Role", r.Stack+"-ebs", p.Map{"name": p.String(r.Stack + "-ebs"), "assumeRolePolicy": p.String(trust), "tags": labels}, &role, options...); err != nil {
		return err
	}
	var attachment, agent, driver resource
	if err = ctx.RegisterResource("aws:iam/rolePolicyAttachment:RolePolicyAttachment", r.Stack+"-ebs-policy", p.Map{
		"role": role.Name, "policyArn": p.String("arn:aws:iam::aws:policy/AmazonEBSCSIDriverPolicyV2"),
	}, &attachment, options...); err != nil {
		return err
	}
	addon := func(name, version string) p.Map {
		return p.Map{"addonName": p.String(name), "addonVersion": p.String(version), "clusterName": p.String(r.Stack), "tags": labels}
	}
	if err = ctx.RegisterResource("aws:eks/addon:Addon", r.Stack+"-identity", addon("eks-pod-identity-agent", r.IdentityVersion), &agent, append(options, p.DependsOn([]p.Resource{cluster}))...); err != nil {
		return err
	}
	inputs := addon("aws-ebs-csi-driver", r.EBSVersion)
	inputs["podIdentityAssociations"] = p.Array{p.Map{"roleArn": role.ARN, "serviceAccount": p.String(account)}}
	return ctx.RegisterResource("aws:eks/addon:Addon", r.Stack+"-storage", inputs, &driver, append(options, p.DependsOn([]p.Resource{&agent, &attachment}))...)
}
