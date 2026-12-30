package scheduler

import (
	"fmt"
	"sort"
	"strings"
	"sync"
	"time"
)

// SessionStatus describes the lifecycle state of an isolated Agent browser window.
type SessionStatus string

const (
	StatusIdle     SessionStatus = "idle"
	StatusRunning  SessionStatus = "running"
	StatusDetached SessionStatus = "detached"
	StatusError    SessionStatus = "error"
)

// AgentSession maps one main Agent task (e.g. a short-drama project) to exactly one
// dedicated browser window + tab + sticky Xiaoyunque Agent thread_id.
type AgentSession struct {
	AgentID       string        `json:"agent_id"`
	Label         string        `json:"label"`
	WindowID      int           `json:"window_id"`
	TabID         int           `json:"tab_id"`
	ThreadID      string        `json:"thread_id"`
	ThreadURL     string        `json:"thread_url"`
	AgentModel    string        `json:"agent_model"`
	Status        SessionStatus `json:"status"`
	ActiveTaskID  string        `json:"active_task_id,omitempty"`
	ActiveSummary string        `json:"active_summary,omitempty"`
	TaskCount     int           `json:"task_count"`
	ImageCount    int           `json:"image_count"`
	VideoCount    int           `json:"video_count"`
	AudioCount    int           `json:"audio_count"`
	AutoReplies   int           `json:"auto_replies"`
	LastError     string        `json:"last_error,omitempty"`
	CreatedAt     string        `json:"created_at"`
	UpdatedAt     string        `json:"updated_at"`
	Generation    uint64        `json:"-"`
}

type slot struct {
	session AgentSession
	opMu    sync.Mutex // Serializes operations within this single Agent window.
	gen     uint64
}

// Scheduler orchestrates concurrent multi-Agent browser windows with per-Agent serialization.
type Scheduler struct {
	mu      sync.RWMutex
	slots   map[string]*slot
	nextGen uint64
}

func New() *Scheduler {
	return &Scheduler{
		slots: make(map[string]*slot),
	}
}

func normalizeAgentID(id string) string {
	s := strings.TrimSpace(id)
	if s == "" {
		return "default"
	}
	return s
}

// Acquire locks the per-Agent execution mutex, creating a logical slot if needed.
// Different AgentIDs acquire independent mutexes so multiple short-drama Agents run concurrently
// in separate browser windows without blocking or colliding with each other.
func (s *Scheduler) Acquire(agentID, label, agentModel string) (AgentSession, func()) {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	sl, ok := s.slots[id]
	if !ok {
		now := time.Now().Format(time.RFC3339)
		if strings.TrimSpace(label) == "" {
			label = id
		}
		s.nextGen++
		gen := s.nextGen
		sl = &slot{
			gen: gen,
			session: AgentSession{
				AgentID:    id,
				Label:      label,
				AgentModel: agentModel,
				Status:     StatusIdle,
				CreatedAt:  now,
				UpdatedAt:  now,
				Generation: gen,
			},
		}
		s.slots[id] = sl
	}
	s.mu.Unlock()

	sl.opMu.Lock()
	s.mu.RLock()
	snap := sl.session
	s.mu.RUnlock()

	return snap, func() {
		sl.opMu.Unlock()
	}
}

// IsCurrent reports whether gen still identifies the live slot for agentID.
func (s *Scheduler) IsCurrent(agentID string, gen uint64) bool {
	id := normalizeAgentID(agentID)
	s.mu.RLock()
	defer s.mu.RUnlock()
	sl, ok := s.slots[id]
	return ok && sl.gen == gen
}

// Get returns a snapshot of an Agent session.
func (s *Scheduler) Get(agentID string) (AgentSession, bool) {
	id := normalizeAgentID(agentID)
	s.mu.RLock()
	defer s.mu.RUnlock()
	sl, ok := s.slots[id]
	if !ok {
		return AgentSession{}, false
	}
	return sl.session, true
}

// List returns all known Agent sessions sorted by AgentID.
func (s *Scheduler) List() []AgentSession {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]AgentSession, 0, len(s.slots))
	for _, sl := range s.slots {
		out = append(out, sl.session)
	}
	sort.Slice(out, func(i, j int) bool {
		return out[i].AgentID < out[j].AgentID
	})
	return out
}

// BindWindow associates a dedicated Chrome/Edge window and tab with an AgentID.
func (s *Scheduler) BindWindow(agentID string, windowID, tabID int, url, agentModel string) AgentSession {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	sess, _ := s.bindWindowLocked(id, 0, windowID, tabID, url, agentModel)
	return sess
}

// BindWindowFor binds a window only while gen still identifies the live slot.
func (s *Scheduler) BindWindowFor(agentID string, gen uint64, windowID, tabID int, url, agentModel string) (AgentSession, bool) {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.bindWindowLocked(id, gen, windowID, tabID, url, agentModel)
}

func (s *Scheduler) bindWindowLocked(id string, gen uint64, windowID, tabID int, url, agentModel string) (AgentSession, bool) {
	sl, ok := s.slots[id]
	now := time.Now().Format(time.RFC3339)
	if gen != 0 {
		if !ok || sl.gen != gen {
			return AgentSession{}, false
		}
	} else if !ok {
		s.nextGen++
		g := s.nextGen
		sl = &slot{
			gen: g,
			session: AgentSession{
				AgentID:    id,
				Label:      id,
				CreatedAt:  now,
				Generation: g,
			},
		}
		s.slots[id] = sl
	}
	if sl.session.WindowID != windowID || sl.session.TabID != tabID {
		sl.session.ThreadID = ""
		sl.session.ThreadURL = ""
	}
	sl.session.WindowID = windowID
	sl.session.TabID = tabID
	if url != "" {
		sl.session.ThreadURL = url
	}
	if agentModel != "" {
		sl.session.AgentModel = agentModel
	}
	if sl.session.Status == StatusDetached || sl.session.Status == "" {
		sl.session.Status = StatusIdle
	}
	sl.session.LastError = ""
	sl.session.UpdatedAt = now
	return sl.session, true
}

// BindThread updates the sticky Xiaoyunque Agent thread_id for an AgentID so subsequent
// tasks continue inside the exact same Agent conversation instead of spawning a new Agent.
func (s *Scheduler) BindThread(agentID, threadID, threadURL string) {
	s.BindThreadFor(agentID, 0, threadID, threadURL)
}

// BindThreadFor updates the sticky thread only while gen still identifies the live slot.
func (s *Scheduler) BindThreadFor(agentID string, gen uint64, threadID, threadURL string) bool {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	sl, ok := s.slots[id]
	if !ok || (gen != 0 && sl.gen != gen) {
		return false
	}
	if strings.TrimSpace(threadID) != "" {
		sl.session.ThreadID = strings.TrimSpace(threadID)
	}
	if strings.TrimSpace(threadURL) != "" {
		sl.session.ThreadURL = strings.TrimSpace(threadURL)
	}
	sl.session.UpdatedAt = time.Now().Format(time.RFC3339)
	return true
}

// MarkRunning marks the Agent session as actively running a task.
func (s *Scheduler) MarkRunning(agentID, taskID, summary string) {
	s.MarkRunningFor(agentID, 0, taskID, summary)
}

// MarkRunningFor marks the session running only while gen matches the live slot.
func (s *Scheduler) MarkRunningFor(agentID string, gen uint64, taskID, summary string) bool {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	sl, ok := s.slots[id]
	if !ok || (gen != 0 && sl.gen != gen) {
		return false
	}
	sl.session.Status = StatusRunning
	sl.session.ActiveTaskID = taskID
	sl.session.ActiveSummary = summary
	sl.session.LastError = ""
	sl.session.UpdatedAt = time.Now().Format(time.RFC3339)
	return true
}

// MarkFinished updates counters and returns the session to idle/error state.
func (s *Scheduler) MarkFinished(agentID, kind string, autoReplies int, err error) {
	s.MarkFinishedFor(agentID, 0, kind, autoReplies, err)
}

// MarkFinishedFor updates counters only while gen matches the live slot, so a stale
// task cannot corrupt a newly created slot for the same agent_id.
func (s *Scheduler) MarkFinishedFor(agentID string, gen uint64, kind string, autoReplies int, err error) bool {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	sl, ok := s.slots[id]
	if !ok || (gen != 0 && sl.gen != gen) {
		return false
	}
	sl.session.ActiveTaskID = ""
	sl.session.ActiveSummary = ""
	sl.session.AutoReplies += autoReplies
	if err != nil {
		sl.session.Status = StatusError
		sl.session.LastError = err.Error()
	} else {
		sl.session.Status = StatusIdle
		sl.session.LastError = ""
		sl.session.TaskCount++
		switch kind {
		case "image":
			sl.session.ImageCount++
		case "video":
			sl.session.VideoCount++
		case "audio":
			sl.session.AudioCount++
		}
	}
	sl.session.UpdatedAt = time.Now().Format(time.RFC3339)
	return true
}

// HandleWindowClosed marks any Agent bound to windowID as detached.
func (s *Scheduler) HandleWindowClosed(windowID int) []string {
	if windowID <= 0 {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var affected []string
	now := time.Now().Format(time.RFC3339)
	for id, sl := range s.slots {
		if sl.session.WindowID == windowID {
			sl.session.WindowID = 0
			sl.session.TabID = 0
			sl.session.ThreadID = ""
			sl.session.ThreadURL = ""
			sl.session.Status = StatusDetached
			sl.session.LastError = fmt.Sprintf("浏览器窗口 %d 已关闭", windowID)
			sl.session.UpdatedAt = now
			affected = append(affected, id)
		}
	}
	return affected
}

// HandleTabClosed clears TabID for any Agent bound to tabID.
func (s *Scheduler) HandleTabClosed(tabID int) []string {
	if tabID <= 0 {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	var affected []string
	now := time.Now().Format(time.RFC3339)
	for id, sl := range s.slots {
		if sl.session.TabID == tabID {
			sl.session.TabID = 0
			sl.session.ThreadID = ""
			sl.session.ThreadURL = ""
			sl.session.Status = StatusDetached
			sl.session.LastError = fmt.Sprintf("标签页 %d 已关闭", tabID)
			sl.session.UpdatedAt = now
			affected = append(affected, id)
		}
	}
	return affected
}

// ResetThread clears the sticky thread_id when the caller explicitly requests a fresh session.
func (s *Scheduler) ResetThread(agentID string) {
	s.ResetThreadFor(agentID, 0)
}

// ResetThreadFor clears the sticky thread only while gen matches the live slot.
func (s *Scheduler) ResetThreadFor(agentID string, gen uint64) bool {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	sl, ok := s.slots[id]
	if !ok || (gen != 0 && sl.gen != gen) {
		return false
	}
	sl.session.ThreadID = ""
	sl.session.ThreadURL = ""
	sl.session.UpdatedAt = time.Now().Format(time.RFC3339)
	return true
}

// Remove deletes an Agent session record from the scheduler.
func (s *Scheduler) Remove(agentID string) (AgentSession, bool) {
	id := normalizeAgentID(agentID)
	s.mu.Lock()
	defer s.mu.Unlock()
	sl, ok := s.slots[id]
	if !ok {
		return AgentSession{}, false
	}
	snap := sl.session
	delete(s.slots, id)
	return snap, true
}
