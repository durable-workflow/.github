package workflowcontext

import "time"

type Context struct{}
type ReadOnlyContext struct{}

func (Context) Now() time.Time { return time.Time{} }
