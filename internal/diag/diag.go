package diag

import (
	"fmt"
	"strings"
	"time"
)

type Severity string

const (
	SeverityInfo  Severity = "info"
	SeverityWarn  Severity = "warn"
	SeverityError Severity = "error"
)

type Issue struct {
	Code      string   `json:"code"`
	Severity  Severity `json:"severity"`
	Component string   `json:"component"`
	Message   string   `json:"message"`
	Detail    string   `json:"detail,omitempty"`
	Hint      string   `json:"hint,omitempty"`
	Time      string   `json:"time"`
}

func New(code string, sev Severity, component, message, detail, hint string) Issue {
	return Issue{
		Code:      code,
		Severity:  sev,
		Component: component,
		Message:   message,
		Detail:    detail,
		Hint:      hint,
		Time:      time.Now().Format(time.RFC3339),
	}
}

// FormatAgentReport formats issues as a concise Markdown diagnostic block for AI Agents.
func FormatAgentReport(issues []Issue) string {
	if len(issues) == 0 {
		return "当前无异常诊断记录。"
	}
	var b strings.Builder
	b.WriteString("## 小云雀创作工作台诊断报告\n\n")
	for _, it := range issues {
		fmt.Fprintf(&b, "- `[%s]` (%s / %s): %s\n", it.Code, it.Severity, it.Component, it.Message)
		if it.Detail != "" {
			fmt.Fprintf(&b, "  - 详情: %s\n", it.Detail)
		}
		if it.Hint != "" {
			fmt.Fprintf(&b, "  - 建议: %s\n", it.Hint)
		}
	}
	return b.String()
}
