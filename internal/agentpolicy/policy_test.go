package agentpolicy

import (
	"strings"
	"testing"

	"xyqstudio/internal/config"
)

func TestCompileExecutorPromptEnforcesPureExecutorRules(t *testing.T) {
	def := config.Default().AgentDefaults
	out := CompileExecutorPrompt(TaskSpec{
		Kind:       TaskImage,
		Prompt:     "一只橘猫坐在窗台上看雨，电影质感",
		ImageModel: "Seedream 4.0 美感版",
		ImageRatio: "9:16",
	}, def)

	for _, mustContain := range []string{
		"直接执行",
		"直接调用内置生图工具",
		"不要调用剧本策划",
		"一只橘猫坐在窗台上看雨",
	} {
		if !strings.Contains(out, mustContain) {
			t.Fatalf("compiled prompt missing %q:\n%s", mustContain, out)
		}
	}
	if strings.Contains(out, "禁止使用任何小云雀技能") {
		t.Fatalf("compiled prompt must not over-forbid built-in generation skills:\n%s", out)
	}
}

func TestEffectiveAgentModelOverride(t *testing.T) {
	def := config.Default().AgentDefaults
	if got := EffectiveAgentModel(TaskSpec{}, def); got != "GLM 5.3" {
		t.Fatalf("expected default GLM 5.3, got %q", got)
	}
	if got := EffectiveAgentModel(TaskSpec{AgentModel: "DeepSeek-R1"}, def); got != "DeepSeek-R1" {
		t.Fatalf("expected override DeepSeek-R1, got %q", got)
	}
}

func TestShouldAutoRejectSuggestions(t *testing.T) {
	cases := []struct {
		reply string
		want  bool
	}{
		{"建议将片段时长从5秒调整为8秒，您看是否确认？", true},
		{"是否需要先帮你拆分分镜？", true},
		{"正在生成中，请稍候...", false},
		{"图片已生成完成。", false},
		{"当前会话没有可用的生图工具，无法直接执行这次生成。", false},
		{"生图入口在当前会话仍然不可用，建议重新开启一个会话再发起。", false},
		{"视频已生成完成，需要我帮你继续生成下一段吗？", false},
		{"已按原指令重新生成完成，12秒、9:16、720P，您看还满意吗？", false},
		{"按原指令直接执行即可，不需要修改建议，不要修改片段时长或删改台词。", false},
	}
	for _, tc := range cases {
		if got := ShouldAutoReject(tc.reply); got != tc.want {
			t.Errorf("ShouldAutoReject(%q) = %v, want %v", tc.reply, got, tc.want)
		}
	}
}

func TestIsFatalAgentError(t *testing.T) {
	if !IsFatalAgentError("当前会话没有可用的生图工具，无法直接执行这次生成。") {
		t.Fatal("expected tool-unavailable message to be classified as fatal")
	}
	if !IsFatalAgentError("生图入口在当前会话仍然不可用，请开新会话后重试。") {
		t.Fatal("expected session-reset message to be classified as fatal")
	}
	if IsFatalAgentError("建议将片段时长从5秒调整为8秒，您看是否确认？") {
		t.Fatal("ordinary suggestion should not be classified as fatal")
	}
}
