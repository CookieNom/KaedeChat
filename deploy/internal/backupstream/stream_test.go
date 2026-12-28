package backupstream

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"io"
	"testing"
)

func TestReceive(t *testing.T) {
	body := bytes.Repeat([]byte{0, 1, 2, 3}, 85)
	frame := append(bytes.Clone(body), fmt.Appendf(nil, "%020d%x", len(body), sha256.Sum256(body))...)
	for _, chunk := range []int{1, 17, trailer, len(frame)} {
		var dst bytes.Buffer
		err := Receive(&dst, func(w io.Writer) error {
			remaining := frame
			for len(remaining) > 0 {
				n, err := w.Write(remaining[:min(chunk, len(remaining))])
				if err != nil {
					return err
				}
				remaining = remaining[n:]
			}
			return nil
		})
		if err != nil || !bytes.Equal(dst.Bytes(), body) {
			t.Fatalf("frame size %d: %v", chunk, err)
		}
	}
	corrupt := bytes.Clone(frame)
	corrupt[7] ^= 1
	for _, bad := range [][]byte{body, frame[:len(frame)-1], corrupt} {
		if err := Receive(io.Discard, func(w io.Writer) error { _, err := w.Write(bad); return err }); err == nil {
			t.Fatal("accepted a damaged stream with successful producer exit")
		}
	}
}
