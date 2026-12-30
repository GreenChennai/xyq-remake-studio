// Command xyq-studio is a pure headless Go backend daemon & CLI for 小云雀创作工作台:
//   - serve (or no args): start 127.0.0.1 loopback WebSocket/HTTP daemon for the browser extension
//   - subcommands:        status, agents, run, config, color-match, reload-scripts, dispatch,
//     stop, resume, doctor, init, validate, assemble, token, version, help
package main

import (
	"context"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"

	"xyqstudio/internal/buildinfo"
	"xyqstudio/internal/cli"
	"xyqstudio/internal/httpapi"
	"xyqstudio/internal/service"
)

func resolveBaseDir(args []string) (string, []string) {
	base := os.Getenv("XYQ_STUDIO_BASE")
	var rest []string
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--base-dir" && i+1 < len(args) {
			base = args[i+1]
			i++
			continue
		}
		if strings.HasPrefix(a, "--base-dir=") {
			base = strings.TrimPrefix(a, "--base-dir=")
			continue
		}
		rest = append(rest, a)
	}
	if base != "" {
		abs, _ := filepath.Abs(base)
		return abs, rest
	}
	exe, err := os.Executable()
	exeDir := ""
	if err == nil {
		exeDir = filepath.Dir(exe)
	}
	cwd, _ := os.Getwd()
	hasMarkers := func(dir string) bool {
		for _, m := range []string{"scripts", "extension", "config.json", "go.mod"} {
			if _, err := os.Stat(filepath.Join(dir, m)); err == nil {
				return true
			}
		}
		return false
	}
	if exeDir != "" && strings.EqualFold(filepath.Base(exeDir), "dist") && hasMarkers(filepath.Dir(exeDir)) {
		return filepath.Dir(exeDir), rest
	}
	if cwd != "" && hasMarkers(cwd) {
		if exeDir == "" || !hasMarkers(exeDir) {
			return cwd, rest
		}
	}
	if exeDir != "" {
		return exeDir, rest
	}
	return cwd, rest
}

func isServeFirstArg(a string) bool {
	switch a {
	case "serve", "--serve", "--daemon", "--web", "--no-open":
		return true
	case "--port":
		return true
	}
	return strings.HasPrefix(a, "--port=")
}

// parseServeArgs parses serve-mode flags only. Subcommands (for example
// "config set --port 19999" or "run --prompt serve") are returned untouched to cli.
func parseServeArgs(args []string) (serveMode bool, port int, rest []string, err error) {
	if len(args) == 0 {
		return true, 0, nil, nil
	}
	if !isServeFirstArg(args[0]) {
		return false, 0, args, nil
	}
	for i := 0; i < len(args); i++ {
		a := args[i]
		switch {
		case a == "serve" || a == "--serve" || a == "--daemon" || a == "--web" || a == "--no-open":
			continue
		case a == "--port":
			if i+1 >= len(args) {
				return true, 0, nil, fmt.Errorf("--port 缺少端口值")
			}
			i++
			p, perr := strconv.Atoi(args[i])
			if perr != nil || p < 1 || p > 65535 {
				return true, 0, nil, fmt.Errorf("无效端口: %q", args[i])
			}
			port = p
		case strings.HasPrefix(a, "--port="):
			v := strings.TrimPrefix(a, "--port=")
			p, perr := strconv.Atoi(v)
			if perr != nil || p < 1 || p > 65535 {
				return true, 0, nil, fmt.Errorf("无效端口: %q", v)
			}
			port = p
		default:
			rest = append(rest, a)
		}
	}
	return true, port, rest, nil
}

func main() {
	baseDir, args := resolveBaseDir(os.Args[1:])

	serveMode, port, filtered, perr := parseServeArgs(args)
	if perr != nil {
		fmt.Fprintln(os.Stderr, perr)
		os.Exit(1)
	}
	args = filtered

	if serveMode && len(args) == 0 {
		svc, err := service.New(baseDir)
		if err != nil {
			fmt.Fprintln(os.Stderr, "初始化服务失败:", err)
			os.Exit(1)
		}
		ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer cancel()
		url, _, err := httpapi.StartLoopbackListener(ctx, svc, port)
		if err != nil {
			fmt.Fprintln(os.Stderr, "无法启动本地回环服务:", err)
			os.Exit(1)
		}
		if port > 0 {
			cur := svc.Config()
			if cur.Bridge.Port != port {
				cur.Bridge.Port = port
				if err := svc.UpdateConfig(cur); err != nil {
					fmt.Fprintln(os.Stderr, "持久化监听端口失败:", err)
					os.Exit(1)
				}
			}
		}
		fmt.Printf("%s %s 纯后端回环服务已挂起运行: %s\n", buildinfo.AppName, buildinfo.Version, url)
		fmt.Printf("配对令牌: %s\n", svc.Token())
		fmt.Println("请在浏览器插件控制台查看任务进程与设置；按 Ctrl+C 退出。")
		<-ctx.Done()
		return
	}

	os.Exit(cli.RunWithBase(args, baseDir, os.Stdout, os.Stderr))
}
