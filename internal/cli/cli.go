package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"xyqstudio/internal/agentpolicy"
	"xyqstudio/internal/buildinfo"
	"xyqstudio/internal/colormatch"
	"xyqstudio/internal/config"
	"xyqstudio/internal/pipeline"
	"xyqstudio/internal/service"
)

func RunWithBase(args []string, baseDir string, stdout, stderr io.Writer) int {
	if len(args) == 0 {
		printHelp(stdout)
		return 0
	}
	cmd := args[0]
	rest := args[1:]

	switch cmd {
	case "help", "-h", "--help":
		printHelp(stdout)
		return 0
	case "version":
		fmt.Fprintf(stdout, "%s %s\n", buildinfo.AppName, buildinfo.Version)
		return 0
	case "doctor":
		cfg, err := config.Load(baseDir)
		if err != nil {
			fmt.Fprintln(stderr, "加载配置失败:", err)
			return 1
		}
		rep := pipeline.Doctor(baseDir, cfg)
		writeJSON(stdout, rep)
		if !rep.OK {
			return 1
		}
		return 0
	case "token":
		fs := flag.NewFlagSet("token", flag.ContinueOnError)
		fs.SetOutput(stderr)
		rotate := fs.Bool("rotate", false, "轮换新的配对令牌")
		if err := fs.Parse(rest); err != nil {
			return 1
		}
		cfg, _ := config.Load(baseDir)
		var tok string
		var err error
		if *rotate {
			raw, status, reqErr := requestLocalAPI(baseDir, http.MethodPost, "/api/token/rotate", map[string]any{}, 5*time.Second)
			if reqErr == nil {
				if status == http.StatusUnauthorized {
					fmt.Fprintln(stderr, "本地服务在线但配对令牌不匹配（401），无法通过服务轮换令牌；请先同步配对令牌")
					return 1
				}
				if status >= 200 && status < 300 {
					var resp struct {
						Token string `json:"token"`
					}
					if json.Unmarshal(raw, &resp) == nil && strings.TrimSpace(resp.Token) != "" {
						fmt.Fprintln(stdout, resp.Token)
						return 0
					}
					fmt.Fprintln(stderr, "本地服务返回了无法解析的令牌响应:", strings.TrimSpace(string(raw)))
					return 1
				}
				fmt.Fprintf(stderr, "本地服务轮换令牌失败 (HTTP %d): %s\n", status, strings.TrimSpace(string(raw)))
				return 1
			}
			tok, err = config.RotateToken(baseDir, cfg)
		} else {
			tok, err = config.EnsureToken(baseDir, cfg)
		}
		if err != nil {
			fmt.Fprintln(stderr, err)
			return 1
		}
		fmt.Fprintln(stdout, tok)
		return 0
	case "config":
		return runConfigCommand(baseDir, rest, stdout, stderr)
	case "color-match", "colormatch":
		return runColorMatchCommand(rest, stdout, stderr)
	case "init":
		if len(rest) == 0 {
			fmt.Fprintln(stderr, "用法: XYQ-Studio.exe init <项目名>")
			return 1
		}
		cfg, _ := config.Load(baseDir)
		p, err := pipeline.InitProject(config.ResolvePath(baseDir, cfg.Paths.WorkspaceDir), rest[0])
		if err != nil {
			fmt.Fprintln(stderr, err)
			return 1
		}
		fmt.Fprintln(stdout, "已初始化项目目录:", p)
		return 0
	case "validate":
		if len(rest) == 0 {
			fmt.Fprintln(stderr, "用法: XYQ-Studio.exe validate <storyboard.json路径或项目名>")
			return 1
		}
		target := rest[0]
		if _, err := os.Stat(target); err != nil {
			cfg, _ := config.Load(baseDir)
			target = filepath.Join(config.ResolvePath(baseDir, cfg.Paths.WorkspaceDir), rest[0], "analysis", "storyboard.json")
		}
		issues, err := pipeline.ValidateStoryboard(target)
		if err != nil {
			fmt.Fprintln(stderr, err)
			return 1
		}
		writeJSON(stdout, map[string]any{"ok": len(issues) == 0, "issues": issues})
		return 0
	case "status":
		return callLocalAPI(baseDir, http.MethodGet, "/api/status", nil, stdout, stderr)
	case "agents":
		return callLocalAPI(baseDir, http.MethodGet, "/api/agents", nil, stdout, stderr)
	case "reload-scripts":
		return callLocalAPI(baseDir, http.MethodPost, "/api/scripts/reload", map[string]any{}, stdout, stderr)
	case "stop":
		return callLocalAPI(baseDir, http.MethodPost, "/api/stop", map[string]any{}, stdout, stderr)
	case "resume":
		return callLocalAPI(baseDir, http.MethodPost, "/api/resume", map[string]any{}, stdout, stderr)
	case "dispatch":
		fs := flag.NewFlagSet("dispatch", flag.ContinueOnError)
		fs.SetOutput(stderr)
		action := fs.String("action", "inspect_dom", "插件指令名")
		payloadStr := fs.String("payload", "{}", "JSON payload")
		if err := fs.Parse(rest); err != nil {
			return 1
		}
		var payload map[string]any
		if err := json.Unmarshal([]byte(*payloadStr), &payload); err != nil {
			fmt.Fprintln(stderr, "payload 不是合法 JSON:", err)
			return 1
		}
		return callLocalAPI(baseDir, http.MethodPost, "/api/dispatch", map[string]any{
			"action":  *action,
			"payload": payload,
		}, stdout, stderr)
	case "run":
		fs := flag.NewFlagSet("run", flag.ContinueOnError)
		fs.SetOutput(stderr)
		agentID := fs.String("agent", "default", "Agent ID（不同 ID 自动分配独立浏览器窗口）")
		kind := fs.String("kind", "image", "任务类型: image | video | audio | canvas_edit | ffmpeg_concat")
		prompt := fs.String("prompt", "", "执行提示词")
		agentModel := fs.String("agent-model", "", "推理模型（默认 GLM 5.3）")
		imageModel := fs.String("image-model", "", "图片模型（如 Seedream 4.0 美感版）")
		videoModel := fs.String("video-model", "", "视频模型（如 Seedance 2.0 Fast VIP）")
		ratio := fs.String("ratio", "", "画幅比例（如 9:16 / 16:9）")
		outFile := fs.String("out", "", "输出文件保存路径")
		outDir := fs.String("out-dir", "", "输出目录")
		newSession := fs.Bool("new-session", false, "强制新开会话（默认在同 Agent 会话内续接）")
		refs := fs.String("refs", "", "逗号分隔的参考素材本地路径")
		if err := fs.Parse(rest); err != nil {
			return 1
		}
		if strings.TrimSpace(*prompt) == "" {
			fmt.Fprintln(stderr, "必须提供 --prompt")
			return 1
		}
		var refList []string
		if strings.TrimSpace(*refs) != "" {
			for _, part := range strings.Split(*refs, ",") {
				if p := strings.TrimSpace(part); p != "" {
					refList = append(refList, p)
				}
			}
		}
		req := service.AgentTaskRequest{
			AgentID:        *agentID,
			Kind:           agentpolicy.TaskKind(*kind),
			Prompt:         *prompt,
			AgentModel:     *agentModel,
			ImageModel:     *imageModel,
			ImageRatio:     *ratio,
			VideoModel:     *videoModel,
			VideoRatio:     *ratio,
			ReferenceFiles: refList,
			OutputFile:     *outFile,
			OutputDir:      *outDir,
			NewSession:     *newSession,
		}
		return callLocalAPI(baseDir, http.MethodPost, "/api/agent/run", req, stdout, stderr)
	case "assemble":
		fs := flag.NewFlagSet("assemble", flag.ContinueOnError)
		fs.SetOutput(stderr)
		out := fs.String("out", "", "输出 MP4 路径")
		if err := fs.Parse(rest); err != nil {
			return 1
		}
		clips := fs.Args()
		if *out == "" || len(clips) == 0 {
			fmt.Fprintln(stderr, "用法: XYQ-Studio.exe assemble --out final.mp4 clip1.mp4 clip2.mp4 ...")
			return 1
		}
		cfg, _ := config.Load(baseDir)
		if err := pipeline.AssembleClips(context.Background(), cfg, clips, *out); err != nil {
			fmt.Fprintln(stderr, err)
			return 1
		}
		fmt.Fprintln(stdout, "合片完成:", *out)
		return 0
	default:
		fmt.Fprintf(stderr, "未知子命令: %s\n", cmd)
		printHelp(stderr)
		return 1
	}
}

func runConfigCommand(baseDir string, args []string, stdout, stderr io.Writer) int {
	sub := "get"
	rest := args
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		sub = strings.ToLower(strings.TrimSpace(args[0]))
		rest = args[1:]
	}

	switch sub {
	case "get", "show":
		// Prefer live daemon config if running, otherwise read local config.json.
		raw, status, reqErr := requestLocalAPI(baseDir, http.MethodGet, "/api/config", nil, 5*time.Second)
		if reqErr == nil {
			if status == http.StatusUnauthorized {
				fmt.Fprintln(stderr, "本地服务在线但配对令牌不匹配（401），请同步配对令牌后重试")
				return 1
			}
			if status >= 200 && status < 300 {
				fmt.Fprintln(stdout, string(raw))
				return 0
			}
			fmt.Fprintf(stderr, "读取本地服务配置失败 (HTTP %d): %s\n", status, strings.TrimSpace(string(raw)))
			return 1
		}
		cfg, err := config.Load(baseDir)
		if err != nil {
			fmt.Fprintln(stderr, "读取配置失败:", err)
			return 1
		}
		writeJSON(stdout, map[string]any{"ok": true, "synced_to_daemon": false, "config": cfg})
		return 0

	case "set":
		fs := flag.NewFlagSet("config set", flag.ContinueOnError)
		fs.SetOutput(stderr)

		agentModel := fs.String("agent-model", "", "小云雀推理模型（默认 GLM 5.3）")
		imageModel := fs.String("image-model", "", "默认图片模型")
		imageRatio := fs.String("image-ratio", "", "默认图片比例（如 9:16 / 16:9）")
		imageRes := fs.String("image-resolution", "", "默认图片清晰度（如 2K / 1K）")
		videoModel := fs.String("video-model", "", "默认视频模型")
		videoRatio := fs.String("video-ratio", "", "默认视频比例")
		videoRes := fs.String("video-resolution", "", "默认视频清晰度（如 720P / 1080P）")
		audioModel := fs.String("audio-model", "", "默认音频模型")

		disableThinking := fs.String("disable-thinking", "", "禁止 Agent 思考 (true|false)")
		disallowSkills := fs.String("disallow-skills", "", "禁止 Agent 使用技能 (true|false)")
		allowCanvas := fs.String("allow-canvas", "", "允许使用画布 (true|false)")
		allowFFmpeg := fs.String("allow-ffmpeg", "", "允许使用 FFmpeg (true|false)")
		autoReject := fs.String("auto-reject", "", "自动拒绝 Agent 建议 (true|false)")
		stickyAgent := fs.String("sticky-agent", "", "单任务粘性会话复用 (true|false)")
		allowVideo := fs.String("allow-video", "", "允许视频生成 (true|false)")

		pollInterval := fs.Int("poll-interval", 0, "轮询间隔秒数")
		taskTimeout := fs.Int("task-timeout", 0, "单任务超时秒数")
		maxAutoReplies := fs.Int("max-auto-replies", 0, "最大自动拒绝回复次数")
		port := fs.Int("port", 0, "本地回环监听端口")
		maxImgBudget := fs.Int("max-image-budget", 0, "单窗口最大生图预算")

		workspaceDir := fs.String("workspace-dir", "", "工作区目录")
		scriptsDir := fs.String("scripts-dir", "", "热重载脚本目录")
		ffmpegPath := fs.String("ffmpeg-path", "", "FFmpeg 可执行文件路径")
		momentShiftPath := fs.String("momentshift-path", "", "MomentShift.exe 路径")
		theme := fs.String("theme", "", "浏览器插件控制台主题 (light|dark)")

		if err := fs.Parse(rest); err != nil {
			return 1
		}

		// Prefer live daemon config so CLI patches the running service state instead of stale disk data.
		cfg, online, err := loadConfigForPatch(baseDir)
		if err != nil {
			fmt.Fprintln(stderr, "加载现有配置失败:", err)
			return 1
		}
		liveCfg := cfg

		changed := 0
		parseBoolFlag := func(name, val string) (bool, bool) {
			b, err := strconv.ParseBool(strings.TrimSpace(val))
			if err != nil {
				fmt.Fprintf(stderr, "参数 --%s 需要 true 或 false，实际为 %q\n", name, val)
				return false, false
			}
			return b, true
		}

		var parseFailed bool
		fs.Visit(func(f *flag.Flag) {
			changed++
			switch f.Name {
			case "agent-model":
				cfg.AgentDefaults.AgentModel = strings.TrimSpace(*agentModel)
			case "image-model":
				cfg.AgentDefaults.ImageModel = strings.TrimSpace(*imageModel)
			case "image-ratio":
				cfg.AgentDefaults.ImageRatio = strings.TrimSpace(*imageRatio)
			case "image-resolution":
				cfg.AgentDefaults.ImageResolution = strings.TrimSpace(*imageRes)
			case "video-model":
				cfg.AgentDefaults.VideoModel = strings.TrimSpace(*videoModel)
			case "video-ratio":
				cfg.AgentDefaults.VideoRatio = strings.TrimSpace(*videoRatio)
			case "video-resolution":
				cfg.AgentDefaults.VideoResolution = strings.TrimSpace(*videoRes)
			case "audio-model":
				cfg.AgentDefaults.AudioModel = strings.TrimSpace(*audioModel)
			case "disable-thinking":
				if b, ok := parseBoolFlag(f.Name, *disableThinking); ok {
					cfg.AgentDefaults.DisableThinking = b
				} else {
					parseFailed = true
				}
			case "disallow-skills":
				if b, ok := parseBoolFlag(f.Name, *disallowSkills); ok {
					cfg.AgentDefaults.DisallowSkills = b
				} else {
					parseFailed = true
				}
			case "allow-canvas":
				if b, ok := parseBoolFlag(f.Name, *allowCanvas); ok {
					cfg.AgentDefaults.AllowCanvas = b
				} else {
					parseFailed = true
				}
			case "allow-ffmpeg":
				if b, ok := parseBoolFlag(f.Name, *allowFFmpeg); ok {
					cfg.AgentDefaults.AllowFFmpeg = b
				} else {
					parseFailed = true
				}
			case "auto-reject":
				if b, ok := parseBoolFlag(f.Name, *autoReject); ok {
					cfg.AgentDefaults.AutoRejectSuggestions = b
				} else {
					parseFailed = true
				}
			case "sticky-agent":
				if b, ok := parseBoolFlag(f.Name, *stickyAgent); ok {
					cfg.AgentDefaults.StickySingleAgent = b
				} else {
					parseFailed = true
				}
			case "allow-video":
				if b, ok := parseBoolFlag(f.Name, *allowVideo); ok {
					cfg.Bridge.AllowVideoGeneration = b
				} else {
					parseFailed = true
				}
			case "poll-interval":
				if *pollInterval < 2 {
					fmt.Fprintf(stderr, "参数 --poll-interval 必须 >= 2 秒，实际为 %d\n", *pollInterval)
					parseFailed = true
				} else {
					cfg.AgentDefaults.PollIntervalSeconds = *pollInterval
				}
			case "task-timeout":
				cfg.AgentDefaults.TaskTimeoutSeconds = *taskTimeout
			case "max-auto-replies":
				cfg.AgentDefaults.MaxAutoReplies = *maxAutoReplies
			case "port":
				if *port < 1 || *port > 65535 {
					fmt.Fprintf(stderr, "参数 --port 必须在 1..65535 之间，实际为 %d\n", *port)
					parseFailed = true
				} else {
					cfg.Bridge.Port = *port
				}
			case "max-image-budget":
				cfg.Bridge.MaxImageBudgetPerWindow = *maxImgBudget
			case "workspace-dir":
				cfg.Paths.WorkspaceDir = strings.TrimSpace(*workspaceDir)
			case "scripts-dir":
				cfg.Paths.ScriptsDir = strings.TrimSpace(*scriptsDir)
			case "ffmpeg-path":
				cfg.Paths.FFmpegPath = strings.TrimSpace(*ffmpegPath)
			case "momentshift-path":
				cfg.Paths.MomentShiftPath = strings.TrimSpace(*momentShiftPath)
			case "theme":
				th := strings.ToLower(strings.TrimSpace(*theme))
				if th != "light" && th != "dark" {
					fmt.Fprintf(stderr, "参数 --theme 仅支持 light 或 dark，实际为 %q\n", *theme)
					parseFailed = true
				} else {
					cfg.UI.Theme = th
				}
			}
		})
		if parseFailed {
			return 1
		}
		if changed == 0 {
			fmt.Fprintln(stderr, "未指定任何要修改的配置项；示例: XYQ-Studio.exe config set --agent-model \"GLM 5.3\" --image-ratio 9:16")
			return 1
		}
		cfg.Normalize()

		if online && (cfg.Bridge.Port != liveCfg.Bridge.Port || cfg.Bridge.Host != liveCfg.Bridge.Host) {
			fmt.Fprintf(stderr, "本地服务正在监听 %s:%d；监听地址/端口变更需重启后端服务后生效，请先停止 daemon 再修改端口\n", liveCfg.Bridge.Host, liveCfg.Bridge.Port)
			return 1
		}

		if online {
			raw, status, reqErr := requestLocalAPI(baseDir, http.MethodPut, "/api/config", cfg, 10*time.Second)
			if reqErr != nil {
				fmt.Fprintln(stderr, "推送配置到运行中的本地服务失败:", reqErr)
				return 1
			}
			if status == http.StatusUnauthorized {
				fmt.Fprintln(stderr, "本地服务拒绝写入（401 配对令牌不匹配），请同步配对令牌后重试")
				return 1
			}
			if status < 200 || status >= 300 {
				fmt.Fprintf(stderr, "本地服务写入配置失败 (HTTP %d): %s\n", status, strings.TrimSpace(string(raw)))
				return 1
			}
			fmt.Fprintln(stdout, string(raw))
			return 0
		}
		if err := config.Save(baseDir, cfg); err != nil {
			fmt.Fprintln(stderr, "保存配置失败:", err)
			return 1
		}
		writeJSON(stdout, map[string]any{
			"ok":               true,
			"synced_to_daemon": false,
			"note":             "配置已写入 config.json，下次启动后端服务后将自动同步到浏览器插件",
			"config":           cfg,
		})
		return 0

	default:
		fmt.Fprintf(stderr, "未知 config 子操作 %q（支持: get | set）\n", sub)
		return 1
	}
}

func runColorMatchCommand(args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("color-match", flag.ContinueOnError)
	fs.SetOutput(stderr)
	refPath := fs.String("ref", "", "参考图片路径（如上一片段提取的尾帧）")
	srcPath := fs.String("src", "", "待调色图片路径（如洗图后的下一镜关键帧）")
	outPath := fs.String("out", "", "调色后输出图片路径")
	method := fs.String("method", string(colormatch.MethodHMMKLHM), "调色算法: hm-mkl-hm（默认） | mkl | oklab | reinhard")
	strength := fs.Float64("strength", 0.85, "调色融合强度 0.0~1.0（默认 0.85，兼顾色差消除与画面自然度）")
	preserveLuma := fs.Bool("preserve-luma", false, "保留原图明度(OKLab L)，仅对齐色相与饱和度")
	jpegQuality := fs.Int("jpeg-quality", 95, "输出 JPG 质量 (1~100)")
	if err := fs.Parse(args); err != nil {
		return 1
	}
	if strings.TrimSpace(*refPath) == "" || strings.TrimSpace(*srcPath) == "" || strings.TrimSpace(*outPath) == "" {
		fmt.Fprintln(stderr, "用法: XYQ-Studio.exe color-match --ref <上一镜尾帧> --src <洗图后图片> --out <输出图> [--method hm-mkl-hm|mkl|oklab|reinhard] [--strength 0.85] [--preserve-luma]")
		return 1
	}

	rep, err := colormatch.MatchFiles(*refPath, *srcPath, *outPath, colormatch.Options{
		Method:       colormatch.Method(*method),
		Strength:     *strength,
		PreserveLuma: *preserveLuma,
		JPEGQuality:  *jpegQuality,
	})
	if err != nil {
		fmt.Fprintln(stderr, "调色失败:", err)
		return 1
	}
	writeJSON(stdout, rep)
	return 0
}

func localBaseURL(cfg config.Config) string {
	return "http://" + net.JoinHostPort(cfg.Bridge.Host, strconv.Itoa(cfg.Bridge.Port))
}

// requestLocalAPI performs one loopback HTTP call and returns body, status code, and transport error.
func requestLocalAPI(baseDir, method, path string, body any, timeout time.Duration) ([]byte, int, error) {
	cfg, _ := config.Load(baseDir)
	tok, _ := config.EnsureToken(baseDir, cfg)
	url := localBaseURL(cfg) + path

	var reader io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, 0, err
		}
		reader = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Bridge-Token", tok)

	client := &http.Client{Timeout: timeout}
	resp, err := client.Do(req)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, resp.StatusCode, err
	}
	return raw, resp.StatusCode, nil
}

// loadConfigForPatch returns live daemon config when available, otherwise disk config.
// A 401 from a running daemon is reported as an error and never silently falls back to disk.
func loadConfigForPatch(baseDir string) (config.Config, bool, error) {
	raw, status, reqErr := requestLocalAPI(baseDir, http.MethodGet, "/api/config", nil, 5*time.Second)
	if reqErr == nil {
		if status == http.StatusUnauthorized {
			return config.Config{}, false, fmt.Errorf("本地服务在线但配对令牌不匹配（401），请同步配对令牌后重试")
		}
		if status >= 200 && status < 300 {
			var resp struct {
				Config config.Config `json:"config"`
			}
			if err := json.Unmarshal(raw, &resp); err != nil {
				return config.Config{}, false, fmt.Errorf("解析本地服务配置失败: %w", err)
			}
			return resp.Config, true, nil
		}
		return config.Config{}, false, fmt.Errorf("读取本地服务配置失败 (HTTP %d): %s", status, strings.TrimSpace(string(raw)))
	}
	cfg, err := config.Load(baseDir)
	if err != nil {
		return config.Config{}, false, err
	}
	return cfg, false, nil
}

func callLocalAPI(baseDir, method, path string, body any, stdout, stderr io.Writer) int {
	cfg, _ := config.Load(baseDir)
	tok, _ := config.EnsureToken(baseDir, cfg)
	url := localBaseURL(cfg) + path

	var reader io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		reader = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 1
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Bridge-Token", tok)

	timeout := 12 * time.Minute
	if cfg.AgentDefaults.TaskTimeoutSeconds > 0 {
		candidate := time.Duration(cfg.AgentDefaults.TaskTimeoutSeconds+120) * time.Second
		if candidate > timeout {
			timeout = candidate
		}
	}
	client := &http.Client{Timeout: timeout}
	resp, err := client.Do(req)
	if err != nil {
		fmt.Fprintf(stderr, "无法连接本地服务 %s（请先启动 XYQ-Studio.exe 或 XYQ-Studio.exe serve）: %v\n", url, err)
		return 1
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	fmt.Fprintln(stdout, string(raw))
	if resp.StatusCode >= 400 {
		return 1
	}
	var envelope struct {
		OK *bool `json:"ok"`
	}
	if json.Unmarshal(raw, &envelope) == nil && envelope.OK != nil && !*envelope.OK {
		return 1
	}
	return 0
}

func writeJSON(w io.Writer, v any) {
	b, _ := json.MarshalIndent(v, "", "  ")
	fmt.Fprintln(w, string(b))
}

func printHelp(w io.Writer) {
	fmt.Fprintf(w, `%s (%s) — 纯后端 CLI & 浏览器插件回环服务

用法:
  XYQ-Studio.exe [serve] [--port 18765]        挂起纯后端回环服务（127.0.0.1），所有 UI 在浏览器插件控制台查看
  XYQ-Studio.exe status                        查询本地 Bridge、扩展连接与多 Agent 窗口状态
  XYQ-Studio.exe agents                        列出所有独立窗口 Agent 会话
  XYQ-Studio.exe run [flags]                   向指定 Agent 窗口派发 Agent 模式任务（默认 GLM 5.3）
  XYQ-Studio.exe config get                    查看当前配置（与浏览器插件双向同步）
  XYQ-Studio.exe config set [flags]            修改配置并实时同步至浏览器插件（如 --agent-model "GLM 5.3"）
  XYQ-Studio.exe color-match [flags]           洗图尾帧色差对齐（--ref 尾帧 --src 洗图 --out 输出）
  XYQ-Studio.exe reload-scripts                重新读取 scripts/ 并热重载至浏览器插件
  XYQ-Studio.exe dispatch [flags]              发送底层插件指令（如 inspect_dom）
  XYQ-Studio.exe stop / resume                 全局紧急停止 / 解除停止
  XYQ-Studio.exe doctor                        环境与配置自检
  XYQ-Studio.exe init <项目名>                  初始化短剧复刻项目目录
  XYQ-Studio.exe validate <路径>                分镜红线校验
  XYQ-Studio.exe assemble --out ...            FFmpeg 本地无损拼接成片
  XYQ-Studio.exe token [--rotate]              查看或轮换本地配对令牌
`, buildinfo.AppName, buildinfo.Version)
}
