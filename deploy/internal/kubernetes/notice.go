package kubernetes

import (
	"context"
	"errors"
)

// NotifyUpdate runs only the installed server, never a downloaded image.
func (c *Client) NotifyUpdate(ctx context.Context, revision, digest string, notice []byte) error {
	if err := c.verify(ctx); err != nil {
		return err
	}
	live, err := c.Release(ctx)
	if err != nil || live["revision"] != revision || live["inventory"] != digest {
		return errors.New("update notice target differs from installed release")
	}
	_, err = c.run(ctx, notice, "exec", "-i", "deployment/api", "--", "kaede", "notify-update")
	return err
}
