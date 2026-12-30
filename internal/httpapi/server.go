package httpapi

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"

	"xyqstudio/internal/buildinfo"
	"xyqstudio/internal/config"
	"xyqstudio/internal/service"
)

// NewHandler constructs the pure headless loopback HTTP + WebSocket API handler.
// All user-facing UI lives in the browser extension Dashboard; this server only serves
// authenticated loopback APIs and WebSocket bridge traffic.
func NewHandler(svc *service.Service) http.Handler {
	mux := http.NewServeMux()

	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" {
			http.NotFound(w, r)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":       true,
			"app_name": buildinfo.AppName,
			"version":  buildinfo.Version,
			"mode":     "headless-cli-backend",
			"ui":       "browser-extension-dashboard",
			"hint":     "XYQ-Studio.exe 为纯后端 CLI 回环服务，请在浏览器插件控制台查看任务进度与双向同步设置。",
		})
	})

	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":        true,
			"version":   buildinfo.Version,
			"connected": svc.Bridge().IsConnected(),
			"stopped":   svc.Bridge().IsStopped(),
		})
	})

	mux.HandleFunc("/ws", svc.Bridge().HandleWS)

	auth := func(next http.HandlerFunc) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodOptions {
				w.WriteHeader(http.StatusNoContent)
				return
			}
			tok := svc.Bridge().ExtractToken(r)
			if !svc.Bridge().CheckToken(tok) {
				writeJSON(w, http.StatusUnauthorized, map[string]any{
					"ok":    false,
					"error": "unauthorized: invalid or missing X-Bridge-Token",
				})
				return
			}
			next(w, r)
		}
	}

	mux.HandleFunc("/api/snapshot", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		writeJSON(w, http.StatusOK, svc.WorkspaceSnapshot())
	}))

	mux.HandleFunc("/api/status", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		writeJSON(w, http.StatusOK, svc.Bridge().Status())
	}))

	mux.HandleFunc("/api/config", auth(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet:
			writeJSON(w, http.StatusOK, map[string]any{
				"ok":     true,
				"config": svc.Config(),
			})
		case http.MethodPut, http.MethodPost:
			var next config.Config
			if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 2<<20)).Decode(&next); err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "配置 JSON 解析失败: " + err.Error()})
				return
			}
			if err := svc.UpdateConfig(next); err != nil {
				writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": err.Error()})
				return
			}
			writeJSON(w, http.StatusOK, map[string]any{
				"ok":     true,
				"config": svc.Config(),
			})
		default:
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		}
	}))

	mux.HandleFunc("/api/logs", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":   true,
			"logs": svc.Logs(),
		})
	}))

	mux.HandleFunc("/api/logs/clear", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		svc.ClearLogs()
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	}))

	mux.HandleFunc("/api/agents", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":     true,
			"agents": svc.Scheduler().List(),
		})
	}))

	mux.HandleFunc("/api/agent/run", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var req service.AgentTaskRequest
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<20)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "请求 JSON 解析失败: " + err.Error()})
			return
		}
		res, err := svc.RunAgentTask(r.Context(), req)
		status := http.StatusOK
		if err != nil && !res.OK {
			status = http.StatusBadGateway
		}
		writeJSON(w, status, res)
	}))

	mux.HandleFunc("/api/agent/reset", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var body struct {
			AgentID string `json:"agent_id"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&body); err != nil || strings.TrimSpace(body.AgentID) == "" {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "缺少 agent_id"})
			return
		}
		svc.Scheduler().ResetThread(body.AgentID)
		svc.AddLog("info", "scheduler", "已重置 Agent [%s] 的粘性会话", body.AgentID)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "agent_id": body.AgentID})
	}))

	mux.HandleFunc("/api/agent/close", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var body struct {
			AgentID string `json:"agent_id"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&body); err != nil || strings.TrimSpace(body.AgentID) == "" {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "缺少 agent_id"})
			return
		}
		if sess, ok := svc.Scheduler().Get(body.AgentID); ok && sess.WindowID > 0 {
			_, _ = svc.Bridge().Dispatch(r.Context(), "close_window", map[string]any{
				"window_id": sess.WindowID,
			}, 15*time.Second)
		}
		svc.Scheduler().Remove(body.AgentID)
		svc.AddLog("info", "scheduler", "已关闭并移除 Agent [%s] 独立窗口", body.AgentID)
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "agent_id": body.AgentID})
	}))

	mux.HandleFunc("/api/scripts", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		if svc.Scripts() == nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": "脚本管理器未初始化"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":     true,
			"bundle": svc.Scripts().Current(),
		})
	}))

	mux.HandleFunc("/api/scripts/save", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		if svc.Scripts() == nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": "脚本管理器未初始化"})
			return
		}
		var body struct {
			Name    string `json:"name"`
			Content string `json:"content"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<20)).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		if _, err := svc.Scripts().SaveFile(body.Name, body.Content); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		res, err := svc.Bridge().ReloadScripts(r.Context())
		if err != nil {
			writeJSON(w, http.StatusBadGateway, map[string]any{"ok": false, "error": err.Error(), "reload": res})
			return
		}
		writeJSON(w, http.StatusOK, res)
	}))

	mux.HandleFunc("/api/scripts/reload", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		res, err := svc.Bridge().ReloadScripts(r.Context())
		if err != nil {
			writeJSON(w, http.StatusBadGateway, res)
			return
		}
		writeJSON(w, http.StatusOK, res)
	}))

	dispatchHandler := auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var body struct {
			Action         string         `json:"action"`
			Payload        map[string]any `json:"payload"`
			TimeoutSeconds int            `json:"timeout_seconds"`
		}
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8<<20)).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		if strings.TrimSpace(body.Action) == "" {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "缺少 action"})
			return
		}
		timeout := time.Duration(body.TimeoutSeconds) * time.Second
		res, err := svc.Bridge().Dispatch(r.Context(), body.Action, body.Payload, timeout)
		status := http.StatusOK
		if err != nil && !res.OK {
			status = http.StatusBadGateway
		}
		writeJSON(w, status, res)
	})
	mux.HandleFunc("/api/dispatch", dispatchHandler)
	mux.HandleFunc("/dispatch", dispatchHandler)

	stopHandler := auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		writeJSON(w, http.StatusOK, svc.Bridge().EmergencyStop(r.Context()))
	})
	mux.HandleFunc("/api/stop", stopHandler)
	mux.HandleFunc("/api/emergency-stop", stopHandler)

	mux.HandleFunc("/api/resume", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		writeJSON(w, http.StatusOK, svc.Bridge().Resume(r.Context()))
	}))

	mux.HandleFunc("/api/token/rotate", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
			return
		}
		tok, err := svc.RotateToken()
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "token": tok})
	}))

	return withExtensionCORS(mux)
}

func withExtensionCORS(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		origin := r.Header.Get("Origin")
		if strings.HasPrefix(origin, "chrome-extension://") ||
			strings.HasPrefix(origin, "extension://") ||
			strings.HasPrefix(origin, "moz-extension://") {
			w.Header().Set("Access-Control-Allow-Origin", origin)
			w.Header().Set("Vary", "Origin")
			w.Header().Set("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token, Authorization")
			w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
		}
		if r.Method == http.MethodOptions {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		next.ServeHTTP(w, r)
	})
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

// StartLoopbackListener starts the headless 127.0.0.1 HTTP+WS server and shuts down cleanly on ctx.Done().
func StartLoopbackListener(ctx context.Context, svc *service.Service, portOverride int) (string, *http.Server, error) {
	cfg := svc.Config()
	host := cfg.Bridge.Host
	if host == "" {
		host = "127.0.0.1"
	}
	port := cfg.Bridge.Port
	if portOverride > 0 {
		port = portOverride
	}
	addr := net.JoinHostPort(host, strconv.Itoa(port))
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return "", nil, err
	}

	srv := &http.Server{
		Handler:           NewHandler(svc),
		ReadHeaderTimeout: 15 * time.Second,
	}

	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()

	go func() {
		_ = srv.Serve(ln)
	}()

	url := fmt.Sprintf("http://%s", ln.Addr().String())
	svc.AddLog("info", "httpapi", "纯后端回环服务已监听 %s", url)
	return url, srv, nil
}
