package scheduler

import (
	"sync"
	"testing"
	"time"
)

func TestMultiAgentIsolationAndStickyThread(t *testing.T) {
	sc := New()

	var wg sync.WaitGroup
	started := make(chan string, 2)
	releaseCh := make(chan struct{})

	for _, id := range []string{"drama_a", "drama_b"} {
		wg.Add(1)
		go func(agentID string) {
			defer wg.Done()
			_, rel := sc.Acquire(agentID, agentID, "GLM 5.3")
			started <- agentID
			<-releaseCh
			rel()
		}(id)
	}

	got := map[string]bool{}
	for i := 0; i < 2; i++ {
		select {
		case id := <-started:
			got[id] = true
		case <-time.After(2 * time.Second):
			t.Fatalf("expected two agents to run concurrently, only got %v", got)
		}
	}
	close(releaseCh)
	wg.Wait()

	sc.BindWindow("drama_a", 101, 201, "/home", "GLM 5.3")
	sc.BindWindow("drama_b", 102, 202, "/home", "GLM 5.3")
	sc.BindThread("drama_a", "thread_aaa", "/agent/thread_aaa")

	a, ok := sc.Get("drama_a")
	if !ok || a.WindowID != 101 || a.ThreadID != "thread_aaa" {
		t.Fatalf("unexpected drama_a session: %+v", a)
	}

	affected := sc.HandleWindowClosed(101)
	if len(affected) != 1 || affected[0] != "drama_a" {
		t.Fatalf("expected drama_a affected, got %v", affected)
	}
	b, ok := sc.Get("drama_b")
	if !ok || b.WindowID != 102 || b.Status == StatusDetached {
		t.Fatalf("drama_b should remain intact: %+v", b)
	}
}

func TestRemoveAndGenerationIsolatesStaleTask(t *testing.T) {
	sc := New()
	oldSess, releaseOld := sc.Acquire("drama", "drama", "GLM 5.3")
	defer releaseOld()
	if !sc.MarkRunningFor("drama", oldSess.Generation, "task_old", "running") {
		t.Fatal("expected MarkRunningFor to succeed for live slot")
	}
	sc.BindWindowFor("drama", oldSess.Generation, 300, 400, "https://www.xiaoyunque.com/home", "GLM 5.3")
	sc.BindThreadFor("drama", oldSess.Generation, "thread_old", "https://www.xiaoyunque.com/agent/thread_old")

	sc.Remove("drama")
	if sc.IsCurrent("drama", oldSess.Generation) {
		t.Fatal("removed generation must not be current")
	}

	newSess, releaseNew := sc.Acquire("drama", "drama", "GLM 5.3")
	defer releaseNew()
	if newSess.Generation == oldSess.Generation {
		t.Fatalf("expected new generation, both were %d", newSess.Generation)
	}
	if sc.MarkFinishedFor("drama", oldSess.Generation, "image", 3, nil) {
		t.Fatal("stale MarkFinishedFor must not modify the new slot")
	}
	cur, ok := sc.Get("drama")
	if !ok {
		t.Fatal("new slot missing")
	}
	if cur.TaskCount != 0 || cur.AutoReplies != 0 {
		t.Fatalf("stale task polluted new slot: %+v", cur)
	}
	if !sc.IsCurrent("drama", newSess.Generation) {
		t.Fatal("new generation should be current")
	}
}

func TestWindowClosedClearsStaleThread(t *testing.T) {
	sc := New()
	sess, release := sc.Acquire("a", "a", "GLM 5.3")
	defer release()
	sc.BindWindowFor("a", sess.Generation, 10, 20, "https://www.xiaoyunque.com/agent/abc", "GLM 5.3")
	sc.BindThreadFor("a", sess.Generation, "thread_abc", "https://www.xiaoyunque.com/agent/abc")
	sc.HandleWindowClosed(10)
	got, ok := sc.Get("a")
	if !ok {
		t.Fatal("slot missing")
	}
	if got.ThreadID != "" || got.ThreadURL != "" || got.Status != StatusDetached {
		t.Fatalf("stale thread not cleared: %+v", got)
	}
}
