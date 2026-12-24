package main

import (
	"go.durable-workflow.com/sdk/analyzer"
	"golang.org/x/tools/go/analysis/singlechecker"
)

func main() {
	singlechecker.Main(analyzer.WorkflowCheck)
}
