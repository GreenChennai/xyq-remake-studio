package scripts

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"time"
)

const (
	SelectorsFileName = "xyq_selectors.json"
	DriverFileName    = "xyq_driver.js"
)

// Bundle represents the hot-reloadable script payload pushed to the browser extension.
type Bundle struct {
	Version      string          `json:"version"`
	LoadedAt     string          `json:"loaded_at"`
	SelectorsRaw string          `json:"selectors_raw"`
	Selectors    json.RawMessage `json:"selectors"`
	DriverJS     string          `json:"driver_js"`
	SelectorsSHA string          `json:"selectors_sha256"`
	DriverSHA    string          `json:"driver_sha256"`
}

// Manager loads, validates, edits, and versions local hot-reloadable extension scripts.
type Manager struct {
	mu      sync.RWMutex
	writeMu sync.Mutex
	dir     string
	current Bundle
}

func NewManager(scriptsDir string) (*Manager, error) {
	m := &Manager{dir: scriptsDir}
	if err := os.MkdirAll(scriptsDir, 0o755); err != nil {
		return nil, err
	}
	if _, err := m.Reload(); err != nil {
		return m, err
	}
	return m, nil
}

func (m *Manager) Dir() string {
	return m.dir
}

func (m *Manager) Current() Bundle {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.current
}

func (m *Manager) Reload() (Bundle, error) {
	selPath := filepath.Join(m.dir, SelectorsFileName)
	drvPath := filepath.Join(m.dir, DriverFileName)

	selBytes, err := os.ReadFile(selPath)
	if err != nil {
		return Bundle{}, fmt.Errorf("读取 %s 失败: %w", selPath, err)
	}
	if !json.Valid(selBytes) {
		return Bundle{}, fmt.Errorf("%s 不是合法 JSON，已拒绝热加载", SelectorsFileName)
	}

	drvBytes, err := os.ReadFile(drvPath)
	if err != nil {
		if !os.IsNotExist(err) {
			return Bundle{}, fmt.Errorf("读取 %s 失败: %w", drvPath, err)
		}
		drvBytes = []byte("// xyq_driver.js (empty)\n")
	}

	selSum := sha256.Sum256(selBytes)
	drvSum := sha256.Sum256(drvBytes)
	combined := sha256.Sum256(append(selSum[:], drvSum[:]...))

	b := Bundle{
		Version:      hex.EncodeToString(combined[:6]),
		LoadedAt:     time.Now().Format(time.RFC3339),
		SelectorsRaw: string(selBytes),
		Selectors:    json.RawMessage(selBytes),
		DriverJS:     string(drvBytes),
		SelectorsSHA: hex.EncodeToString(selSum[:8]),
		DriverSHA:    hex.EncodeToString(drvSum[:8]),
	}

	m.mu.Lock()
	m.current = b
	m.mu.Unlock()
	return b, nil
}

// SaveFile atomically updates either xyq_selectors.json or xyq_driver.js and reloads the bundle.
func (m *Manager) SaveFile(name string, content string) (Bundle, error) {
	if name != SelectorsFileName && name != DriverFileName {
		return Bundle{}, fmt.Errorf("仅允许编辑 %s 或 %s", SelectorsFileName, DriverFileName)
	}
	if name == SelectorsFileName && !json.Valid([]byte(content)) {
		return Bundle{}, fmt.Errorf("%s 语法错误：必须是合法 JSON", name)
	}
	m.writeMu.Lock()
	defer m.writeMu.Unlock()

	target := filepath.Join(m.dir, name)
	tmp, err := os.CreateTemp(m.dir, "."+name+".*.tmp")
	if err != nil {
		return Bundle{}, err
	}
	tmpName := tmp.Name()
	cleanup := func() { _ = os.Remove(tmpName) }
	if _, err := tmp.WriteString(content); err != nil {
		_ = tmp.Close()
		cleanup()
		return Bundle{}, err
	}
	if err := tmp.Close(); err != nil {
		cleanup()
		return Bundle{}, err
	}
	if err := os.Rename(tmpName, target); err != nil {
		cleanup()
		return Bundle{}, err
	}
	return m.Reload()
}
