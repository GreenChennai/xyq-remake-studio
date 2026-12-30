package cli

import (
	"bytes"
	"testing"

	"xyqstudio/internal/config"
)

func TestConfigSetPortOfflineRegression(t *testing.T) {
	dir := t.TempDir()
	cfg := config.Default()
	cfg.Bridge.Port = 59999
	if err := config.Save(dir, cfg); err != nil {
		t.Fatalf("seed config failed: %v", err)
	}
	var out, errBuf bytes.Buffer
	code := RunWithBase([]string{"config", "set", "--port", "59998"}, dir, &out, &errBuf)
	if code != 0 {
		t.Fatalf("config set --port failed rc=%d stderr=%s stdout=%s", code, errBuf.String(), out.String())
	}
	got, err := config.Load(dir)
	if err != nil {
		t.Fatalf("load config failed: %v", err)
	}
	if got.Bridge.Port != 59998 {
		t.Fatalf("expected port 59998, got %d", got.Bridge.Port)
	}
}

func TestConfigSetRejectsInvalidValues(t *testing.T) {
	dir := t.TempDir()
	if err := config.Save(dir, config.Default()); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{
		{"config", "set", "--port", "70000"},
		{"config", "set", "--poll-interval", "1"},
		{"config", "set", "--theme", "pink"},
	} {
		var out, errBuf bytes.Buffer
		if code := RunWithBase(args, dir, &out, &errBuf); code == 0 {
			t.Fatalf("expected failure for %v, got rc=0 stdout=%s", args, out.String())
		}
		if errBuf.Len() == 0 {
			t.Fatalf("expected error message for %v", args)
		}
	}
}
