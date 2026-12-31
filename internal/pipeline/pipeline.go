package pipeline

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"xyqstudio/internal/config"
	"xyqstudio/internal/diag"
)

type DoctorCheck struct {
	Name   string `json:"name"`
	OK     bool   `json:"ok"`
	Detail string `json:"detail"`
}

type DoctorReport struct {
	OK        bool          `json:"ok"`
	CheckedAt string        `json:"checked_at"`
	Checks    []DoctorCheck `json:"checks"`
}

func Doctor(baseDir string, cfg config.Config) DoctorReport {
	var checks []DoctorCheck
	allOK := true

	add := func(name string, ok bool, detail string) {
		if !ok {
			allOK = false
		}
		checks = append(checks, DoctorCheck{Name: name, OK: ok, Detail: detail})
	}

	// 1. Scripts directory & hot-reloadable files
	selPath := filepath.Join(config.ResolvePath(baseDir, cfg.Paths.ScriptsDir), "xyq_selectors.json")
	if raw, err := os.ReadFile(selPath); err == nil && json.Valid(raw) {
		add("热加载脚本 (xyq_selectors.json)", true, selPath)
	} else {
		add("热加载脚本 (xyq_selectors.json)", false, "缺失或 JSON 无效: "+selPath)
	}

	// 2. Pricing catalog
	pricePath := filepath.Join(config.ResolvePath(baseDir, cfg.Paths.ConfigDir), "xyq_models_pricing.json")
	if raw, err := os.ReadFile(pricePath); err == nil && json.Valid(raw) {
		add("模型与积分目录", true, pricePath)
	} else {
		add("模型与积分目录", false, "缺失或无效: "+pricePath)
	}

	// 3. Bridge token
	tokPath := config.ResolvePath(baseDir, cfg.Bridge.TokenFile)
	if st, err := os.Stat(tokPath); err == nil && st.Size() >= 16 {
		add("回环配对令牌", true, tokPath)
	} else {
		add("回环配对令牌", false, "尚未生成: "+tokPath)
	}

	// 4. FFmpeg (optional for local concat/extract)
	ff := cfg.Paths.FFmpegPath
	if ff == "" {
		ff = "ffmpeg"
	}
	if p, err := exec.LookPath(ff); err == nil {
		add("FFmpeg", true, p)
	} else {
		checks = append(checks, DoctorCheck{Name: "FFmpeg (可选)", OK: false, Detail: "未在 PATH 找到，可在系统设置指定路径或由小云雀 Agent 内置 FFmpeg 处理"})
	}

	// 5. MomentShift FunASR CLI (optional)
	msPath := config.ResolvePath(baseDir, cfg.Paths.MomentShiftPath)
	if _, err := os.Stat(msPath); err == nil {
		add("MomentShift ASR", true, msPath)
	} else {
		checks = append(checks, DoctorCheck{Name: "MomentShift ASR (可选)", OK: false, Detail: "未找到: " + msPath})
	}

	// 6. Extension folder
	extManifest := filepath.Join(baseDir, "extension", "manifest.json")
	if _, err := os.Stat(extManifest); err == nil {
		add("浏览器扩展源码 (extension/)", true, extManifest)
	} else {
		add("浏览器扩展源码 (extension/)", false, "缺失: "+extManifest)
	}

	return DoctorReport{
		OK:        allOK,
		CheckedAt: time.Now().Format(time.RFC3339),
		Checks:    checks,
	}
}

// InitProject creates the standard short-drama remake workspace layout.
func InitProject(workspaceDir, name string) (string, error) {
	clean := strings.TrimSpace(name)
	if clean == "" || strings.ContainsAny(clean, `/\:*?"<>|`) {
		return "", fmt.Errorf("无效的项目名称: %q", name)
	}
	root := filepath.Join(workspaceDir, clean)
	dirs := []string{
		"analysis",
		"analysis/asr",
		"input/characters",
		"input/voices",
		"keyframes/scenes",
		"keyframes/shots",
		"keyframes/raw_tails",
		"keyframes/prompts",
		"clips",
		"output/covers",
		"handoff/待补素材包/参考素材",
		"handoff/待补素材包/生成结果回填",
	}
	for _, d := range dirs {
		if err := os.MkdirAll(filepath.Join(root, filepath.FromSlash(d)), 0o755); err != nil {
			return "", err
		}
	}
	return root, nil
}

type ProjectSummary struct {
	Name      string `json:"name"`
	Path      string `json:"path"`
	UpdatedAt string `json:"updated_at"`
	HasBoard  bool   `json:"has_storyboard"`
	ClipCount int    `json:"clip_count"`
}

func ListProjects(workspaceDir string) []ProjectSummary {
	entries, err := os.ReadDir(workspaceDir)
	if err != nil {
		return nil
	}
	var out []ProjectSummary
	for _, e := range entries {
		if !e.IsDir() || strings.HasPrefix(e.Name(), ".") || strings.HasPrefix(e.Name(), "_") {
			continue
		}
		p := filepath.Join(workspaceDir, e.Name())
		info, _ := e.Info()
		upd := ""
		if info != nil {
			upd = info.ModTime().Format("2006-01-02 15:04")
		}
		_, sbErr := os.Stat(filepath.Join(p, "analysis", "storyboard.json"))
		clips, _ := filepath.Glob(filepath.Join(p, "clips", "*.mp4"))
		out = append(out, ProjectSummary{
			Name:      e.Name(),
			Path:      p,
			UpdatedAt: upd,
			HasBoard:  sbErr == nil,
			ClipCount: len(clips),
		})
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].UpdatedAt > out[j].UpdatedAt
	})
	return out
}

// EstimateDuration computes deterministic clip duration: ceil(chars/4.2 + 0.8), clamped [4, 15].
func EstimateDuration(dialogue string) (seconds int, needsBeatSplit bool) {
	cleaned := strings.NewReplacer(" ", "", "\t", "", "\n", "", "，", "", "。", "", "！", "", "？", "", "、", "", "“", "", "”", "", "「", "", "」", "").Replace(dialogue)
	n := utf8.RuneCountInString(cleaned)
	if n == 0 {
		return 4, false
	}
	sec := int(math.Ceil(float64(n)/4.2 + 0.8))
	if sec < 4 {
		sec = 4
	}
	if sec > 15 {
		sec = 15
	}
	return sec, sec > 8
}

var forbiddenGazePhrases = []string{
	"direct eye contact",
	"facing camera",
	"looking at camera",
	"直视镜头",
	"看向镜头",
}

// ValidateStoryboard performs key hard-constraint checks on a project's storyboard.json.
func ValidateStoryboard(storyboardPath string) ([]diag.Issue, error) {
	raw, err := os.ReadFile(storyboardPath)
	if err != nil {
		return nil, err
	}
	var doc struct {
		Shots []struct {
			ShotID       any    `json:"shot_id"`
			DurationSec  int    `json:"duration_sec"`
			VideoPrompt  string `json:"video_prompt"`
			FirstFrame   string `json:"first_frame_prompt"`
			SpatialState struct {
				TransitionStrategy string `json:"transition_strategy"`
			} `json:"spatial_state"`
		} `json:"shots"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return []diag.Issue{
			diag.New("XYQ-SB-001", diag.SeverityError, "validator", "storyboard.json 解析失败", err.Error(), "检查 JSON 语法"),
		}, nil
	}

	var issues []diag.Issue
	for idx, s := range doc.Shots {
		label := fmt.Sprintf("Shot #%d", idx+1)
		if s.DurationSec > 15 {
			issues = append(issues, diag.New("XYQ-SB-002", diag.SeverityError, "validator",
				fmt.Sprintf("%s 时长 %ds 超过单段上限 15s", label, s.DurationSec), "", "拆分为两个镜头"))
		}
		if strings.EqualFold(s.SpatialState.TransitionStrategy, "raw_tail_frame") {
			issues = append(issues, diag.New("XYQ-SB-003", diag.SeverityError, "validator",
				fmt.Sprintf("%s 严禁使用 raw_tail_frame", label), "", "改用 one_take 洗图首帧或 clean_keyframe"))
		}
		combined := strings.ToLower(s.VideoPrompt + "\n" + s.FirstFrame)
		for _, bad := range forbiddenGazePhrases {
			if strings.Contains(combined, bad) {
				issues = append(issues, diag.New("XYQ-SB-004", diag.SeverityWarn, "validator",
					fmt.Sprintf("%s 命中看镜头禁用词 %q", label, bad), "", "改用明确的正向视线落点与旁观者视角"))
			}
		}
	}
	return issues, nil
}

// AssembleClips concatenates ordered MP4 clips using FFmpeg concat demuxer (hard-cut safe).
func AssembleClips(ctx context.Context, cfg config.Config, clips []string, outputPath string) error {
	if len(clips) == 0 {
		return fmt.Errorf("未提供待拼接的视频片段")
	}
	ff := resolveFFmpegBinary(cfg.Paths.FFmpegPath)
	if err := os.MkdirAll(filepath.Dir(outputPath), 0o755); err != nil {
		return err
	}
	listFile := outputPath + ".concat.txt"
	var b strings.Builder
	for _, c := range clips {
		abs, _ := filepath.Abs(c)
		escaped := strings.ReplaceAll(abs, "'", "'\\''")
		fmt.Fprintf(&b, "file '%s'\n", escaped)
	}
	if err := os.WriteFile(listFile, []byte(b.String()), 0o600); err != nil {
		return err
	}
	defer os.Remove(listFile)

	cmd := exec.CommandContext(ctx, ff, "-y", "-f", "concat", "-safe", "0", "-i", listFile, "-c", "copy", outputPath)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("ffmpeg 拼接失败: %w (%s)", err, strings.TrimSpace(string(out)))
	}
	return nil
}

func resolveFFmpegBinary(configured string) string {
	ff := strings.TrimSpace(configured)
	if ff != "" && !strings.EqualFold(ff, "ffmpeg") && !strings.EqualFold(ff, "ffmpeg.exe") {
		return ff
	}
	if p, err := exec.LookPath("ffmpeg"); err == nil && p != "" {
		return p
	}
	if envPath := strings.TrimSpace(os.Getenv("FFMPEG_PATH")); envPath != "" {
		if _, err := os.Stat(envPath); err == nil {
			return envPath
		}
	}
	if exe, err := os.Executable(); err == nil {
		rel := filepath.Join(filepath.Dir(exe), "tools", "ffmpeg", "ffmpeg.exe")
		if _, err := os.Stat(rel); err == nil {
			return rel
		}
	}
	for _, pattern := range []string{
		`D:\Github\SDKLib\ffmpeg\*\bin\ffmpeg.exe`,
		`D:\Github\MomentShift\tools\ffmpeg\ffmpeg.exe`,
	} {
		if matches, err := filepath.Glob(pattern); err == nil && len(matches) > 0 {
			return matches[0]
		}
	}
	return "ffmpeg"
}

// RunASR invokes local MomentShift CLI for FunASR speech recognition.
func RunASR(ctx context.Context, baseDir string, cfg config.Config, mediaPath, outDir, model string) (string, error) {
	ms := config.ResolvePath(baseDir, cfg.Paths.MomentShiftPath)
	if _, err := os.Stat(ms); err != nil {
		return "", fmt.Errorf("未找到本地 MomentShift CLI: %s", ms)
	}
	if model == "" {
		model = "paraformer-large"
	}
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", err
	}
	cmd := exec.CommandContext(ctx, ms, "transcribe", mediaPath, "--model", model, "--output-dir", outDir)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return string(out), fmt.Errorf("MomentShift ASR 失败: %w", err)
	}
	return string(out), nil
}

// LoadPricing returns the raw JSON map from config/xyq_models_pricing.json.
func LoadPricing(baseDir string, cfg config.Config) (map[string]any, error) {
	p := filepath.Join(config.ResolvePath(baseDir, cfg.Paths.ConfigDir), "xyq_models_pricing.json")
	raw, err := os.ReadFile(p)
	if err != nil {
		return nil, err
	}
	var m map[string]any
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil, err
	}
	return m, nil
}
