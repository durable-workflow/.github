// Package analyzer checks replay-sensitive Go workflow code.
package analyzer

import (
	"errors"
	"go/ast"
	"go/token"
	"go/types"

	"golang.org/x/tools/go/analysis"
	"golang.org/x/tools/go/types/typeutil"
)

const workflowPackage = "go.durable-workflow.com/sdk/workflow"
const contextPackage = "go.durable-workflow.com/sdk/internal/workflowcontext"

// WorkflowCheck detects replay-unsafe operations in workflow and handler code.
var WorkflowCheck = &analysis.Analyzer{
	Name: "workflowcheck",
	Doc:  "check Go workflow code for operations that can diverge during replay",
	Run:  run,
}

type executionMode uint8

const (
	workflowBody executionMode = iota
	readOnlyBody
	recordedObservation
)

type block struct {
	body *ast.BlockStmt
	mode executionMode
}

type diagnostic struct {
	position token.Pos
	message  string
}

type scan struct {
	pass        *analysis.Pass
	functions   map[*types.Func]*ast.BlockStmt
	pending     []block
	queued      map[block]bool
	diagnostics map[diagnostic]bool
}

func run(pass *analysis.Pass) (any, error) {
	scanner := scan{
		pass: pass, functions: make(map[*types.Func]*ast.BlockStmt),
		queued: make(map[block]bool), diagnostics: make(map[diagnostic]bool),
	}
	for _, file := range pass.Files {
		ast.Inspect(file, func(node ast.Node) bool {
			switch node := node.(type) {
			case *ast.FuncDecl:
				if function, ok := pass.TypesInfo.Defs[node.Name].(*types.Func); ok {
					scanner.functions[function] = node.Body
					scanner.addWorkflow(function.Signature(), node.Body)
				}
			case *ast.FuncLit:
				if signature, ok := pass.TypesInfo.TypeOf(node).(*types.Signature); ok {
					scanner.addWorkflow(signature, node.Body)
				}
			}
			return true
		})
	}
	if len(scanner.pending) == 0 {
		const message = "workflowcheck found no workflow functions in this package; select packages containing workflow.Context or workflow.ReadOnlyContext handlers"
		if len(pass.Files) == 0 {
			return nil, errors.New(message)
		}
		pass.Reportf(pass.Files[0].Package, "%s", message)
		return nil, nil
	}
	for len(scanner.pending) != 0 {
		current := scanner.pending[0]
		scanner.pending = scanner.pending[1:]
		scanner.inspect(current)
	}
	return nil, nil
}

func (s *scan) addWorkflow(signature *types.Signature, body *ast.BlockStmt) {
	if signature.Params().Len() == 0 {
		return
	}
	typ, ok := types.Unalias(signature.Params().At(0).Type()).(*types.Named)
	if !ok || typ.Obj().Pkg() == nil {
		return
	}
	if path := typ.Obj().Pkg().Path(); path != contextPackage && path != workflowPackage {
		return
	}
	switch typ.Obj().Name() {
	case "Context":
		s.enqueue(body, workflowBody)
	case "ReadOnlyContext":
		s.enqueue(body, readOnlyBody)
	}
}

func (s *scan) enqueue(body *ast.BlockStmt, mode executionMode) {
	work := block{body, mode}
	if body != nil && !s.queued[work] {
		s.queued[work] = true
		s.pending = append(s.pending, work)
	}
}

func (s *scan) inspect(current block) {
	ast.Inspect(current.body, func(node ast.Node) bool {
		switch node := node.(type) {
		case *ast.FuncLit:
			// Follow executable callbacks at their call site, in the right mode.
			return false
		case *ast.GoStmt:
			s.report(node.Go, "Go goroutines can change workflow execution order")
			return false
		case *ast.SelectStmt:
			s.report(node.Select, "Go select can change workflow execution order")
			return false
		case *ast.SendStmt:
			s.report(node.Arrow, "channel communication can block workflow replay")
		case *ast.UnaryExpr:
			if node.Op == token.ARROW {
				s.report(node.OpPos, "channel communication can block workflow replay")
			}
		case *ast.ExprStmt:
			s.checkDropped(node, current.mode)
		case *ast.RangeStmt:
			s.checkRange(node, current.mode)
		case *ast.CallExpr:
			s.checkCall(node, current.mode)
		case *ast.Ident:
			if variable, ok := s.pass.TypesInfo.Uses[node].(*types.Var); ok &&
				variable.Pkg() != nil && variable.Pkg().Path() == "crypto/rand" && variable.Name() == "Reader" &&
				current.mode != recordedObservation {
				s.report(node.Pos(), "capture randomness with workflow.SideEffect")
			}
		}
		return true
	})
}

func (s *scan) checkRange(loop *ast.RangeStmt, mode executionMode) {
	const mapOrder = "map iteration order can change during workflow replay; sort the keys first"
	if typ := s.pass.TypesInfo.TypeOf(loop.X); typ != nil {
		switch typ.Underlying().(type) {
		case *types.Map:
			if mode != recordedObservation {
				s.report(loop.For, mapOrder)
			}
		case *types.Chan:
			s.report(loop.For, "ranging over a channel can block workflow replay")
		}
	}
	if mode == recordedObservation {
		return
	}
	if call, ok := ast.Unparen(loop.X).(*ast.CallExpr); ok {
		callee := typeutil.StaticCallee(s.pass.TypesInfo, call)
		if functionPath(callee) == "maps" && (callee.Name() == "Keys" || callee.Name() == "Values" || callee.Name() == "All") {
			s.report(loop.For, mapOrder)
		}
	}
}

// checkDropped reports a call that is a statement of its own, so that nothing
// reads its results. Assigning them to _ says that this is on purpose.
func (s *scan) checkDropped(statement *ast.ExprStmt, mode executionMode) {
	call, ok := ast.Unparen(statement.X).(*ast.CallExpr)
	if !ok || mode != workflowBody {
		return
	}
	callee := typeutil.StaticCallee(s.pass.TypesInfo, call)
	if functionPath(callee) != workflowPackage {
		return
	}
	results := callee.Signature().Results()
	if results.Len() == 0 {
		return
	}
	if first, ok := types.Unalias(results.At(0).Type()).(*types.Pointer); ok {
		if future, ok := types.Unalias(first.Elem()).(*types.Named); ok && future.Obj().Name() == "Future" {
			s.report(call.Fun.Pos(), "a prepared step doesn't run by itself; pass it to workflow.Select or workflow.All, or call Get")
			return
		}
	}
	if types.Identical(results.At(results.Len()-1).Type(), types.Universe.Lookup("error").Type()) {
		s.report(call.Fun.Pos(), "nothing reads the error of this step, so the workflow goes on if it fails; return the error or handle it")
	}
}

func (s *scan) checkCall(call *ast.CallExpr, mode executionMode) {
	if literal, ok := ast.Unparen(call.Fun).(*ast.FuncLit); ok {
		s.enqueue(literal.Body, mode)
		return
	}
	callee := typeutil.StaticCallee(s.pass.TypesInfo, call)
	if callee == nil {
		return
	}
	if message := callDiagnostic(callee, mode); message != "" {
		s.report(call.Fun.Pos(), message)
	}
	if functionPath(callee) == workflowPackage && mode == workflowBody {
		switch callee.Name() {
		case "SideEffect":
			if len(call.Args) > 1 {
				s.enqueueCallback(call.Args[1], recordedObservation)
			}
		case "AwaitCondition":
			if len(call.Args) > 2 {
				s.enqueueCallback(call.Args[2], readOnlyBody)
			}
		}
	}
	s.enqueue(s.functions[callee.Origin()], mode)
}

func (s *scan) enqueueCallback(expression ast.Expr, mode executionMode) {
	if literal, ok := ast.Unparen(expression).(*ast.FuncLit); ok {
		s.enqueue(literal.Body, mode)
		return
	}
	// StaticCallee resolves the function expression as it would at a call site.
	if function := typeutil.StaticCallee(s.pass.TypesInfo, &ast.CallExpr{Fun: expression}); function != nil {
		s.enqueue(s.functions[function.Origin()], mode)
	}
}

func (s *scan) report(position token.Pos, message string) {
	key := diagnostic{position, message}
	if !s.diagnostics[key] {
		s.diagnostics[key] = true
		s.pass.Reportf(position, "%s", message)
	}
}

func functionPath(function *types.Func) string {
	if function == nil || function.Pkg() == nil {
		return ""
	}
	return function.Pkg().Path()
}
