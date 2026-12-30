package backup

import (
	"archive/tar"
	"bufio"
	"bytes"
	"compress/zlib"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"strings"
)

// Run the same checks during capture and decryption. Never spool a plaintext
// dump just to validate it, or allow a successful short producer to publish.
func checkedComponent(name string, dst io.Writer, produce producer) error {
	var validate func(io.Reader) error
	switch name {
	case "postgres.dump":
		validate = checkDump
	case "dragonfly.tar":
		validate = checkBroker
	case "objects.bin":
		validate = checkObjects
	default:
		return produce(dst)
	}
	r, w := io.Pipe()
	result := make(chan error, 1)
	go func() {
		err := validate(r)
		_ = r.CloseWithError(err)
		result <- err
	}()
	err := produce(io.MultiWriter(w, dst))
	_ = w.CloseWithError(err)
	validation := <-result
	if err != nil {
		return fmt.Errorf("capture or read %s: %w", name, err)
	}
	if validation != nil {
		return fmt.Errorf("validate %s: %w", name, validation)
	}
	return nil
}

func checkObjects(input io.Reader) error {
	r := bufio.NewReaderSize(input, block)
	for range 3 {
		bucket := ""
		for {
			line, err := r.ReadSlice('\n')
			var fields []json.RawMessage
			if err != nil || json.Unmarshal(line, &fields) != nil || (len(fields) != 1 && len(fields) != 4) {
				return invalid
			}
			var name string
			if json.Unmarshal(fields[0], &name) != nil || name == "" || bucket != "" && bucket != name {
				return invalid
			}
			bucket = name
			if len(fields) == 1 {
				break
			}
			var key string
			var size int64
			var metadata map[string]string
			if json.Unmarshal(fields[1], &key) != nil || key == "" || json.Unmarshal(fields[2], &size) != nil || size < 0 || string(fields[2]) == "null" || json.Unmarshal(fields[3], &metadata) != nil || metadata == nil {
				return invalid
			}
			for _, part := range strings.Split(key, "/") {
				if part == "." || part == ".." {
					return invalid
				}
			}
			h := sha256.New()
			var sum [sha256.Size]byte
			if _, err = io.CopyN(h, r, size); err != nil {
				return invalid
			}
			if _, err = io.ReadFull(r, sum[:]); err != nil || !bytes.Equal(sum[:], h.Sum(nil)) {
				return invalid
			}
		}
	}
	if _, err := r.ReadByte(); err != io.EOF {
		return invalid
	}
	return nil
}

func checkQueueInventory(data []byte, logical bool) error {
	var inventory map[string]json.RawMessage
	if json.Unmarshal(data, &inventory) != nil || inventory == nil {
		return invalid
	}
	// Native snapshots used to store the bare stream map. Only new
	// snapshots wrap it with a fingerprint. Logical copies verify DUMP.
	if raw, ok := inventory["sha256"]; ok {
		var digest string
		if logical || len(inventory) != 2 || json.Unmarshal(raw, &digest) != nil ||
			len(digest) != sha256.Size*2 || strings.Trim(digest, "0123456789abcdef") != "" {
			return invalid
		}
		var streams map[string]json.RawMessage
		if json.Unmarshal(inventory["streams"], &streams) != nil || streams == nil {
			return invalid
		}
		inventory = streams
	}
	for key, raw := range inventory {
		var row []json.RawMessage
		var length *int64
		var groups []json.RawMessage
		if !strings.HasPrefix(key, "taskiq") || json.Unmarshal(raw, &row) != nil || len(row) != 2 ||
			json.Unmarshal(row[0], &length) != nil || length == nil || *length < 0 ||
			json.Unmarshal(row[1], &groups) != nil || groups == nil {
			return invalid
		}
	}
	return nil
}

func checkBroker(input io.Reader) error {
	// archive/tar accepts clean EOF at a header boundary. Require the
	// producer's complete two-block terminator even at such a boundary.
	counted := &io.LimitedReader{R: input, N: 1 << 62}
	tr := tar.NewReader(counted)
	seen := map[string]bool{}
	logical, ended, keys := false, false, 0
	for {
		before := counted.N
		h, err := tr.Next()
		if err == io.EOF {
			if before-counted.N < 1024 {
				return invalid
			}
			break
		}
		if err != nil || h.Typeflag != tar.TypeReg || h.Size <= 0 || seen[h.Name] || len(seen) > 65536 {
			return invalid
		}
		if logical {
			if ended {
				return invalid
			}
			if h.Name == "end" {
				if h.Size > 23 {
					return invalid
				}
				data, err := io.ReadAll(tr)
				if err != nil || string(data) != fmt.Sprint(keys) {
					return invalid
				}
				ended = true
				continue
			}
			var prefix [12]byte
			if h.Name != fmt.Sprintf("key-%d", keys) {
				return invalid
			}
			if _, err = io.ReadFull(tr, prefix[:]); err != nil {
				return invalid
			}
			size := int64(binary.BigEndian.Uint32(prefix[:4]))
			payload := h.Size - 12 - size
			if size > 1<<20 || payload <= 10 || payload > 512<<20 {
				return invalid
			}
			keys++
			continue
		}
		if h.Name == "logical-v1.json" {
			if len(seen) != 0 {
				return invalid
			}
			logical = true
		}
		seen[h.Name] = true
		switch h.Name {
		case "queues.json", "logical-v1.json":
			if h.Size >= 16<<20 {
				return invalid
			}
			data, err := io.ReadAll(tr)
			if err != nil || checkQueueInventory(data, logical) != nil {
				return invalid
			}
		case "dump-summary.dfs", "dump.rdb":
		default:
			if !strings.HasPrefix(h.Name, "dump-") || !strings.HasSuffix(h.Name, ".dfs") {
				return invalid
			}
			id := strings.TrimSuffix(strings.TrimPrefix(h.Name, "dump-"), ".dfs")
			if id == "" || strings.Trim(id, "0123456789") != "" {
				return invalid
			}
		}
		if _, err = io.Copy(io.Discard, tr); err != nil {
			return invalid
		}
	}
	if logical && !ended || !logical && (!seen["queues.json"] || (!seen["dump-summary.dfs"] && !seen["dump.rdb"])) {
		return invalid
	}
	// Python's streaming tar writer pads the final record to 10 KiB.
	padding, err := io.ReadAll(io.LimitReader(input, 10241))
	if err != nil || len(padding) > 10240 || len(bytes.Trim(padding, "\x00")) != 0 {
		return invalid
	}
	return nil
}

// PostgreSQL 16 custom archives use signed-magnitude integers and a table
// of contents listing every expected data block. See pg_backup_archiver.c
// and pg_backup_custom.c in the pinned major version.
type dumpReader struct{ *bufio.Reader }

func (r dumpReader) integer() (int64, error) {
	var b [5]byte
	if _, err := io.ReadFull(r, b[:]); err != nil || b[0] > 1 {
		return 0, invalid
	}
	n := int64(binary.LittleEndian.Uint32(b[1:]))
	if b[0] == 1 {
		n = -n
	}
	return n, nil
}

// A negative count consumes the dependency list through its null terminator.
func (r dumpReader) skipStrings(count int) error {
	for i := 0; i < count || count < 0; i++ {
		n, err := r.integer()
		if err != nil || n < -1 {
			return invalid
		}
		if n == -1 {
			if count < 0 {
				return nil
			}
			continue
		}
		if _, err = io.CopyN(io.Discard, r, n); err != nil {
			return invalid
		}
	}
	return nil
}

// Each compressed stream is split across length-prefixed chunks.
type dumpChunks struct {
	dumpReader
	left int64
	done bool
}

func (c *dumpChunks) Read(p []byte) (int, error) {
	if c.done {
		return 0, io.EOF
	}
	if c.left == 0 {
		n, err := c.integer()
		if err != nil || n < 0 {
			return 0, invalid
		}
		if n == 0 {
			c.done = true
			return 0, io.EOF
		}
		c.left = n
	}
	n, err := c.Reader.Read(p[:min(int64(len(p)), c.left)])
	c.left -= int64(n)
	if err == io.EOF {
		return n, io.ErrUnexpectedEOF
	}
	return n, err
}
func (r dumpReader) data() error {
	chunks := &dumpChunks{dumpReader: r}
	buf := bufio.NewReader(chunks)
	stream, err := zlib.NewReader(buf)
	if err != nil {
		return invalid
	}
	_, err = io.Copy(io.Discard, stream)
	if stream.Close() != nil || err != nil {
		return invalid
	}
	if _, err = buf.ReadByte(); err != io.EOF {
		return invalid
	}
	return nil
}
func checkDump(input io.Reader) error {
	r := dumpReader{bufio.NewReader(input)}
	// PGDMP, archive 1.15.0, 4-byte integers, 8-byte offsets, custom format, zlib.
	var head [12]byte
	if _, err := io.ReadFull(r, head[:]); err != nil || string(head[:]) != "PGDMP\x01\x0f\x00\x04\x08\x01\x01" {
		return invalid
	}
	for range 7 {
		if _, err := r.integer(); err != nil {
			return invalid
		}
	}
	if r.skipStrings(3) != nil {
		return invalid
	}
	count, err := r.integer()
	if err != nil || count <= 0 || count > 1<<20 {
		return invalid
	}
	expected := map[int64]bool{}
	for range count {
		id, e := r.integer()
		data, err := r.integer()
		if e != nil || err != nil || id <= 0 || data < 0 || data > 1 || r.skipStrings(4) != nil {
			return invalid
		}
		if _, err = r.integer(); err != nil || r.skipStrings(8) != nil || r.skipStrings(-1) != nil {
			return invalid
		}
		if _, err = r.Discard(9); err != nil {
			return invalid
		}
		if data == 1 {
			if expected[id] {
				return invalid
			}
			expected[id] = true
		}
	}
	if len(expected) == 0 {
		return invalid
	}
	for len(expected) > 0 {
		kind, err := r.ReadByte()
		if err != nil {
			return invalid
		}
		id, err := r.integer()
		if err != nil || !expected[id] {
			return invalid
		}
		delete(expected, id)
		switch kind {
		case 1:
			if r.data() != nil {
				return invalid
			}
		case 3:
			for {
				oid, err := r.integer()
				if err != nil {
					return invalid
				}
				if oid == 0 {
					break
				}
				if r.data() != nil {
					return invalid
				}
			}
		default:
			return invalid
		}
	}
	if _, err = r.ReadByte(); err != io.EOF {
		return invalid
	}
	return nil
}
