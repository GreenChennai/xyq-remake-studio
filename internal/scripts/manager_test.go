package scripts

import (
	"os"
	"path/filepath"
	"testing"
)

func TestScriptManagerReload(t *testing.T) {
	dir := t.TempDir()
	selPath := filepath.Join(dir, "xyq_selectors.json")
	drvPath := filepath.Join(dir, "xyq_driver.js")

	if err := os.WriteFile(selPath, []byte(`{"schema_version":"3.0.0","agent_mode":{"default_reasoning_model":"GLM 5.3"}}`), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(drvPath, []byte(`window.__XYQ_TEST__ = 1;`), 0o644); err != nil {
		t.Fatal(err)
	}

	mgr, err := NewManager(dir)
	if err != nil {
		t.Fatalf("NewManager failed: %v", err)
	}
	v1 := mgr.Current().Version
	if v1 == "" {
		t.Fatal("expected non-empty version")
	}

	// Update selectors file and reload.
	if err := os.WriteFile(selPath, []byte(`{"schema_version":"3.0.1","agent_mode":{"default_reasoning_model":"GLM 5.3"}}`), 0o644); err != nil {
		t.Fatal(err)
	}
	b2, err := mgr.Reload()
	if err != nil {
		t.Fatalf("Reload failed: %v", err)
	}
	if b2.Version == v1 {
		t.Fatalf("expected version to change after selectors edit, stayed %q", v1)
	}
}
