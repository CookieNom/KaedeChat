package backup

import (
	"archive/tar"
	"bytes"
	"compress/zlib"
	"crypto/sha256"
	"encoding/binary"
	"io"
	"os"
	"strings"
	"testing"
)

func fixtureDump(t *testing.T) []byte {
	t.Helper()
	var out, body bytes.Buffer
	out.WriteString("PGDMP\x01\x0f\x00\x04\x08\x01\x01")
	number := func(n int) { out.WriteByte(0); _ = binary.Write(&out, binary.LittleEndian, uint32(n)) }
	for range 10 {
		number(0)
	}
	number(1)
	number(42)
	number(1)
	for range 13 {
		number(0)
	}
	out.Write([]byte{1, 1, 0, 0, 0})
	out.Write(make([]byte, 9))
	out.WriteByte(1)
	number(42)
	z := zlib.NewWriter(&body)
	z.Write([]byte("test data"))
	if err := z.Close(); err != nil {
		t.Fatal(err)
	}
	number(body.Len())
	out.Write(body.Bytes())
	number(0)
	return out.Bytes()
}

func fixtureBroker(t *testing.T) []byte {
	t.Helper()
	var out bytes.Buffer
	w := tar.NewWriter(&out)
	for _, f := range []struct{ name, data string }{{"queues.json", "{}"}, {"dump.rdb", "REDIS0011"}} {
		if err := w.WriteHeader(&tar.Header{Name: f.name, Size: int64(len(f.data)), Mode: 0600}); err != nil {
			t.Fatal(err)
		}
		if _, err := io.WriteString(w, f.data); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}

func fixtureObjects() []byte {
	var out bytes.Buffer
	out.WriteString("[\"attachments\",\"key\",1048576,{}]\n")
	body := bytes.Repeat([]byte("x"), block)
	sum := sha256.Sum256(body)
	out.Write(body)
	out.Write(sum[:])
	out.WriteString("[\"attachments\"]\n[\"derived\"]\n[\"remote\"]\n")
	return out.Bytes()
}

func TestShortComponents(t *testing.T) {
	for name, data := range map[string][]byte{"objects.bin": fixtureObjects(), "dragonfly.tar": fixtureBroker(t), "postgres.dump": fixtureDump(t)} {
		t.Run(name, func(t *testing.T) {
			if err := checkedComponent(name, io.Discard, bytesSource(data)); err != nil {
				t.Fatal(err)
			}
			cuts := []int{9, len(data) / 2, len(data) - 1}
			if name == "dragonfly.tar" {
				cuts = append(cuts, len(data)-1024)
			}
			for _, n := range cuts {
				if err := checkedComponent(name, io.Discard, bytesSource(data[:n])); err == nil {
					t.Fatalf("accepted %d of %d bytes", n, len(data))
				}
			}
		})
	}
}

func TestPostgresDump(t *testing.T) {
	path := os.Getenv("KAEDECTL_TEST_PG_DUMP")
	if path == "" {
		t.Skip("requires a disposable PostgreSQL 16 custom dump")
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if err = checkDump(f); err != nil {
		t.Fatal(err)
	}
}

func TestQueueInventory(t *testing.T) {
	const counts = `{"taskiq":[2,[["taskiq",1]]]}`
	current := `{"streams":` + counts + `,"sha256":"` + strings.Repeat("a", 64) + `"}`
	if checkQueueInventory([]byte(current), false) != nil || checkQueueInventory([]byte(counts), false) != nil ||
		checkQueueInventory([]byte(counts), true) != nil || checkQueueInventory([]byte(current), true) == nil {
		t.Fatal("incorrect native or logical queue format")
	}
	for _, bad := range []string{
		strings.Replace(current, counts, "null", 1),
		strings.Replace(current, "aaaa", "zzzz", 1),
		strings.Replace(current, "aaaa", "", 1),
		strings.Replace(current, "[2,", "[null,", 1),
		`{"streams":{}}`,
	} {
		if checkQueueInventory([]byte(bad), false) == nil {
			t.Fatal("accepted incomplete queue inventory", bad)
		}
	}
}

func TestLogicalBrokerFraming(t *testing.T) {
	record := make([]byte, 24)
	binary.BigEndian.PutUint32(record, 1)
	for _, tc := range []struct {
		name, key, end string
		valid          bool
	}{
		{"complete", "key-0", "1", true},
		{"missing footer", "key-0", "", false},
		{"wrong count", "key-0", "2", false},
		{"skipped key", "key-1", "1", false},
		{"native mix", "dump.rdb", "1", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var buf bytes.Buffer
			w := tar.NewWriter(&buf)
			add := func(name string, data []byte) {
				if err := w.WriteHeader(&tar.Header{Name: name, Size: int64(len(data))}); err != nil {
					t.Fatal(err)
				}
				if _, err := w.Write(data); err != nil {
					t.Fatal(err)
				}
			}
			add("logical-v1.json", []byte("{}"))
			add(tc.key, record)
			if tc.end != "" {
				add("end", []byte(tc.end))
			}
			if err := w.Close(); err != nil {
				t.Fatal(err)
			}
			if err := checkBroker(&buf); (err == nil) != tc.valid {
				t.Fatalf("unexpected validation result %v", err)
			}
		})
	}
}
