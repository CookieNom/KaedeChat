package kubernetes

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"
)

const leaseName = "kaede-deployment"
const lifetime = 90 * time.Second
const microTime = "2006-01-02T15:04:05.000000Z07:00"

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
		renewed, parseErr := time.Parse(microTime, l.Spec.Renew)
		if l.Metadata.Version == "" || l.Metadata.Namespace != c.target.Namespace || l.Metadata.Name != leaseName || l.Spec.Duration != int(lifetime/time.Second) || parseErr != nil {
			return errors.New("unrecognized deployment lease")
		}
		active := now.Before(renewed.Add(lifetime))
		if acquiring && l.Spec.Holder != "" && active {
			return errors.New("another operation holds the deployment lease")
		}
		if !acquiring && (!active || l.Spec.Holder != owner) {
			return errors.New("deployment lease lost")
		}
		verb = "replace"
	} else if !acquiring {
		return errors.New("deployment lease disappeared")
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

// WithLease cancels work immediately on failed renewal. All subprocesses must
// use the supplied context. Release never deletes another operator's Lease.
func (c *Client) WithLease(ctx context.Context, work func(context.Context) error) error {
	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	owner := hex.EncodeToString(nonce)
	if err := c.changeLease(ctx, owner, true, false); err != nil {
		return err
	}
	op, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	done := make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(lifetime / 4)
		defer ticker.Stop()
		for {
			select {
			case <-op.Done():
				return
			case <-ticker.C:
				r, stop := context.WithTimeout(op, lifetime/4)
				err := c.changeLease(r, owner, false, false)
				stop()
				if err != nil {
					cancel(err)
					return
				}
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
