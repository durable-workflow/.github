package noflow // want "workflowcheck found no workflow functions in this package"

import "time"

type Context struct{}

func activity(_ Context) time.Time { return time.Now() }
