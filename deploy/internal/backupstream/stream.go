// Package backupstream checks each stream against the producer's
// byte count and digest before the encrypted archive can be published.
package backupstream

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
)

// Dump runs only the installer's pg_dump command. Use named pipes instead of
// staging a plaintext dump or relying on shell-specific pipefail behavior.
func Dump(args []string) []string {
	const script = `umask 077
d=$(mktemp -d)
trap 'rm -f "$d/feed" "$d/hash" "$d/count" "$d/size" "$d/sum"; rmdir "$d"' EXIT
mkfifo "$d/feed" "$d/hash" "$d/count"
sha256sum <"$d/hash" >"$d/sum" & hash=$!
wc -c <"$d/count" >"$d/size" & count=$!
tee "$d/hash" "$d/count" <"$d/feed" & copy=$!
"$@" >"$d/feed"
wait "$copy"
wait "$hash"
wait "$count"
read -r size <"$d/size"
read -r sum rest <"$d/sum"
printf '%020d%s' "$size" "$sum"`
	return append([]string{"sh", "-ec", script, "kaede-dump"}, args...)
}

const trailer = 20 + 2*sha256.Size

type receiver struct {
	tail []byte
	out  io.Writer
	size int64
}

func (r *receiver) Write(data []byte) (int, error) {
	n := len(data)
	flush := len(r.tail) + n - trailer
	if flush > 0 {
		old := min(flush, len(r.tail))
		if _, err := r.out.Write(r.tail[:old]); err != nil {
			return 0, err
		}
		r.tail = append(r.tail[:0], r.tail[old:]...)
		if flush > old {
			if _, err := r.out.Write(data[:flush-old]); err != nil {
				return 0, err
			}
			data = data[flush-old:]
		}
		r.size += int64(flush)
	}
	r.tail = append(r.tail, data...)
	return n, nil
}

// Receive strips the fixed-width trailer even when it spans transport frames.
func Receive(dst io.Writer, send func(io.Writer) error) error {
	h := sha256.New()
	r := &receiver{out: io.MultiWriter(h, dst)}
	if err := send(r); err != nil {
		return err
	}
	if r.size == 0 || !bytes.Equal(r.tail, []byte(fmt.Sprintf("%020d%x", r.size, h.Sum(nil)))) {
		return errors.New("recovery stream ended without a matching producer count and digest")
	}
	return nil
}
