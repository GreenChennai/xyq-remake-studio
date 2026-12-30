package bridge

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"

	"xyqstudio/internal/buildinfo"
	"xyqstudio/internal/config"
	"xyqstudio/internal/scheduler"
	"xyqstudio/internal/scripts"
)

// ExtensionInfo holds live metadata reported by the connected MV3 extension.
type ExtensionInfo struct {
	Connected        bool             `json:"connected"`
	ExtensionVersion string           `json:"extension_version"`
	UserScriptsReady bool             `json:"user_scripts_ready"`
	ScriptVersion    string           `json:"script_version"`
	LoggedIn         bool             `json:"logged_in"`
	Credits          *int             `json:"credits,omitempty"`
	ActiveTabID      int              `json:"active_tab_id,omitempty"`
	ActiveTabURL     string           `json:"active_tab_url,omitempty"`
	Tabs             []map[string]any `json:"tabs"`
	ConnectedAt      string           `json:"connected_at,omitempty"`
	LastHeartbeat    string           `json:"last_heartbeat,omitempty"`
}

// CommandResult is the structured result returned by the browser extension.
type CommandResult struct {
	OK        bool           `json:"ok"`
	RequestID string         `json:"request_id"`
	Action    string         `json:"action,omitempty"`
	Result    map[string]any `json:"result,omitempty"`
	ErrorCode string         `json:"error_code,omitempty"`
	Error     string         `json:"error,omitempty"`
	Duration  int64          `json:"duration_ms,omitempty"`
}

// EventCallback receives live bridge/extension log & state events.
type EventCallback func(level, source, message string)

// Server manages the WebSocket connection to the Chrome/Edge MV3 extension and
// provides thread-safe command dispatch, hot-reload broadcasting, and emergency stop.
type Server struct {
	mu               sync.RWMutex
	cfg              config.BridgeConfig
	fullCfg          config.Config
	token            string
	scriptsMgr       *scripts.Manager
	sched            *scheduler.Scheduler
	onEvent          EventCallback
	conn             *websocket.Conn
	writeMu          sync.Mutex
	info             ExtensionInfo
	emergencyStopped bool
	pending          map[string]chan CommandResult
}

func NewServer(cfg config.BridgeConfig, token string, scriptsMgr *scripts.Manager, sched *scheduler.Scheduler, onEvent EventCallback) *Server {
	full := config.Default()
	full.Bridge = cfg
	return &Server{
		cfg:        cfg,
		fullCfg:    full,
		token:      token,
		scriptsMgr: scriptsMgr,
		sched:      sched,
		onEvent:    onEvent,
		pending:    make(map[string]chan CommandResult),
		info: ExtensionInfo{
			Tabs: []map[string]any{},
		},
	}
}

func (s *Server) log(level, source, format string, args ...any) {
	if s.onEvent != nil {
		s.onEvent(level, source, fmt.Sprintf(format, args...))
	}
}

func (s *Server) UpdateToken(tok string) {
	s.mu.Lock()
	s.token = tok
	s.mu.Unlock()
}

func (s *Server) UpdateConfig(cfg config.BridgeConfig) {
	s.mu.Lock()
	s.cfg = cfg
	s.fullCfg.Bridge = cfg
	s.mu.Unlock()
}

func (s *Server) SetFullConfig(cfg config.Config) {
	s.mu.Lock()
	s.fullCfg = cfg
	s.cfg = cfg.Bridge
	s.mu.Unlock()
}

// BroadcastConfig pushes the latest studio config to the connected extension so
// CLI edits and browser extension UI settings stay bidirectionally synchronized.
func (s *Server) BroadcastConfig(ctx context.Context, cfg config.Config) {
	s.mu.Lock()
	s.fullCfg = cfg
	s.cfg = cfg.Bridge
	conn := s.conn
	s.mu.Unlock()

	if conn == nil {
		return
	}
	payload := map[string]any{
		"type":   "config_sync",
		"config": cfg,
	}
	go func() {
		bctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = s.writeJSON(bctx, conn, payload)
	}()
}

func (s *Server) Token() string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.token
}

func (s *Server) CheckToken(candidate string) bool {
	tok := s.Token()
	if tok == "" || candidate == "" {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(tok), []byte(candidate)) == 1
}

func (s *Server) ExtractToken(r *http.Request) string {
	if q := strings.TrimSpace(r.URL.Query().Get("token")); q != "" {
		return q
	}
	if h := strings.TrimSpace(r.Header.Get("X-Bridge-Token")); h != "" {
		return h
	}
	auth := strings.TrimSpace(r.Header.Get("Authorization"))
	if strings.HasPrefix(strings.ToLower(auth), "bearer ") {
		return strings.TrimSpace(auth[7:])
	}
	return ""
}

func (s *Server) Status() map[string]any {
	s.mu.RLock()
	info := s.info
	stopped := s.emergencyStopped
	pendingCount := len(s.pending)
	cfg := s.cfg
	s.mu.RUnlock()

	var bundle scripts.Bundle
	if s.scriptsMgr != nil {
		bundle = s.scriptsMgr.Current()
	}
	return map[string]any{
		"connected":         info.Connected,
		"emergency_stopped": stopped,
		"pending_requests":  pendingCount,
		"extension":         info,
		"script_version":    bundle.Version,
		"script_loaded_at":  bundle.LoadedAt,
		"host":              cfg.Host,
		"port":              cfg.Port,
		"agents":            s.sched.List(),
	}
}

func (s *Server) IsConnected() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.conn != nil && s.info.Connected
}

func (s *Server) IsStopped() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.emergencyStopped
}

// HandleWS upgrades a localhost WebSocket connection from the MV3 extension.
func (s *Server) HandleWS(w http.ResponseWriter, r *http.Request) {
	tok := s.ExtractToken(r)
	if !s.CheckToken(tok) {
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		s.log("warn", "bridge", "拒绝未授权 WebSocket 连接 (%s)", r.RemoteAddr)
		return
	}

	conn, err := websocket.Accept(w, r, &websocket.AcceptOptions{
		InsecureSkipVerify: true, // Chrome/Edge extension origin is chrome-extension://...
	})
	if err != nil {
		s.log("error", "bridge", "WebSocket 握手失败: %v", err)
		return
	}
	// Allow large base64 reference image/audio/video payloads up to 160 MiB.
	conn.SetReadLimit(160 * 1024 * 1024)

	s.mu.Lock()
	old := s.conn
	s.conn = conn
	s.info.Connected = true
	s.info.ConnectedAt = time.Now().Format(time.RFC3339)
	s.info.LastHeartbeat = s.info.ConnectedAt
	s.mu.Unlock()

	if old != nil && old != conn {
		_ = old.Close(websocket.StatusNormalClosure, "replaced by new extension connection")
	}

	s.log("info", "bridge", "浏览器插件已连接 (%s)", r.RemoteAddr)
	defer func() {
		s.mu.Lock()
		if s.conn == conn {
			s.conn = nil
			s.info.Connected = false
			s.failAllPendingLocked("EXTENSION_DISCONNECTED", "浏览器插件连接已断开")
		}
		s.mu.Unlock()
		_ = conn.Close(websocket.StatusNormalClosure, "closing")
		s.log("warn", "bridge", "浏览器插件连接已断开")
	}()

	// Send initial hello_ack + latest hot-reloadable script bundle immediately.
	s.sendHelloAck(r.Context(), conn)

	for {
		_, data, err := conn.Read(r.Context())
		if err != nil {
			return
		}
		s.handleIncomingMessage(r.Context(), conn, data)
	}
}

func (s *Server) sendHelloAck(ctx context.Context, conn *websocket.Conn) {
	var bundle scripts.Bundle
	if s.scriptsMgr != nil {
		bundle = s.scriptsMgr.Current()
	}
	s.mu.RLock()
	stopped := s.emergencyStopped
	allowVideo := s.cfg.AllowVideoGeneration
	fullCfg := s.fullCfg
	s.mu.RUnlock()

	msg := map[string]any{
		"type":                   "hello_ack",
		"server_version":         buildinfo.Version,
		"allow_video_generation": allowVideo,
		"emergency_stopped":      stopped,
		"config":                 fullCfg,
		"script_bundle":          bundle,
	}
	_ = s.writeJSON(ctx, conn, msg)
}

func (s *Server) writeJSON(ctx context.Context, conn *websocket.Conn, payload any) error {
	raw, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	s.writeMu.Lock()
	defer s.writeMu.Unlock()
	wctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	return conn.Write(wctx, websocket.MessageText, raw)
}

func (s *Server) failAllPendingLocked(code, msg string) {
	for id, ch := range s.pending {
		select {
		case ch <- CommandResult{OK: false, RequestID: id, ErrorCode: code, Error: msg}:
		default:
		}
		delete(s.pending, id)
	}
}

func (s *Server) handleIncomingMessage(ctx context.Context, conn *websocket.Conn, data []byte) {
	var msg map[string]any
	if err := json.Unmarshal(data, &msg); err != nil {
		return
	}
	typ, _ := msg["type"].(string)
	switch typ {
	case "hello":
		s.mu.Lock()
		if v, ok := msg["extension_version"].(string); ok {
			s.info.ExtensionVersion = v
		}
		if v, ok := msg["user_scripts_ready"].(bool); ok {
			s.info.UserScriptsReady = v
		}
		if v, ok := msg["script_version"].(string); ok {
			s.info.ScriptVersion = v
		}
		if v, ok := msg["logged_in"].(bool); ok {
			s.info.LoggedIn = v
		}
		if v, ok := msg["tab_url"].(string); ok {
			s.info.ActiveTabURL = v
		}
		if v, ok := msg["tab_id"].(float64); ok {
			s.info.ActiveTabID = int(v)
		}
		if v, ok := msg["credits"].(float64); ok {
			c := int(v)
			s.info.Credits = &c
		}
		if tabs, ok := msg["tabs"].([]any); ok {
			out := make([]map[string]any, 0, len(tabs))
			for _, t := range tabs {
				if m, ok := t.(map[string]any); ok {
					out = append(out, m)
				}
			}
			s.info.Tabs = out
		}
		s.info.LastHeartbeat = time.Now().Format(time.RFC3339)
		s.mu.Unlock()
		s.sendHelloAck(ctx, conn)

	case "pong", "heartbeat":
		s.mu.Lock()
		s.info.LastHeartbeat = time.Now().Format(time.RFC3339)
		if v, ok := msg["credits"].(float64); ok {
			c := int(v)
			s.info.Credits = &c
		}
		s.mu.Unlock()

	case "result":
		reqID, _ := msg["request_id"].(string)
		okFlag, _ := msg["ok"].(bool)
		errCode, _ := msg["error_code"].(string)
		errMsg, _ := msg["error"].(string)
		resMap, _ := msg["result"].(map[string]any)
		if resMap != nil {
			if c, ok := resMap["credits"].(float64); ok {
				ci := int(c)
				s.mu.Lock()
				s.info.Credits = &ci
				s.mu.Unlock()
			}
			if sv, ok := resMap["script_version"].(string); ok && sv != "" {
				s.mu.Lock()
				s.info.ScriptVersion = sv
				s.mu.Unlock()
			}
		}
		s.mu.Lock()
		ch, exists := s.pending[reqID]
		if exists {
			delete(s.pending, reqID)
		}
		s.mu.Unlock()
		if exists {
			ch <- CommandResult{
				OK:        okFlag,
				RequestID: reqID,
				Result:    resMap,
				ErrorCode: errCode,
				Error:     errMsg,
			}
		}

	case "event":
		evName, _ := msg["event"].(string)
		payload, _ := msg["payload"].(map[string]any)
		switch evName {
		case "window_removed":
			if wid, ok := payload["window_id"].(float64); ok {
				affected := s.sched.HandleWindowClosed(int(wid))
				if len(affected) > 0 {
					s.log("warn", "scheduler", "浏览器窗口 %d 关闭，受影响 Agent: %v", int(wid), affected)
				}
			}
		case "tab_removed":
			if tid, ok := payload["tab_id"].(float64); ok {
				affected := s.sched.HandleTabClosed(int(tid))
				if len(affected) > 0 {
					s.log("warn", "scheduler", "标签页 %d 关闭，受影响 Agent: %v", int(tid), affected)
				}
			}
		case "thread_bound":
			agentID, _ := payload["agent_id"].(string)
			threadID, _ := payload["thread_id"].(string)
			url, _ := payload["url"].(string)
			if agentID != "" && threadID != "" {
				s.sched.BindThread(agentID, threadID, url)
				s.log("info", "scheduler", "Agent [%s] 已绑定粘性会话 thread_id=%s", agentID, threadID)
			}
		case "credits_updated":
			if c, ok := payload["credits"].(float64); ok {
				ci := int(c)
				s.mu.Lock()
				s.info.Credits = &ci
				s.mu.Unlock()
			}
		}
	}
}

func newRequestID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return "req_" + hex.EncodeToString(b)
}

// Dispatch sends a single command to the connected extension and awaits its structured result.
func (s *Server) Dispatch(ctx context.Context, action string, payload map[string]any, timeout time.Duration) (CommandResult, error) {
	if payload == nil {
		payload = map[string]any{}
	}
	if timeout <= 0 {
		s.mu.RLock()
		defaultTimeout := s.cfg.CommandTimeoutSeconds
		s.mu.RUnlock()
		timeout = time.Duration(defaultTimeout) * time.Second
	}

	s.mu.Lock()
	if s.emergencyStopped && action != "resume" && action != "inspect_dom" && action != "list_tabs" {
		s.mu.Unlock()
		return CommandResult{
			OK:        false,
			Action:    action,
			ErrorCode: "EMERGENCY_STOPPED",
			Error:     "系统处于紧急停止状态，请先恢复后再执行任务",
		}, errors.New("emergency stopped")
	}
	conn := s.conn
	if conn == nil {
		s.mu.Unlock()
		return CommandResult{
			OK:        false,
			Action:    action,
			ErrorCode: "EXTENSION_NOT_CONNECTED",
			Error:     "浏览器插件未连接，请确认 Edge/Chrome 已加载「小云雀 Bridge 中继」且端口与 Token 匹配",
		}, errors.New("extension not connected")
	}
	reqID := newRequestID()
	ch := make(chan CommandResult, 1)
	s.pending[reqID] = ch
	s.mu.Unlock()

	start := time.Now()
	err := s.writeJSON(ctx, conn, map[string]any{
		"type":       "command",
		"request_id": reqID,
		"action":     action,
		"payload":    payload,
	})
	if err != nil {
		s.mu.Lock()
		delete(s.pending, reqID)
		s.mu.Unlock()
		return CommandResult{
			OK:        false,
			RequestID: reqID,
			Action:    action,
			ErrorCode: "WS_WRITE_FAILED",
			Error:     err.Error(),
		}, err
	}

	timer := time.NewTimer(timeout)
	defer timer.Stop()

	select {
	case res := <-ch:
		res.Action = action
		res.Duration = time.Since(start).Milliseconds()
		if !res.OK {
			return res, fmt.Errorf("%s: %s", res.ErrorCode, res.Error)
		}
		return res, nil
	case <-timer.C:
		s.mu.Lock()
		delete(s.pending, reqID)
		s.mu.Unlock()
		return CommandResult{
			OK:        false,
			RequestID: reqID,
			Action:    action,
			ErrorCode: "COMMAND_TIMEOUT",
			Error:     fmt.Sprintf("指令 %s 执行超时 (%s)", action, timeout),
			Duration:  time.Since(start).Milliseconds(),
		}, context.DeadlineExceeded
	case <-ctx.Done():
		s.mu.Lock()
		delete(s.pending, reqID)
		s.mu.Unlock()
		return CommandResult{
			OK:        false,
			RequestID: reqID,
			Action:    action,
			ErrorCode: "CANCELLED",
			Error:     ctx.Err().Error(),
			Duration:  time.Since(start).Milliseconds(),
		}, ctx.Err()
	}
}

// ReloadScripts re-reads local scripts from disk and pushes a live hot-reload command to the extension.
func (s *Server) ReloadScripts(ctx context.Context) (map[string]any, error) {
	if s.scriptsMgr == nil {
		return nil, errors.New("脚本管理器未初始化")
	}
	bundle, err := s.scriptsMgr.Reload()
	if err != nil {
		return nil, err
	}
	s.log("info", "scripts", "本地脚本已重新读取 (version=%s, sel=%s, drv=%s)", bundle.Version, bundle.SelectorsSHA, bundle.DriverSHA)

	if !s.IsConnected() {
		return map[string]any{
			"ok":        true,
			"version":   bundle.Version,
			"pushed":    false,
			"note":      "本地脚本已更新，待浏览器插件连接后将自动同步",
			"loaded_at": bundle.LoadedAt,
		}, nil
	}

	res, err := s.Dispatch(ctx, "reload_scripts", map[string]any{
		"bundle": bundle,
	}, 20*time.Second)
	if err != nil {
		return map[string]any{
			"ok":      false,
			"version": bundle.Version,
			"pushed":  false,
			"error":   err.Error(),
		}, err
	}
	s.log("info", "scripts", "浏览器插件热重载完成: %v", res.Result)
	return map[string]any{
		"ok":        true,
		"version":   bundle.Version,
		"pushed":    true,
		"loaded_at": bundle.LoadedAt,
		"extension": res.Result,
	}, nil
}

// EmergencyStop halts all active commands and broadcasts stop to the extension.
func (s *Server) EmergencyStop(ctx context.Context) map[string]any {
	s.mu.Lock()
	s.emergencyStopped = true
	conn := s.conn
	s.failAllPendingLocked("EMERGENCY_STOPPED", "用户触发全局紧急停止")
	s.mu.Unlock()

	if conn != nil {
		_ = s.writeJSON(ctx, conn, map[string]any{
			"type":       "emergency_stop",
			"request_id": newRequestID(),
		})
	}
	s.log("warn", "bridge", "已触发全局紧急停止")
	return map[string]any{"ok": true, "emergency_stopped": true}
}

// Resume lifts the emergency stop lock.
func (s *Server) Resume(ctx context.Context) map[string]any {
	s.mu.Lock()
	s.emergencyStopped = false
	conn := s.conn
	s.mu.Unlock()

	if conn != nil {
		_ = s.writeJSON(ctx, conn, map[string]any{
			"type": "resume",
		})
	}
	s.log("info", "bridge", "已解除紧急停止锁定")
	return map[string]any{"ok": true, "emergency_stopped": false}
}
