package main

import (
	"encoding/json"
	"os"
	"sync"
	"time"
)

// clearanceSource serves the konachan.com cf_clearance cookie and the
// User-Agent it was issued to. cf-renew writes both into one JSON file on a
// shared volume (replacing it atomically); the worker re-reads the file when
// its size or mtime changes, so a renewed cookie takes effect without a
// restart and never passes through the environment.
type clearanceSource struct {
	path string

	mu      sync.Mutex
	modTime time.Time
	size    int64
	cookie  string
	ua      string
}

type clearanceFile struct {
	CFClearance string `json:"cf_clearance"`
	UserAgent   string `json:"user_agent"`
}

func newClearanceSource(path string) *clearanceSource {
	if path == "" {
		return nil
	}
	return &clearanceSource{path: path}
}

// configured reports whether a clearance file is set up at all; the file
// itself may not exist yet (cf-renew has not run).
func (c *clearanceSource) configured() bool { return c != nil }

// get returns the current cookie value and User-Agent, both empty when no
// valid file has been read yet. A file that disappears or fails to parse
// keeps the last good pair: a half-written file must not drop the cookie.
func (c *clearanceSource) get() (cookie, userAgent string) {
	if c == nil {
		return "", ""
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	st, err := os.Stat(c.path)
	if err == nil && (!st.ModTime().Equal(c.modTime) || st.Size() != c.size) {
		if raw, err := os.ReadFile(c.path); err == nil {
			var f clearanceFile
			if json.Unmarshal(raw, &f) == nil && f.CFClearance != "" && f.UserAgent != "" {
				c.cookie, c.ua = f.CFClearance, f.UserAgent
				c.modTime, c.size = st.ModTime(), st.Size()
			}
		}
	}
	return c.cookie, c.ua
}
