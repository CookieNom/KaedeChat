package kubernetes

import (
	"context"
	"errors"
	"strconv"
)

// LogTail returns private input for the operator's structured log filter.
func (c *Client) LogTail(ctx context.Context, service string, tail int) ([]byte, error) {
	if !label.MatchString(service) || tail < 1 || tail > 1000 {
		return nil, errors.New("invalid log request")
	}
	if err := c.verify(ctx); err != nil {
		return nil, err
	}
	return c.run(ctx, nil, "logs", "--selector=app="+service+",app.kubernetes.io/part-of=kaede",
		"--container="+service, "--tail="+strconv.Itoa(tail), "--timestamps", "--limit-bytes=1048576")
}
