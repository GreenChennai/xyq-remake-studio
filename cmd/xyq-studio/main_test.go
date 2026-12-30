package main

import (
	"reflect"
	"testing"
)

func TestParseServeArgsPassesSubcommandsThrough(t *testing.T) {
	cases := []struct {
		name      string
		args      []string
		serve     bool
		port      int
		wantRest  []string
		wantError bool
	}{
		{name: "empty", args: nil, serve: true, port: 0, wantRest: nil},
		{name: "config set port", args: []string{"config", "set", "--port", "19999"}, serve: false, wantRest: []string{"config", "set", "--port", "19999"}},
		{name: "run prompt serve", args: []string{"run", "--prompt", "serve"}, serve: false, wantRest: []string{"run", "--prompt", "serve"}},
		{name: "status port", args: []string{"status", "--port", "19000"}, serve: false, wantRest: []string{"status", "--port", "19000"}},
		{name: "serve with port", args: []string{"serve", "--port", "18800"}, serve: true, port: 18800, wantRest: nil},
		{name: "port only", args: []string{"--port", "18801"}, serve: true, port: 18801, wantRest: nil},
		{name: "port equals", args: []string{"--port=18802"}, serve: true, port: 18802, wantRest: nil},
		{name: "no-open first", args: []string{"--no-open", "--port=18803"}, serve: true, port: 18803, wantRest: nil},
		{name: "invalid port", args: []string{"serve", "--port", "70000"}, wantError: true},
		{name: "missing port", args: []string{"--port"}, wantError: true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			serve, port, rest, err := parseServeArgs(tc.args)
			if tc.wantError {
				if err == nil {
					t.Fatalf("expected error, got serve=%v port=%d rest=%v", serve, port, rest)
				}
				return
			}
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if serve != tc.serve || port != tc.port {
				t.Fatalf("got serve=%v port=%d, want serve=%v port=%d", serve, port, tc.serve, tc.port)
			}
			if !reflect.DeepEqual(rest, tc.wantRest) {
				t.Fatalf("rest=%v, want %v", rest, tc.wantRest)
			}
		})
	}
}
