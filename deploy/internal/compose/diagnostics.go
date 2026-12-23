package compose

import (
	"context"
	"errors"
	"io"
	"slices"
	"strconv"
	"time"
)

// LogTail returns private input for the operator's structured log filter.
func (p *Project) LogTail(ctx context.Context, service string, tail int) ([]byte, error) {
	if !slices.Contains(p.Services, service) || tail < 1 || tail > 1000 {
		return nil, errors.New("service is unavailable or log request is invalid")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	cmd := p.Command(ctx, "logs", "--no-color", "--no-log-prefix", "--timestamps", "--tail", strconv.Itoa(tail), service)
	pipe, err := cmd.StdoutPipe()
	if err != nil || cmd.Start() != nil {
		return nil, errors.New("cannot read Compose logs")
	}
	const limit = 4 << 20
	data, err := io.ReadAll(io.LimitReader(pipe, limit+1))
	if err != nil || len(data) > limit {
		cancel()
		_ = cmd.Wait()
		return nil, errors.New("log response too large, reduce --tail")
	}
	if cmd.Wait() != nil {
		return nil, errors.New("cannot read Compose logs")
	}
	return data, nil
}
