package kubernetes

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"time"
)

const leaseName = "kaede-deployment"
const lifetime = 90 * time.Second
const microTime = "2006-01-02T15:04:05.000000Z07:00"

type leaseOwnerKey struct{}

var errLeaseLost = errors.New("deployment lease lost")
var errClusterChanged = errors.New("cluster identity differs from setup")

type lease struct {
	APIVersion string `json:"apiVersion"`
	Kind       string `json:"kind"`
	Metadata   struct {
		Name      string `json:"name"`
		Namespace string `json:"namespace"`
		Version   string `json:"resourceVersion,omitempty"`
	} `json:"metadata"`
	Spec struct {
		Holder   string `json:"holderIdentity"`
		Duration int    `json:"leaseDurationSeconds"`
		Renew    string `json:"renewTime"`
	} `json:"spec"`
}

func (c *Client) changeLease(ctx context.Context, owner string, acquiring, releasing bool) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	var l lease
	found, err := c.get(ctx, "lease.coordination.k8s.io", leaseName, &l)
	if err != nil {
		return err
	}
	now := time.Now().UTC().Truncate(time.Microsecond)
	verb := "create"
	if found {
		if l.Spec.Holder == "manage.py" {
			return fmt.Errorf("%w: legacy manage.py deployment holds the namespace, check the old updater before adoption", errLeaseLost)
		}
		renewed, parseErr := time.Parse(microTime, l.Spec.Renew)
		if l.Metadata.Version == "" || l.Metadata.Namespace != c.target.Namespace || l.Metadata.Name != leaseName || l.Spec.Duration != int(lifetime/time.Second) || parseErr != nil {
			return fmt.Errorf("%w: unrecognized lease", errLeaseLost)
		}
		active := now.Before(renewed.Add(lifetime))
		if acquiring && l.Spec.Holder != "" && active {
			return errors.New("another operation holds the deployment lease")
		}
		if !acquiring && (!active || l.Spec.Holder != owner) {
			return errLeaseLost
		}
		verb = "replace"
	} else if !acquiring {
		return fmt.Errorf("%w: lease disappeared", errLeaseLost)
	}
	l.APIVersion = "coordination.k8s.io/v1"
	l.Kind = "Lease"
	l.Metadata.Name = leaseName
	l.Metadata.Namespace = c.target.Namespace
	l.Spec.Holder = owner
	if releasing {
		l.Spec.Holder = ""
	}
	l.Spec.Duration = int(lifetime / time.Second)
	l.Spec.Renew = now.Format(microTime)
	raw, err := json.Marshal(l)
	if err != nil {
		return err
	}
	// A racing writer makes replace fail through resourceVersion. Never force it.
	_, err = c.run(ctx, raw, verb, "-f", "-")
	return err
}

// Retry transient API failures, leaving a quarter of the last confirmed
// lease for shutdown. A different owner or cluster cancels immediately.
func (c *Client) renewLease(ctx context.Context, owner string, deadline time.Time) error {
	for {
		if !time.Now().Before(deadline) {
			return errLeaseLost
		}
		attempt, cancel := context.WithDeadline(ctx, deadline)
		err := c.changeLease(attempt, owner, false, false)
		cancel()
		if err == nil || errors.Is(err, errLeaseLost) || errors.Is(err, errClusterChanged) {
			return err
		}
		if time.Until(deadline) <= time.Second {
			return err
		}
		select {
		case <-ctx.Done():
			return context.Cause(ctx)
		case <-time.After(time.Second):
		}
	}
}

type startedDeployment struct{ Name, UID string }

func (c *Client) scaleOriginal(ctx context.Context, target startedDeployment, replicas string) error {
	var live deployment
	if ok, err := c.get(ctx, "deployment", target.Name, &live); err != nil || !ok || target.UID == "" || live.Metadata.UID != target.UID || live.Metadata.ResourceVersion == "" {
		return errors.New("cannot confirm original deployment")
	}
	args := []string{"scale", "deployment/" + target.Name, "--replicas=" + replicas, "--resource-version=" + live.Metadata.ResourceVersion}
	if replicas != "0" {
		args = append(args, "--current-replicas=0")
	}
	return c.change(ctx, args...)
}

// Failure cleanup can outlive a cancelled rollout, but it must never
// scale another holder's writers. Require a fresh resourceVersion-checked
// renewal and finish the whole pass well within its lifetime.
func (c *Client) fenceStarted(ctx context.Context, started []startedDeployment) error {
	if len(started) == 0 {
		return nil
	}
	owner, _ := ctx.Value(leaseOwnerKey{}).(string)
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), lifetime/2)
	defer cancel()
	var failed error
	if owner == "" {
		failed = errLeaseLost
	} else {
		failed = c.renewLease(cleanup, owner, time.Now().Add(10*time.Second))
	}
	var result error
	for i := len(started) - 1; i >= 0; i-- {
		name := started[i].Name
		err := failed
		if err == nil {
			err = c.scaleOriginal(cleanup, started[i], "0")
		}
		if err != nil {
			result = errors.Join(result, fmt.Errorf("could not fence deployment/%s: %w", name, err))
		}
	}
	return result
}

// WithLease passes the operation's identity to bounded failure cleanup.
func (c *Client) WithLease(ctx context.Context, work func(context.Context) error) error {
	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	owner := hex.EncodeToString(nonce)
	acquired := time.Now()
	if err := c.changeLease(ctx, owner, true, false); err != nil {
		return err
	}
	op, cancel := context.WithCancelCause(context.WithValue(ctx, leaseOwnerKey{}, owner))
	defer cancel(nil)
	done := make(chan struct{})
	go func() {
		defer close(done)
		last := acquired
		for {
			select {
			case <-op.Done():
				return
			case <-time.After(time.Until(last.Add(lifetime / 4))):
				started := time.Now()
				if err := c.renewLease(op, owner, last.Add(3*lifetime/4)); err != nil {
					cancel(err)
					return
				}
				last = started
			}
		}
	}()
	err := work(op)
	cause := context.Cause(op)
	cancel(nil)
	<-done
	cleanup, stop := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
	defer stop()
	return errors.Join(err, cause, c.changeLease(cleanup, owner, false, true))
}
