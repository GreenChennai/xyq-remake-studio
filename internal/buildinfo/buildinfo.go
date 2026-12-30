package buildinfo

const (
	AppName    = "小云雀创作工作台"
	AppSlug    = "xyq-studio"
	AppDesc    = "小云雀浏览器插件回环中继、多 Agent 窗口调度与本地制片工作台"
	DefaultURL = "https://www.xiaoyunque.com/home?tab_name=home"
)

// Version is injected at build time via -ldflags "-X xyqstudio/internal/buildinfo.Version=...".
var Version = "dev"
