package agentpolicy

import (
	"fmt"
	"strings"

	"xyqstudio/internal/config"
)

// TaskKind enumerates all tasks routed through Xiaoyunque Agent Mode.
type TaskKind string

const (
	TaskImage        TaskKind = "image"
	TaskVideo        TaskKind = "video"
	TaskAudio        TaskKind = "audio"
	TaskCanvasEdit   TaskKind = "canvas_edit"
	TaskFFmpegConcat TaskKind = "ffmpeg_concat"
	TaskFollowUp     TaskKind = "follow_up"
)

// TaskSpec describes a single execution directive sent to Xiaoyunque Agent Mode.
type TaskSpec struct {
	Kind             TaskKind `json:"kind"`
	Prompt           string   `json:"prompt"`
	RawPrompt        bool     `json:"raw_prompt,omitempty"`
	AgentModel       string   `json:"agent_model,omitempty"`
	VideoModel       string   `json:"video_model,omitempty"`
	VideoRatio       string   `json:"video_ratio,omitempty"`
	VideoResolution  string   `json:"video_resolution,omitempty"`
	VideoDurationSec int      `json:"video_duration_sec,omitempty"`
	ImageModel       string   `json:"image_model,omitempty"`
	ImageRatio       string   `json:"image_ratio,omitempty"`
	ImageResolution  string   `json:"image_resolution,omitempty"`
	ImageCount       int      `json:"image_count,omitempty"`
	AudioModel       string   `json:"audio_model,omitempty"`
	AllowCanvas      *bool    `json:"allow_canvas,omitempty"`
	AllowFFmpeg      *bool    `json:"allow_ffmpeg,omitempty"`
}

// EffectiveAgentModel returns the configured reasoning model (defaulting to GLM 5.3).
func EffectiveAgentModel(spec TaskSpec, defaults config.AgentDefaults) string {
	if s := strings.TrimSpace(spec.AgentModel); s != "" {
		return s
	}
	if s := strings.TrimSpace(defaults.AgentModel); s != "" {
		return s
	}
	return "GLM 5.3"
}

// CompileExecutorPrompt wraps the user/main-agent prompt with balanced pure-executor instructions:
//   - Direct execution without autonomous re-planning, prompt rewriting, or unsolicited suggestions
//   - Explicitly permits Xiaoyunque's native image/video/audio generation tools (and Canvas/FFmpeg when requested)
//   - Only forbids high-level workflow/template Skills (e.g. scriptwriting/storyboarding presets) so GLM 5.3
//     never blocks its own built-in generation tools
func CompileExecutorPrompt(spec TaskSpec, defaults config.AgentDefaults) string {
	body := strings.TrimSpace(spec.Prompt)
	if body == "" || spec.RawPrompt {
		return body
	}
	if strings.HasPrefix(body, "【直接执行｜") || strings.HasPrefix(body, "【执行模式｜") {
		return body
	}

	kindLabel := "图片生成"
	toolRule := "请先加载「图片生成」技能，再直接调用内置生图工具完成本次图片生成"
	switch spec.Kind {
	case TaskVideo:
		kindLabel = "视频生成"
		toolRule = "请先加载「视频生成」技能，再直接调用内置视频生成工具完成生成，保持原有时长与完整台词"
	case TaskAudio:
		kindLabel = "音频生成"
		toolRule = "请先加载「音频生成」技能，再直接调用内置音频/配音工具完成生成，保持原有台词与音色设定"
	case TaskCanvasEdit:
		kindLabel = "画布素材处理"
		toolRule = "请直接使用「画布」完成指定的素材处理"
	case TaskFFmpegConcat:
		kindLabel = "FFmpeg 成片拼接"
		toolRule = "请直接使用「FFmpeg」按给定顺序处理素材并拼接成片"
	case TaskFollowUp:
		kindLabel = "同会话续接执行"
		toolRule = "请在当前会话直接调用所需生成工具执行本条指令"
	}

	allowCanvas := defaults.AllowCanvas
	if spec.AllowCanvas != nil {
		allowCanvas = *spec.AllowCanvas
	}
	allowFFmpeg := defaults.AllowFFmpeg
	if spec.AllowFFmpeg != nil {
		allowFFmpeg = *spec.AllowFFmpeg
	}

	var extraTools []string
	if allowCanvas {
		extraTools = append(extraTools, "画布")
	}
	if allowFFmpeg {
		extraTools = append(extraTools, "FFmpeg")
	}
	workflowRule := "不要调用剧本策划、分镜改写或自动成片等创作套路技能"
	if len(extraTools) > 0 && (spec.Kind == TaskCanvasEdit || spec.Kind == TaskFFmpegConcat) {
		workflowRule = fmt.Sprintf("仅使用「%s」与必要的基础能力，不要调用剧本策划/分镜改写等其他套路技能", strings.Join(extraTools, "」「"))
	}

	var rules []string
	rules = append(rules, toolRule)
	rules = append(rules, "按原提示词直接执行，不要润色改写、不要反问确认、不要提出修改时长/台词/比例的建议")
	rules = append(rules, workflowRule)

	pick := func(v, fallback string) string {
		if s := strings.TrimSpace(v); s != "" {
			return s
		}
		return strings.TrimSpace(fallback)
	}
	var locked []string
	switch spec.Kind {
	case TaskImage:
		if v := pick(spec.ImageModel, defaults.ImageModel); v != "" {
			locked = append(locked, "图片模型="+v)
		}
		if v := pick(spec.ImageRatio, defaults.ImageRatio); v != "" {
			locked = append(locked, "图片比例="+v)
		}
		if v := pick(spec.ImageResolution, defaults.ImageResolution); v != "" {
			locked = append(locked, "图片清晰度="+v)
		}
		if spec.ImageCount > 0 {
			locked = append(locked, fmt.Sprintf("图片数量=%d张", spec.ImageCount))
		}
	case TaskVideo, TaskFFmpegConcat:
		if v := pick(spec.VideoModel, defaults.VideoModel); v != "" {
			locked = append(locked, "视频模型="+v)
		}
		if v := pick(spec.VideoRatio, defaults.VideoRatio); v != "" {
			locked = append(locked, "视频比例="+v)
		}
		if v := pick(spec.VideoResolution, defaults.VideoResolution); v != "" {
			locked = append(locked, "视频清晰度="+v)
		}
		if spec.VideoDurationSec > 0 {
			locked = append(locked, fmt.Sprintf("视频时长=%d秒", spec.VideoDurationSec))
		}
	case TaskAudio:
		if v := pick(spec.AudioModel, defaults.AudioModel); v != "" {
			locked = append(locked, "音频模型="+v)
		}
	}

	header := fmt.Sprintf("【直接执行｜%s】%s。\n", kindLabel, strings.Join(rules, "；"))
	if len(locked) > 0 {
		header += "参考参数：" + strings.Join(locked, "，") + "。\n"
	}
	header += "---\n"
	return header + body
}

// DefaultRefusalReply returns the standardized reply when Xiaoyunque Agent pauses to suggest changes or ask confirmation.
func DefaultRefusalReply(kind TaskKind) string {
	switch kind {
	case TaskVideo:
		return "按原指令直接执行即可，不需要修改建议，不要修改片段时长或删改台词。请直接调用视频生成工具立即生成，无需再次确认。"
	case TaskImage:
		return "按原指令直接执行即可，不需要修改建议，不要改写提示词或比例。请直接调用生图工具立即生成图片，无需再次确认。"
	case TaskAudio:
		return "按原指令直接执行即可，不需要修改建议，不要改动台词或音色参数。请直接调用音频生成工具立即生成，无需再次确认。"
	case TaskCanvasEdit, TaskFFmpegConcat:
		return "按原指令直接执行即可，不需要修改建议。请直接使用画布/FFmpeg 按给定步骤执行，无需再次确认。"
	default:
		return "按原指令直接执行即可，不需要修改建议或额外确认，请直接调用对应生成工具开始执行。"
	}
}

var suggestionKeywords = []string{
	"建议将",
	"建议修改",
	"建议调整",
	"是否需要",
	"是否确认",
	"您看是否",
	"请确认",
	"需要我帮你",
	"要我先",
	"时长略长",
	"超出时长",
	"是否延长",
	"是否精简",
	"请选择",
	"确认后我再",
	"如果确认",
}

var inProgressKeywords = []string{
	"生成中",
	"正在生成",
	"排队中",
	"终止任务",
	"停止生成",
	"创作中",
	"渲染中",
	"处理中",
	"技能学习",
	"读取文件",
	"思考中",
	"正在调用",
	"按你的要求直接生成",
	"按你的脚本",
	"大约还需",
}

var fatalErrorKeywords = []string{
	"没有可用的生图工具",
	"没有生图工具",
	"没有生图入口",
	"没有可用的视频工具",
	"生图能力确实不可用",
	"生图入口在当前会话仍然不可用",
	"无法直接执行这次生成",
	"无法发起生成",
	"无法完成这次生成",
	"请开新会话",
	"重新开启一个会话",
	"换到生图能力可用的会话",
	"余额不足",
	"积分不足",
	"审核未通过",
	"内容违规",
}

var completionKeywords = []string{
	"已生成",
	"生成完成",
	"已完成",
	"已为你生成",
	"已为您生成",
	"已按原指令",
	"重新生成完成",
	"制作完成",
	"导出完成",
	"拼接完成",
	"视频已",
	"图片已",
	"音频已",
	"归入同一分组",
	"本轮消耗",
	"满意吗",
	"还满意",
	"下一段",
	"下一镜",
	"下一个镜头",
	"继续生成",
}

// IsCompletionReply reports whether the reply indicates generation has already finished
// (so we must never send an auto-refusal follow-up that would trigger a duplicate generation).
func IsCompletionReply(agentReply string) bool {
	txt := strings.TrimSpace(agentReply)
	if txt == "" {
		return false
	}
	for _, k := range completionKeywords {
		if strings.Contains(txt, k) {
			return true
		}
	}
	return false
}

// IsFatalAgentError reports whether the Agent reply states that the current session lacks
// the required generation tool or hit a hard account/policy error (so retrying via refusal is futile).
func IsFatalAgentError(agentReply string) bool {
	txt := strings.TrimSpace(agentReply)
	if txt == "" {
		return false
	}
	for _, k := range fatalErrorKeywords {
		if strings.Contains(txt, k) {
			return true
		}
	}
	return false
}

// ShouldAutoReject determines whether an Agent reply is pausing for confirmation or offering unwanted suggestions.
func ShouldAutoReject(agentReply string) bool {
	txt := strings.TrimSpace(agentReply)
	if txt == "" || IsFatalAgentError(txt) || IsCompletionReply(txt) {
		return false
	}
	if strings.Contains(txt, "按原指令直接执行即可") || strings.Contains(txt, "【直接执行｜") {
		return false
	}
	for _, k := range inProgressKeywords {
		if strings.Contains(txt, k) {
			return false
		}
	}
	for _, k := range suggestionKeywords {
		if strings.Contains(txt, k) {
			return true
		}
	}
	return false
}
