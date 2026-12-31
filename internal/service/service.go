package service

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"xyqstudio/internal/agentpolicy"
	"xyqstudio/internal/bridge"
	"xyqstudio/internal/buildinfo"
	"xyqstudio/internal/config"
	"xyqstudio/internal/diag"
	"xyqstudio/internal/pipeline"
	"xyqstudio/internal/scheduler"
	"xyqstudio/internal/scripts"
)

type LogEntry struct {
	Time    string `json:"time"`
	Level   string `json:"level"`
	Source  string `json:"source"`
	Message string `json:"message"`
}

// AgentTaskRequest is the unified request for executing any image/video/audio/canvas/ffmpeg
// task through a dedicated Xiaoyunque Agent Mode browser window and sticky thread.
type AgentTaskRequest struct {
	AgentID          string               `json:"agent_id"`
	AgentLabel       string               `json:"agent_label,omitempty"`
	Kind             agentpolicy.TaskKind `json:"kind"`
	Prompt           string               `json:"prompt"`
	RawPrompt        bool                 `json:"raw_prompt,omitempty"`
	AgentModel       string               `json:"agent_model,omitempty"`
	VideoModel       string               `json:"video_model,omitempty"`
	VideoRatio       string               `json:"video_ratio,omitempty"`
	VideoResolution  string               `json:"video_resolution,omitempty"`
	VideoDurationSec int                  `json:"video_duration_sec,omitempty"`
	ImageModel       string               `json:"image_model,omitempty"`
	ImageRatio       string               `json:"image_ratio,omitempty"`
	ImageResolution  string               `json:"image_resolution,omitempty"`
	ImageCount       int                  `json:"image_count,omitempty"`
	AudioModel       string               `json:"audio_model,omitempty"`
	ReferenceFiles   []string             `json:"reference_files,omitempty"`
	OutputDir        string               `json:"output_dir,omitempty"`
	OutputFile       string               `json:"output_file,omitempty"`
	NewSession       bool                 `json:"new_session,omitempty"`
	NewWindow        bool                 `json:"new_window,omitempty"`
	SubmitOnly       bool                 `json:"submit_only,omitempty"`
	TimeoutSeconds   int                  `json:"timeout_seconds,omitempty"`
}

// AgentTaskResult reports the completed media URLs, local saved paths, thread binding, and credits.
type AgentTaskResult struct {
	OK               bool     `json:"ok"`
	NeedsAgentReview bool     `json:"needs_agent_review,omitempty"`
	SuggestedReply   string   `json:"suggested_reply,omitempty"`
	AgentID          string   `json:"agent_id"`
	WindowID         int      `json:"window_id"`
	TabID            int      `json:"tab_id"`
	ThreadID         string   `json:"thread_id"`
	ThreadURL        string   `json:"thread_url"`
	AgentModel       string   `json:"agent_model"`
	ReusedSession    bool     `json:"reused_session"`
	AutoReplies      int      `json:"auto_replies"`
	ImageURLs        []string `json:"image_urls,omitempty"`
	VideoURLs        []string `json:"video_urls,omitempty"`
	AudioURLs        []string `json:"audio_urls,omitempty"`
	SavedFiles       []string `json:"saved_files,omitempty"`
	AgentReply       string   `json:"agent_reply,omitempty"`
	CreditsBefore    *int     `json:"credits_before,omitempty"`
	CreditsAfter     *int     `json:"credits_after,omitempty"`
	ElapsedMs        int64    `json:"elapsed_ms"`
	Error            string   `json:"error,omitempty"`
}

// Service is the central application facade shared by GUI, HTTP API, and CLI.
type Service struct {
	baseDir    string
	mu         sync.RWMutex
	cfgMu      sync.Mutex
	cfg        config.Config
	token      string
	scriptsMgr *scripts.Manager
	sched      *scheduler.Scheduler
	bridgeSrv  *bridge.Server
	logs       []LogEntry
	issues     []diag.Issue
}

func New(baseDir string) (*Service, error) {
	cfg, err := config.Load(baseDir)
	if err != nil {
		return nil, err
	}
	tok, err := config.EnsureToken(baseDir, cfg)
	if err != nil {
		return nil, err
	}
	scriptsDir := config.ResolvePath(baseDir, cfg.Paths.ScriptsDir)
	scriptsMgr, err := scripts.NewManager(scriptsDir)
	if err != nil {
		// Keep running in degraded mode and surface structured diagnostic.
		_ = os.MkdirAll(scriptsDir, 0o755)
	}
	sched := scheduler.New()
	s := &Service{
		baseDir:    baseDir,
		cfg:        cfg,
		token:      tok,
		scriptsMgr: scriptsMgr,
		sched:      sched,
	}
	if err != nil {
		s.AddIssue(diag.New("XYQ-SCR-001", diag.SeverityWarn, "scripts", "热加载脚本初始化异常", err.Error(), "检查 scripts/xyq_selectors.json 格式"))
	}
	s.bridgeSrv = bridge.NewServer(cfg.Bridge, tok, scriptsMgr, sched, func(level, source, message string) {
		s.AddLog(level, source, "%s", message)
	})
	s.bridgeSrv.SetFullConfig(cfg)
	s.AddLog("info", "system", "%s %s 已初始化（工作目录：%s）", buildinfo.AppName, buildinfo.Version, baseDir)
	return s, nil
}

func (s *Service) BaseDir() string                 { return s.baseDir }
func (s *Service) Bridge() *bridge.Server          { return s.bridgeSrv }
func (s *Service) Scheduler() *scheduler.Scheduler { return s.sched }
func (s *Service) Scripts() *scripts.Manager       { return s.scriptsMgr }

func (s *Service) Config() config.Config {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.cfg
}

func (s *Service) Token() string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.token
}

func (s *Service) UpdateConfig(next config.Config) error {
	s.cfgMu.Lock()
	defer s.cfgMu.Unlock()
	next.Normalize()
	if err := config.Save(s.baseDir, next); err != nil {
		return err
	}
	s.mu.Lock()
	s.cfg = next
	s.mu.Unlock()
	s.bridgeSrv.BroadcastConfig(context.Background(), next)
	s.AddLog("info", "config", "配置已保存并同步至插件（默认推理模型：%s，端口：%d）", next.AgentDefaults.AgentModel, next.Bridge.Port)
	return nil
}

func (s *Service) UpdateUIState(ui config.UIState) error {
	cfg := s.Config()
	cfg.UI = ui
	return s.UpdateConfig(cfg)
}

func (s *Service) RotateToken() (string, error) {
	tok, err := config.RotateToken(s.baseDir, s.Config())
	if err != nil {
		return "", err
	}
	s.mu.Lock()
	s.token = tok
	s.mu.Unlock()
	s.bridgeSrv.UpdateToken(tok)
	s.AddLog("warn", "security", "配对令牌已轮换，请在浏览器扩展面板中更新令牌")
	return tok, nil
}

func (s *Service) AddLog(level, source, format string, args ...any) {
	entry := LogEntry{
		Time:    time.Now().Format("15:04:05"),
		Level:   level,
		Source:  source,
		Message: fmt.Sprintf(format, args...),
	}
	s.mu.Lock()
	s.logs = append(s.logs, entry)
	if len(s.logs) > 300 {
		s.logs = s.logs[len(s.logs)-300:]
	}
	s.mu.Unlock()
}

func (s *Service) Logs() []LogEntry {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]LogEntry, len(s.logs))
	copy(out, s.logs)
	return out
}

func (s *Service) ClearLogs() {
	s.mu.Lock()
	s.logs = nil
	s.mu.Unlock()
}

func (s *Service) AddIssue(issue diag.Issue) {
	s.mu.Lock()
	s.issues = append(s.issues, issue)
	if len(s.issues) > 100 {
		s.issues = s.issues[len(s.issues)-100:]
	}
	s.mu.Unlock()
}

func (s *Service) Issues() []diag.Issue {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]diag.Issue, len(s.issues))
	copy(out, s.issues)
	return out
}

func (s *Service) WorkspaceSnapshot() map[string]any {
	cfg := s.Config()
	wsDir := config.ResolvePath(s.baseDir, cfg.Paths.WorkspaceDir)
	pricing, _ := pipeline.LoadPricing(s.baseDir, cfg)
	return map[string]any{
		"app_name":      buildinfo.AppName,
		"version":       buildinfo.Version,
		"base_dir":      s.baseDir,
		"config":        cfg,
		"token_preview": maskToken(s.Token()),
		"token":         s.Token(),
		"bridge":        s.bridgeSrv.Status(),
		"projects":      pipeline.ListProjects(wsDir),
		"doctor":        pipeline.Doctor(s.baseDir, cfg),
		"pricing":       pricing,
		"issues":        s.Issues(),
		"agent_report":  diag.FormatAgentReport(s.Issues()),
	}
}

func maskToken(tok string) string {
	if len(tok) <= 8 {
		return "****"
	}
	return tok[:4] + "…" + tok[len(tok)-4:]
}

// EnsureAgentWindow guarantees that agentID has a dedicated isolated browser window & tab.
func (s *Service) EnsureAgentWindow(ctx context.Context, agentID, label, agentModel string, forceNewWindow bool, gen uint64) (scheduler.AgentSession, bool, error) {
	sess, ok := s.sched.Get(agentID)
	if !ok || sess.Generation != gen {
		return scheduler.AgentSession{}, false, fmt.Errorf("Agent [%s] 会话已被关闭或重置", agentID)
	}
	if !forceNewWindow && sess.WindowID > 0 && sess.TabID > 0 && sess.Status != scheduler.StatusDetached {
		// Verify the tab still exists in the browser.
		chk, err := s.bridgeSrv.Dispatch(ctx, "check_login", map[string]any{
			"tab_id": sess.TabID,
		}, 15*time.Second)
		if err == nil && chk.OK && s.sched.IsCurrent(agentID, gen) {
			return sess, false, nil
		}
		s.AddLog("warn", "scheduler", "Agent [%s] 原窗口不可达，正在重新分配独立浏览器窗口", agentID)
	}

	if forceNewWindow && sess.TabID > 0 {
		_, _ = s.bridgeSrv.Dispatch(ctx, "close_window", map[string]any{
			"tab_id": sess.TabID,
		}, 10*time.Second)
	}
	if !s.sched.IsCurrent(agentID, gen) {
		return scheduler.AgentSession{}, false, fmt.Errorf("Agent [%s] 会话已被关闭或重置", agentID)
	}
	openPayload := map[string]any{
		"agent_id": agentID,
		"url":      buildinfo.DefaultURL,
		"focused":  true,
	}
	if sess.WindowID > 0 {
		openPayload["window_id"] = sess.WindowID
	}
	res, err := s.bridgeSrv.Dispatch(ctx, "open_agent_window", openPayload, 35*time.Second)
	if err != nil {
		return scheduler.AgentSession{}, false, fmt.Errorf("为 Agent [%s] 打开任务标签页失败: %w", agentID, err)
	}
	wid := intFromAny(res.Result["window_id"])
	tid := intFromAny(res.Result["tab_id"])
	urlStr, _ := res.Result["url"].(string)
	if wid <= 0 || tid <= 0 {
		return scheduler.AgentSession{}, false, fmt.Errorf("扩展未返回有效 window_id/tab_id: %v", res.Result)
	}
	bound, bindOK := s.sched.BindWindowFor(agentID, gen, wid, tid, urlStr, agentModel)
	if !bindOK {
		return scheduler.AgentSession{}, false, fmt.Errorf("Agent [%s] 会话已被关闭或重置", agentID)
	}
	if label != "" {
		bound.Label = label
	}
	s.AddLog("info", "scheduler", "Agent [%s] 已分配独立浏览器窗口 window=%d tab=%d", agentID, wid, tid)

	// Wait for page hydration (prompt input ready).
	deadline := time.Now().Add(20 * time.Second)
	for time.Now().Before(deadline) {
		if !s.sched.IsCurrent(agentID, gen) {
			return scheduler.AgentSession{}, false, fmt.Errorf("Agent [%s] 会话已被关闭或重置", agentID)
		}
		chk, err := s.bridgeSrv.Dispatch(ctx, "check_login", map[string]any{"tab_id": tid}, 10*time.Second)
		if err == nil && chk.OK {
			if hasInput, _ := chk.Result["has_prompt_input"].(bool); hasInput {
				time.Sleep(1200 * time.Millisecond)
				break
			}
		}
		time.Sleep(1200 * time.Millisecond)
	}
	return bound, true, nil
}

// RunAgentTask executes an image/video/audio/canvas/ffmpeg task in Xiaoyunque Agent Mode
// with strict multi-Agent window isolation, single-Agent sticky session reuse, GLM 5.3 default,
// skill-free enforcement, and automatic rejection of Xiaoyunque Agent suggestions.
func (s *Service) RunAgentTask(ctx context.Context, req AgentTaskRequest) (AgentTaskResult, error) {
	start := time.Now()
	cfg := s.Config()
	if req.Kind == "" {
		req.Kind = agentpolicy.TaskImage
	}
	if strings.TrimSpace(req.AgentID) == "" {
		req.AgentID = "default"
	}

	spec := agentpolicy.TaskSpec{
		Kind:             req.Kind,
		Prompt:           req.Prompt,
		RawPrompt:        req.RawPrompt,
		AgentModel:       req.AgentModel,
		VideoModel:       req.VideoModel,
		VideoRatio:       req.VideoRatio,
		VideoResolution:  req.VideoResolution,
		VideoDurationSec: req.VideoDurationSec,
		ImageModel:       req.ImageModel,
		ImageRatio:       req.ImageRatio,
		ImageResolution:  req.ImageResolution,
		ImageCount:       req.ImageCount,
		AudioModel:       req.AudioModel,
	}
	effectiveAgentModel := agentpolicy.EffectiveAgentModel(spec, cfg.AgentDefaults)

	// Acquire per-agent mutex (parallel across different agents, serial within one agent).
	sess, release := s.sched.Acquire(req.AgentID, req.AgentLabel, effectiveAgentModel)
	defer release()
	gen := sess.Generation

	taskID := fmt.Sprintf("task_%d", time.Now().UnixMilli())
	var finalErr error
	autoReplies := 0
	if !s.sched.MarkRunningFor(req.AgentID, gen, taskID, fmt.Sprintf("%s: %s", req.Kind, truncate(req.Prompt, 36))) {
		finalErr = fmt.Errorf("Agent [%s] 会话已被关闭或重置", req.AgentID)
		return AgentTaskResult{OK: false, AgentID: req.AgentID, Error: finalErr.Error(), ElapsedMs: time.Since(start).Milliseconds()}, finalErr
	}
	defer func() {
		s.sched.MarkFinishedFor(req.AgentID, gen, string(req.Kind), autoReplies, finalErr)
	}()

	// 1. Ensure dedicated isolated browser window for this Agent.
	sess, createdWindow, err := s.EnsureAgentWindow(ctx, req.AgentID, req.AgentLabel, effectiveAgentModel, req.NewWindow, gen)
	if err != nil {
		finalErr = err
		return AgentTaskResult{OK: false, AgentID: req.AgentID, Error: err.Error(), ElapsedMs: time.Since(start).Milliseconds()}, err
	}

	// 2. Single-Agent sticky session reuse: only navigate to fresh home if explicitly requested.
	reusedSession := !createdWindow && !req.NewSession && sess.ThreadID != ""
	if req.NewSession && !createdWindow {
		if !s.sched.ResetThreadFor(req.AgentID, gen) {
			finalErr = fmt.Errorf("Agent [%s] 会话已被关闭或重置", req.AgentID)
			return AgentTaskResult{OK: false, AgentID: req.AgentID, Error: finalErr.Error(), ElapsedMs: time.Since(start).Milliseconds()}, finalErr
		}
		_, _ = s.bridgeSrv.Dispatch(ctx, "navigate_tab", map[string]any{
			"tab_id": sess.TabID,
			"url":    buildinfo.DefaultURL,
			"focus":  false,
			"wait":   true,
		}, 30*time.Second)
		time.Sleep(1500 * time.Millisecond)
		reusedSession = false
	}

	// 3. Configure Agent Mode preferences (Mode=Agent模式, Reasoning Model=GLM 5.3, Video/Image prefs, Clear Skills).
	prefPayload := map[string]any{
		"tab_id":          sess.TabID,
		"agent_id":        req.AgentID,
		"mode":            cfg.AgentDefaults.Mode,
		"agent_model":     effectiveAgentModel,
		"disallow_skills": cfg.AgentDefaults.DisallowSkills,
		"task_type":       string(req.Kind),
	}
	if req.Kind == agentpolicy.TaskImage {
		prefPayload["image_model"] = firstNonEmpty(req.ImageModel, cfg.AgentDefaults.ImageModel)
		prefPayload["image_ratio"] = firstNonEmpty(req.ImageRatio, cfg.AgentDefaults.ImageRatio)
		prefPayload["image_resolution"] = firstNonEmpty(req.ImageResolution, cfg.AgentDefaults.ImageResolution)
		if req.ImageCount > 0 {
			prefPayload["image_count"] = fmt.Sprintf("%d张", req.ImageCount)
		}
	} else if req.Kind == agentpolicy.TaskVideo {
		prefPayload["video_model"] = firstNonEmpty(req.VideoModel, cfg.AgentDefaults.VideoModel)
		prefPayload["video_ratio"] = firstNonEmpty(req.VideoRatio, cfg.AgentDefaults.VideoRatio)
		prefPayload["video_resolution"] = firstNonEmpty(req.VideoResolution, cfg.AgentDefaults.VideoResolution)
		if req.VideoDurationSec > 0 {
			prefPayload["video_duration"] = fmt.Sprintf("%d秒", req.VideoDurationSec)
		}
	} else if req.Kind == agentpolicy.TaskAudio {
		prefPayload["audio_model"] = firstNonEmpty(req.AudioModel, cfg.AgentDefaults.AudioModel)
	}
	if !reusedSession || req.AgentModel != "" || req.ImageModel != "" || req.VideoModel != "" || req.AudioModel != "" ||
		req.ImageRatio != "" || req.ImageResolution != "" || req.VideoRatio != "" || req.VideoResolution != "" ||
		req.VideoDurationSec > 0 || req.ImageCount > 0 {
		prefRes, prefErr := s.bridgeSrv.Dispatch(ctx, "configure_agent_preferences", prefPayload, 45*time.Second)
		if prefErr != nil {
			s.AddLog("warn", "agent", "Agent [%s] 偏好设置提示: %v（将继续尝试提交）", req.AgentID, prefErr)
		} else {
			s.AddLog("info", "agent", "Agent [%s] 已配置 Agent模式 (推理模型=%s, 技能禁用=%v)", req.AgentID, effectiveAgentModel, cfg.AgentDefaults.DisallowSkills)
			_ = prefRes
		}
	}

	// 4. Upload local reference files one-by-one to avoid large WS frames, verifying each attachment actually mounted.
	for idx, refPath := range req.ReferenceFiles {
		enc, encErr := encodeLocalFile(refPath)
		if encErr != nil {
			finalErr = encErr
			return AgentTaskResult{OK: false, AgentID: req.AgentID, WindowID: sess.WindowID, TabID: sess.TabID, Error: encErr.Error()}, encErr
		}
		upRes, upErr := s.bridgeSrv.Dispatch(ctx, "upload_files", map[string]any{
			"tab_id": sess.TabID,
			"files":  []map[string]any{enc},
		}, 60*time.Second)
		if upErr != nil || !upRes.OK {
			if upErr != nil {
				finalErr = fmt.Errorf("上传参考素材 [%d/%d] %s 失败: %w", idx+1, len(req.ReferenceFiles), filepath.Base(refPath), upErr)
			} else {
				finalErr = fmt.Errorf("上传参考素材 [%d/%d] %s 失败: %s", idx+1, len(req.ReferenceFiles), filepath.Base(refPath), upRes.Error)
			}
			return AgentTaskResult{OK: false, AgentID: req.AgentID, WindowID: sess.WindowID, TabID: sess.TabID, Error: finalErr.Error()}, finalErr
		}
		if verified, ok := upRes.Result["verified"].(bool); ok && !verified {
			finalErr = fmt.Errorf("参考素材 [%d/%d] %s 未在输入框中确认挂载（已中止提交以防无素材空跑扣分）: %v", idx+1, len(req.ReferenceFiles), filepath.Base(refPath), upRes.Result)
			return AgentTaskResult{OK: false, AgentID: req.AgentID, WindowID: sess.WindowID, TabID: sess.TabID, Error: finalErr.Error()}, finalErr
		}
		s.AddLog("info", "agent", "Agent [%s] 已挂载参考素材 [%d/%d]: %s", req.AgentID, idx+1, len(req.ReferenceFiles), filepath.Base(refPath))
		time.Sleep(1100 * time.Millisecond)
	}

	// 5. Compile pure-executor prompt & snapshot baseline before clicking send.
	compiledPrompt := agentpolicy.CompileExecutorPrompt(spec, cfg.AgentDefaults)
	includeAudio := req.Kind == agentpolicy.TaskAudio
	subRes, subErr := s.bridgeSrv.Dispatch(ctx, "agent_submit", map[string]any{
		"tab_id":          sess.TabID,
		"agent_id":        req.AgentID,
		"task_type":       string(req.Kind),
		"prompt":          compiledPrompt,
		"disallow_skills": cfg.AgentDefaults.DisallowSkills,
		"reuse_session":   reusedSession,
		"include_audio":   includeAudio,
	}, 45*time.Second)
	if subErr != nil || !subRes.OK {
		if subErr != nil {
			finalErr = fmt.Errorf("提交 Agent 任务失败: %w", subErr)
		} else {
			finalErr = fmt.Errorf("提交 Agent 任务失败: %s", subRes.Error)
		}
		return AgentTaskResult{OK: false, AgentID: req.AgentID, WindowID: sess.WindowID, TabID: sess.TabID, Error: finalErr.Error()}, finalErr
	}

	creditsBefore := ptrIntFromAny(subRes.Result["credits_before"])
	baselineImages := stringSliceFromAny(subRes.Result["baseline_images"])
	baselineVideos := stringSliceFromAny(subRes.Result["baseline_videos"])
	baselineAudios := stringSliceFromAny(subRes.Result["baseline_audios"])

	if tid, _ := subRes.Result["thread_id"].(string); tid != "" {
		u, _ := subRes.Result["url"].(string)
		s.sched.BindThreadFor(req.AgentID, gen, tid, u)
		sess.ThreadID = tid
		sess.ThreadURL = u
	}

	if req.SubmitOnly {
		return AgentTaskResult{
			OK:            true,
			AgentID:       req.AgentID,
			WindowID:      sess.WindowID,
			TabID:         sess.TabID,
			ThreadID:      sess.ThreadID,
			ThreadURL:     sess.ThreadURL,
			AgentModel:    effectiveAgentModel,
			ReusedSession: reusedSession,
			CreditsBefore: creditsBefore,
			ElapsedMs:     time.Since(start).Milliseconds(),
		}, nil
	}

	// 6. Poll progress, capture thread_id, auto-reject any Agent suggestions, and collect new media.
	timeoutSec := req.TimeoutSeconds
	if timeoutSec <= 0 {
		timeoutSec = cfg.AgentDefaults.TaskTimeoutSeconds
	}
	pollInterval := time.Duration(cfg.AgentDefaults.PollIntervalSeconds) * time.Second
	deadline := time.Now().Add(time.Duration(timeoutSec) * time.Second)
	baseImgSet := toSet(baselineImages)
	baseVidSet := toSet(baselineVideos)
	baseAudSet := toSet(baselineAudios)

	var newImages, newVideos, newAudios []string
	var lastReply string
	var creditsAfter *int
	idleTicks := 0
	consecutiveFailures := 0

	buildFailure := func(failErr error) AgentTaskResult {
		finalErr = failErr
		return AgentTaskResult{
			OK:            false,
			AgentID:       req.AgentID,
			WindowID:      sess.WindowID,
			TabID:         sess.TabID,
			ThreadID:      sess.ThreadID,
			ThreadURL:     sess.ThreadURL,
			AgentModel:    effectiveAgentModel,
			ReusedSession: reusedSession,
			AutoReplies:   autoReplies,
			AgentReply:    lastReply,
			CreditsBefore: creditsBefore,
			CreditsAfter:  creditsAfter,
			ElapsedMs:     time.Since(start).Milliseconds(),
			Error:         failErr.Error(),
		}
	}

	for time.Now().Before(deadline) {
		select {
		case <-ctx.Done():
			return buildFailure(ctx.Err()), ctx.Err()
		case <-time.After(pollInterval):
		}

		if !s.sched.IsCurrent(req.AgentID, gen) {
			failErr := fmt.Errorf("Agent [%s] 会话已被关闭或重置", req.AgentID)
			return buildFailure(failErr), failErr
		}
		if curSess, ok := s.sched.Get(req.AgentID); ok && curSess.Status == scheduler.StatusDetached {
			failErr := fmt.Errorf("Agent [%s] 的浏览器窗口或标签页已关闭", req.AgentID)
			return buildFailure(failErr), failErr
		}

		prog, pErr := s.bridgeSrv.Dispatch(ctx, "get_progress", map[string]any{
			"tab_id":        sess.TabID,
			"agent_id":      req.AgentID,
			"include_audio": includeAudio,
		}, 25*time.Second)
		if pErr != nil || !prog.OK {
			switch prog.ErrorCode {
			case "TAB_NOT_FOUND", "EXTENSION_DISCONNECTED", "TAB_CLOSED", "NO_XYQ_TAB":
				failErr := fmt.Errorf("浏览器标签页或扩展连接不可用 (%s): %s", prog.ErrorCode, prog.Error)
				return buildFailure(failErr), failErr
			}
			consecutiveFailures++
			if consecutiveFailures >= 5 {
				msg := prog.Error
				if pErr != nil {
					msg = pErr.Error()
				}
				failErr := fmt.Errorf("轮询连续失败 %d 次: %s", consecutiveFailures, msg)
				return buildFailure(failErr), failErr
			}
			continue
		}
		consecutiveFailures = 0
		r := prog.Result
		if tid, _ := r["thread_id"].(string); tid != "" && tid != sess.ThreadID {
			u, _ := r["url"].(string)
			s.sched.BindThreadFor(req.AgentID, gen, tid, u)
			sess.ThreadID = tid
			sess.ThreadURL = u
		}
		if c := ptrIntFromAny(r["credits"]); c != nil {
			creditsAfter = c
		}
		generating, _ := r["generating"].(bool)
		needsInput, _ := r["needs_user_input"].(bool)
		fastFail, _ := r["fast_fail"].(bool)
		agentReply, _ := r["agent_reply"].(string)
		lastReply = agentReply

		if fastFail || (!generating && agentpolicy.IsFatalAgentError(agentReply)) {
			finalErr = fmt.Errorf("小云雀任务触发快速失败: %s", truncate(agentReply, 160))
			return AgentTaskResult{
				OK:            false,
				AgentID:       req.AgentID,
				WindowID:      sess.WindowID,
				TabID:         sess.TabID,
				ThreadID:      sess.ThreadID,
				ThreadURL:     sess.ThreadURL,
				AgentModel:    effectiveAgentModel,
				ReusedSession: reusedSession,
				AutoReplies:   autoReplies,
				AgentReply:    lastReply,
				CreditsBefore: creditsBefore,
				CreditsAfter:  creditsAfter,
				ElapsedMs:     time.Since(start).Milliseconds(),
				Error:         finalErr.Error(),
			}, finalErr
		}

		curImgs := diffNew(stringSliceFromAny(r["images"]), baseImgSet)
		curVids := diffNew(stringSliceFromAny(r["videos"]), baseVidSet)
		curAuds := diffNew(stringSliceFromAny(r["audios"]), baseAudSet)

		// Check completion by task kind
		completed := false
		switch req.Kind {
		case agentpolicy.TaskImage:
			if len(curImgs) > 0 && !generating {
				newImages = curImgs
				completed = true
			}
		case agentpolicy.TaskVideo, agentpolicy.TaskFFmpegConcat:
			if len(curVids) > 0 && !generating {
				newVideos = curVids
				completed = true
			}
		case agentpolicy.TaskAudio:
			if len(curAuds) > 0 && !generating {
				newAudios = curAuds
				completed = true
			}
		default:
			if (len(curImgs) > 0 || len(curVids) > 0 || len(curAuds) > 0) && !generating {
				newImages, newVideos, newAudios = curImgs, curVids, curAuds
				completed = true
			}
		}
		if completed {
			break
		}

		if !generating {
			idleTicks++
		} else {
			idleTicks = 0
		}

		// Two-stage Agent-in-the-loop review: NEVER auto-send reply_agent blindly from script.
		// If Xiaoyunque appears to pause with a suggestion/question before any credits are spent or media produced,
		// return NeedsAgentReview=true + AgentReply + SuggestedReply so the host Agent makes the final decision.
		creditsSpent := creditsBefore != nil && creditsAfter != nil && *creditsAfter < *creditsBefore
		hasAnyNewMedia := len(curImgs) > 0 || len(curVids) > 0 || len(curAuds) > 0
		if !creditsSpent && !hasAnyNewMedia && idleTicks >= 3 {
			shouldPauseForReview := !generating && !agentpolicy.IsFatalAgentError(agentReply) && !agentpolicy.IsCompletionReply(agentReply) && (needsInput || agentpolicy.ShouldAutoReject(agentReply))
			if shouldPauseForReview && !strings.Contains(agentReply, "按原指令直接执行即可") && !strings.Contains(agentReply, "【直接执行｜") {
				refusal := agentpolicy.DefaultRefusalReply(req.Kind)
				s.AddLog("warn", "agent", "Agent [%s] 检测到小云雀疑似暂停反问，已交回宿主 Agent 二次研判（禁止脚本擅自发送回复）", req.AgentID)
				reviewErr := fmt.Errorf("检测到小云雀疑似暂停反问，已交由宿主 Agent 二次研判，脚本未自动发送回复")
				finalErr = reviewErr
				return AgentTaskResult{
					OK:               false,
					NeedsAgentReview: true,
					SuggestedReply:   refusal,
					AgentID:          req.AgentID,
					WindowID:         sess.WindowID,
					TabID:            sess.TabID,
					ThreadID:         sess.ThreadID,
					ThreadURL:        sess.ThreadURL,
					AgentModel:       effectiveAgentModel,
					ReusedSession:    reusedSession,
					AutoReplies:      autoReplies,
					AgentReply:       lastReply,
					CreditsBefore:    creditsBefore,
					CreditsAfter:     creditsAfter,
					ElapsedMs:        time.Since(start).Milliseconds(),
					Error:            reviewErr.Error(),
				}, reviewErr
			}
		}
	}

	if len(newImages) == 0 && len(newVideos) == 0 && len(newAudios) == 0 {
		finalErr = fmt.Errorf("等待小云雀 Agent 输出超时 (%ds)", timeoutSec)
		return AgentTaskResult{
			OK:            false,
			AgentID:       req.AgentID,
			WindowID:      sess.WindowID,
			TabID:         sess.TabID,
			ThreadID:      sess.ThreadID,
			ThreadURL:     sess.ThreadURL,
			AgentModel:    effectiveAgentModel,
			ReusedSession: reusedSession,
			AutoReplies:   autoReplies,
			AgentReply:    lastReply,
			CreditsBefore: creditsBefore,
			CreditsAfter:  creditsAfter,
			ElapsedMs:     time.Since(start).Milliseconds(),
			Error:         finalErr.Error(),
		}, finalErr
	}

	// 7. Download generated media locally if OutputDir or OutputFile is requested.
	var savedFiles []string
	var targetURLs []string
	defaultExt := ".png"
	switch req.Kind {
	case agentpolicy.TaskImage:
		targetURLs = newImages
		defaultExt = ".png"
	case agentpolicy.TaskVideo, agentpolicy.TaskFFmpegConcat:
		targetURLs = newVideos
		defaultExt = ".mp4"
	case agentpolicy.TaskAudio:
		targetURLs = newAudios
		defaultExt = ".mp3"
	default:
		targetURLs = append(append(targetURLs, newImages...), newVideos...)
	}

	if req.OutputFile != "" && len(targetURLs) > 0 {
		if dlErr := downloadMedia(ctx, targetURLs[0], req.OutputFile); dlErr == nil {
			savedFiles = append(savedFiles, req.OutputFile)
		} else {
			s.AddLog("warn", "download", "下载产物失败 %s: %v", req.OutputFile, dlErr)
		}
	} else if req.OutputDir != "" && len(targetURLs) > 0 {
		_ = os.MkdirAll(req.OutputDir, 0o755)
		safeAgentID := sanitizeFileComponent(req.AgentID)
		for i, u := range targetURLs {
			fname := fmt.Sprintf("%s_%s_%02d%s", safeAgentID, time.Now().Format("150405"), i+1, defaultExt)
			dest := filepath.Join(req.OutputDir, fname)
			if dlErr := downloadMedia(ctx, u, dest); dlErr == nil {
				savedFiles = append(savedFiles, dest)
			}
		}
	}

	s.AddLog("info", "agent", "Agent [%s] 任务完成 (thread=%s, 图像=%d 视频=%d 音频=%d, 落盘=%d)", req.AgentID, sess.ThreadID, len(newImages), len(newVideos), len(newAudios), len(savedFiles))
	return AgentTaskResult{
		OK:            true,
		AgentID:       req.AgentID,
		WindowID:      sess.WindowID,
		TabID:         sess.TabID,
		ThreadID:      sess.ThreadID,
		ThreadURL:     sess.ThreadURL,
		AgentModel:    effectiveAgentModel,
		ReusedSession: reusedSession,
		AutoReplies:   autoReplies,
		ImageURLs:     newImages,
		VideoURLs:     newVideos,
		AudioURLs:     newAudios,
		SavedFiles:    savedFiles,
		AgentReply:    lastReply,
		CreditsBefore: creditsBefore,
		CreditsAfter:  creditsAfter,
		ElapsedMs:     time.Since(start).Milliseconds(),
	}, nil
}

func encodeLocalFile(p string) (map[string]any, error) {
	info, err := os.Stat(p)
	if err != nil {
		return nil, err
	}
	if info.IsDir() {
		return nil, errors.New("上传素材路径不能是目录")
	}
	if info.Size() > 25*1024*1024 {
		return nil, errors.New("单个上传素材超过 25MB 上限")
	}
	data, err := os.ReadFile(p)
	if err != nil {
		return nil, err
	}
	if len(data) > 25*1024*1024 {
		return nil, errors.New("单个上传素材超过 25MB 上限")
	}
	ext := strings.ToLower(filepath.Ext(p))
	mt := mime.TypeByExtension(ext)
	if mt == "" {
		mt = "application/octet-stream"
	}
	return map[string]any{
		"name":      filepath.Base(p),
		"filename":  filepath.Base(p),
		"mime_type": mt,
		"base64":    base64.StdEncoding.EncodeToString(data),
	}, nil
}

const maxDownloadBytes = 512 << 20

func downloadMedia(ctx context.Context, rawURL, destPath string) error {
	dir := filepath.Dir(destPath)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
	client := &http.Client{Timeout: 90 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		return fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	if resp.ContentLength > maxDownloadBytes {
		return fmt.Errorf("产物过大 (%d 字节)，超过 512MB 上限", resp.ContentLength)
	}
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(destPath)+".*.part")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() { _ = os.Remove(tmpName) }
	n, err := io.Copy(tmp, io.LimitReader(resp.Body, maxDownloadBytes+1))
	if err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if n > maxDownloadBytes {
		_ = tmp.Close()
		cleanup()
		return fmt.Errorf("产物超过 512MB 上限")
	}
	if err := tmp.Close(); err != nil {
		cleanup()
		return err
	}
	if err := os.Rename(tmpName, destPath); err != nil {
		cleanup()
		return err
	}
	return nil
}

func sanitizeFileComponent(s string) string {
	var b strings.Builder
	for _, r := range strings.TrimSpace(s) {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '_' || r == '-' {
			b.WriteRune(r)
			if b.Len() >= 48 {
				break
			}
		}
	}
	if b.Len() == 0 {
		return "agent"
	}
	return b.String()
}

func firstNonEmpty(a, b string) string {
	if strings.TrimSpace(a) != "" {
		return strings.TrimSpace(a)
	}
	return strings.TrimSpace(b)
}

func truncate(s string, max int) string {
	r := []rune(strings.TrimSpace(s))
	if len(r) <= max {
		return string(r)
	}
	return string(r[:max]) + "…"
}

func intFromAny(v any) int {
	switch x := v.(type) {
	case float64:
		return int(x)
	case int:
		return x
	case int64:
		return int(x)
	default:
		return 0
	}
}

func ptrIntFromAny(v any) *int {
	switch x := v.(type) {
	case float64:
		n := int(x)
		return &n
	case int:
		n := x
		return &n
	default:
		return nil
	}
}

func stringSliceFromAny(v any) []string {
	arr, ok := v.([]any)
	if !ok {
		return nil
	}
	out := make([]string, 0, len(arr))
	for _, it := range arr {
		if s, ok := it.(string); ok && strings.TrimSpace(s) != "" {
			out = append(out, s)
		}
	}
	return out
}

func toSet(items []string) map[string]bool {
	m := make(map[string]bool, len(items))
	for _, it := range items {
		m[it] = true
	}
	return m
}

func diffNew(items []string, base map[string]bool) []string {
	var out []string
	seen := map[string]bool{}
	for _, it := range items {
		if !base[it] && !seen[it] {
			seen[it] = true
			out = append(out, it)
		}
	}
	return out
}
