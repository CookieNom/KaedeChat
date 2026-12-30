package config

import (
	"strings"
	"testing"
)

func TestRequireDrainedQueues(t *testing.T) {
	forward := `{"ready":true,"legacy_drained":true,"scheduler_route":"roles","recent_legacy_activity":false,"streams":{"taskiq":{"pending":0,"entries":0},"taskiq:role:chat":{"pending":2,"entries":2}}}`
	reverse := `{"ready":true,"legacy_consumers":2,"scheduler_route":"legacy","recent_role_activity":false,"recent_legacy_activity":true,"streams":{"taskiq":{"pending":2,"entries":2},"taskiq:role:chat":{"pending":0,"entries":0}}}`
	for _, test := range []struct {
		report   string
		rollback bool
	}{{forward, false}, {reverse, true}} {
		if !QueueDrained([]byte(test.report), test.rollback) || QueueDrained([]byte(test.report), !test.rollback) {
			t.Fatal("drained the wrong queue")
		}
		for _, field := range []string{"pending", "entries"} {
			key := "\"" + field + "\":0"
			for _, bad := range []string{"1", "null"} {
				report := strings.Replace(test.report, key, strings.TrimSuffix(key, "0")+bad, 1)
				if QueueDrained([]byte(report), test.rollback) {
					t.Fatal("unconfirmed queue", test.rollback, field, bad)
				}
			}
		}
	}
	if QueueDrained([]byte(strings.Replace(forward, "false", "true", 1)), false) || QueueDrained([]byte(strings.Replace(forward, "roles", "legacy", 1)), false) {
		t.Fatal("recent legacy producer or stale scheduler accepted")
	}
	for _, value := range []string{"true", "null"} {
		if QueueDrained([]byte(strings.Replace(reverse, "false", value, 1)), true) {
			t.Fatal("rollback ignored recent or unknown role activity")
		}
	}
}
