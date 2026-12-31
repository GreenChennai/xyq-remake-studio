package config

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
)

// BridgeConfig controls the 127.0.0.1 loopback WebSocket & HTTP server.
type BridgeConfig struct {
	Host                    string `json:"host"`
	Port                    int    `json:"port"`
	TokenFile               string `json:"token_file"`
	CommandTimeoutSeconds   int    `json:"command_timeout_seconds"`
	MaxImageBudgetPerWindow int    `json:"max_image_budget_per_window"`
	AllowVideoGeneration    bool   `json:"allow_video_generation"`
}

// AgentDefaults controls Xiaoyunque Agent Mode execution rules.
type AgentDefaults struct {
	Mode                  string   `json:"mode"`
	AgentModel            string   `json:"agent_model"`
	AgentModelAliases     []string `json:"agent_model_aliases"`
	VideoModel            string   `json:"video_model"`
	VideoRatio            string   `json:"video_ratio"`
	VideoResolution       string   `json:"video_resolution"`
	ImageModel            string   `json:"image_model"`
	ImageRatio            string   `json:"image_ratio"`
	ImageResolution       string   `json:"image_resolution"`
	AudioModel            string   `json:"audio_model"`
	DisableThinking       bool     `json:"disable_thinking"`
	DisallowSkills        bool     `json:"disallow_skills"`
	AllowCanvas           bool     `json:"allow_canvas"`
	AllowFFmpeg           bool     `json:"allow_ffmpeg"`
	AutoRejectSuggestions bool     `json:"auto_reject_suggestions"`
	StickySingleAgent     bool     `json:"sticky_single_agent"`
	MaxAutoReplies        int      `json:"max_auto_replies"`
	PollIntervalSeconds   int      `json:"poll_interval_seconds"`
	TaskTimeoutSeconds    int      `json:"task_timeout_seconds"`
}

// PathsConfig stores local directories and binary paths.
type PathsConfig struct {
	WorkspaceDir    string `json:"workspace_dir"`
	ScriptsDir      string `json:"scripts_dir"`
	ConfigDir       string `json:"config_dir"`
	MomentShiftPath string `json:"momentshift_path"`
	FFmpegPath      string `json:"ffmpeg_path"`
}

// UIState persists lightweight GUI preferences across restarts.
type UIState struct {
	Theme          string `json:"theme"`
	ActiveTab      string `json:"active_tab"`
	SidebarCompact bool   `json:"sidebar_compact"`
}

// Config is the root configuration persisted to config.json.
type Config struct {
	Bridge        BridgeConfig  `json:"bridge"`
	AgentDefaults AgentDefaults `json:"agent_defaults"`
	Paths         PathsConfig   `json:"paths"`
	UI            UIState       `json:"ui"`
}

func Default() Config {
	return Config{
		Bridge: BridgeConfig{
			Host:                    "127.0.0.1",
			Port:                    18765,
			TokenFile:               filepath.Join("workspace", ".bridge_token"),
			CommandTimeoutSeconds:   600,
			MaxImageBudgetPerWindow: 30,
			AllowVideoGeneration:    true,
		},
		AgentDefaults: AgentDefaults{
			Mode:                  "Agent模式",
			AgentModel:            "GLM 5.3",
			AgentModelAliases:     []string{"GLM 5.3", "GLM-5.3", "GLM5.3"},
			VideoModel:            "Seedance 2.0 Fast VIP",
			VideoRatio:            "9:16",
			VideoResolution:       "720P",
			ImageModel:            "Seedream 4.0 美感版",
			ImageRatio:            "9:16",
			ImageResolution:       "2K",
			AudioModel:            "智能匹配模型",
			DisableThinking:       true,
			DisallowSkills:        true,
			AllowCanvas:           true,
			AllowFFmpeg:           true,
			AutoRejectSuggestions: false,
			StickySingleAgent:     true,
			MaxAutoReplies:        4,
			PollIntervalSeconds:   5,
			TaskTimeoutSeconds:    600,
		},
		Paths: PathsConfig{
			WorkspaceDir:    "workspace",
			ScriptsDir:      "scripts",
			ConfigDir:       "config",
			MomentShiftPath: filepath.Join("tools", "momentshift", "MomentShift.exe"),
			FFmpegPath:      "ffmpeg",
		},
		UI: UIState{
			Theme:     "light",
			ActiveTab: "overview",
		},
	}
}

func (c *Config) Normalize() {
	def := Default()
	if strings.TrimSpace(c.Bridge.Host) == "" {
		c.Bridge.Host = def.Bridge.Host
	}
	// Security invariant: loopback only.
	if c.Bridge.Host != "127.0.0.1" && c.Bridge.Host != "localhost" {
		c.Bridge.Host = "127.0.0.1"
	}
	if c.Bridge.Port <= 0 || c.Bridge.Port > 65535 {
		c.Bridge.Port = def.Bridge.Port
	}
	if strings.TrimSpace(c.Bridge.TokenFile) == "" {
		c.Bridge.TokenFile = def.Bridge.TokenFile
	}
	if c.Bridge.CommandTimeoutSeconds < 15 {
		c.Bridge.CommandTimeoutSeconds = def.Bridge.CommandTimeoutSeconds
	}
	if c.Bridge.MaxImageBudgetPerWindow <= 0 {
		c.Bridge.MaxImageBudgetPerWindow = def.Bridge.MaxImageBudgetPerWindow
	}
	if strings.TrimSpace(c.AgentDefaults.Mode) == "" {
		c.AgentDefaults.Mode = def.AgentDefaults.Mode
	}
	if strings.TrimSpace(c.AgentDefaults.AgentModel) == "" {
		c.AgentDefaults.AgentModel = def.AgentDefaults.AgentModel
	}
	if len(c.AgentDefaults.AgentModelAliases) == 0 {
		c.AgentDefaults.AgentModelAliases = def.AgentDefaults.AgentModelAliases
	}
	if strings.TrimSpace(c.AgentDefaults.VideoModel) == "" {
		c.AgentDefaults.VideoModel = def.AgentDefaults.VideoModel
	}
	if strings.TrimSpace(c.AgentDefaults.ImageModel) == "" {
		c.AgentDefaults.ImageModel = def.AgentDefaults.ImageModel
	}
	if c.AgentDefaults.MaxAutoReplies <= 0 {
		c.AgentDefaults.MaxAutoReplies = def.AgentDefaults.MaxAutoReplies
	}
	if c.AgentDefaults.PollIntervalSeconds < 2 {
		c.AgentDefaults.PollIntervalSeconds = def.AgentDefaults.PollIntervalSeconds
	}
	if c.AgentDefaults.TaskTimeoutSeconds < 30 {
		c.AgentDefaults.TaskTimeoutSeconds = def.AgentDefaults.TaskTimeoutSeconds
	}
	if strings.TrimSpace(c.Paths.WorkspaceDir) == "" {
		c.Paths.WorkspaceDir = def.Paths.WorkspaceDir
	}
	if strings.TrimSpace(c.Paths.ScriptsDir) == "" {
		c.Paths.ScriptsDir = def.Paths.ScriptsDir
	}
	if strings.TrimSpace(c.Paths.ConfigDir) == "" {
		c.Paths.ConfigDir = def.Paths.ConfigDir
	}
	if c.UI.Theme != "dark" {
		c.UI.Theme = "light"
	}
	if strings.TrimSpace(c.UI.ActiveTab) == "" {
		c.UI.ActiveTab = "overview"
	}
}

func ResolvePath(baseDir, p string) string {
	if filepath.IsAbs(p) {
		return p
	}
	return filepath.Join(baseDir, p)
}

func Load(baseDir string) (Config, error) {
	cfgPath := filepath.Join(baseDir, "config.json")
	cfg := Default()
	data, err := os.ReadFile(cfgPath)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			cfg.Normalize()
			_ = Save(baseDir, cfg)
			return cfg, nil
		}
		return cfg, err
	}
	if err := json.Unmarshal(data, &cfg); err != nil {
		return Default(), err
	}
	cfg.Normalize()
	return cfg, nil
}

func writeFileAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() { _ = os.Remove(tmpName) }
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if err := tmp.Close(); err != nil {
		cleanup()
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		cleanup()
		return err
	}
	return nil
}

func Save(baseDir string, cfg Config) error {
	cfg.Normalize()
	data, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return err
	}
	cfgPath := filepath.Join(baseDir, "config.json")
	return writeFileAtomic(cfgPath, data)
}

// EnsureToken reads or generates the 32-byte hex loopback auth token.
func EnsureToken(baseDir string, cfg Config) (string, error) {
	tokenPath := ResolvePath(baseDir, cfg.Bridge.TokenFile)
	if raw, err := os.ReadFile(tokenPath); err == nil {
		tok := strings.TrimSpace(string(raw))
		if len(tok) >= 16 {
			return tok, nil
		}
	}
	return RotateToken(baseDir, cfg)
}

// RotateToken generates and persists a new 32-byte hex token.
func RotateToken(baseDir string, cfg Config) (string, error) {
	tokenPath := ResolvePath(baseDir, cfg.Bridge.TokenFile)
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	tok := hex.EncodeToString(buf)
	if err := writeFileAtomic(tokenPath, []byte(tok+"\n")); err != nil {
		return "", err
	}
	return tok, nil
}
